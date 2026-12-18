"""End-to-end posting: draft -> preview -> approve (API) -> post_review job (worker) ->
posted status (API), with the recording ``FakeApi`` from this package's conftest injected
through the worker's ``make_api``. The real ``post_review`` runs (the conftest stub is
replaced); nothing reaches GitHub. The API and the worker share committed rows through one
session factory, as in the Plan 2C/2D end-to-end tests.
"""
import secrets
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import worker
from app.auth import create_token
from app.config import get_settings
from app.db import Base, get_session
from app.ingestion.store import LocalSnapshotStore
from app.main import app
from app.models import (
    Finding,
    Job,
    PostedComment,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Review,
)
from app.org import get_or_create_default_org
from app.review.github_api import GitHubPermissionDenied, GitHubRateLimited
from app.review.post.poster import post_review as real_post_review

from .conftest import HEAD, HEAD2, FakeApi

TOKEN = "ghp_E2EPOST" + "Zx9Cv8Bn" * 4
REPO = "octo/post"


@pytest.fixture
def sf(engine):
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    with engine.begin() as c:
        for t in reversed(Base.metadata.sorted_tables):
            c.execute(t.delete())


def seed(sf):
    """A ready revision of PR #12 with a stored review, three in-diff findings and the
    changed ranges that make them eligible. Returns (revision id, finding ids)."""
    with sf() as s:
        org = get_or_create_default_org(s)
        p = Project(organization_id=org.id, name="demo", source_type="github",
                    github_repo=REPO, review_enabled=True)
        s.add(p)
        s.flush()
        pr = PullRequest(
            organization_id=org.id, project_id=p.id, number=12, title="t", author="dev",
            state="open", draft=False, base_ref="main", head_ref="f", head_repo=REPO,
            html_url=f"https://github.com/{REPO}/pull/12", latest_head_sha=HEAD,
        )
        s.add(pr)
        s.flush()
        rev = PullRequestRevision(organization_id=org.id, pull_request_id=pr.id,
                                  head_sha=HEAD, base_sha="b" * 40, status="ready")
        s.add(rev)
        s.flush()
        s.add(Review(
            organization_id=org.id, revision_id=rev.id, recommendation="review_carefully",
            recommendation_reasons=["semgrep: 1 high in changed lines"], risk_level="low",
            ai_status="done", ai_error=None, ai_model="m", ai_summary="Adds things.",
            ai_change_request="Please guard the division.", inputs_incomplete=False,
            input_tokens=1, output_tokens=1, stats={},
        ))
        s.add(PullRequestFile(
            organization_id=org.id, revision_id=rev.id, path="app.py", status="modified",
            additions=10, deletions=0, patch_available=True, changed_ranges=[[1, 20]],
        ))
        ids = []
        for n, (sev, line) in enumerate((("high", 3), ("medium", 7), ("medium", 9))):
            f = Finding(
                organization_id=org.id, revision_id=rev.id, tool="semgrep", rule_id=f"r{n}",
                severity=sev, confidence="high", source="tool_confirmed", title=f"Issue {n}",
                description="d", path="app.py", start_line=line, end_line=line, snippet="s",
                why="w", suggested_fix=None, in_diff=True, fingerprint=f"{n + 1:064d}",
            )
            s.add(f)
            s.flush()
            ids.append(str(f.id))
        s.commit()
        return str(rev.id), ids


@pytest.fixture
def env(sf, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "jwt_secret", secrets.token_hex(32))
    monkeypatch.setattr(settings, "github_token", TOKEN)
    monkeypatch.setattr(settings, "github_write_enabled", True)
    monkeypatch.setattr(worker, "post_review", real_post_review)
    fake = {"api": FakeApi()}
    tokens = []

    def make_api(token):
        tokens.append(token)
        return fake["api"]

    store = LocalSnapshotStore(tmp_path / "snaps")

    def drain() -> int:
        n = 0
        while worker.run_one(sf, store, make_api, None, settings=settings):
            n += 1
            assert n < 10
        return n

    def _override():
        with sf() as session:
            yield session

    app.dependency_overrides[get_session] = _override
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {create_token()}"
        yield client, drain, fake, tokens, settings
    app.dependency_overrides.clear()


def u(rid, tail):
    return f"/revisions/{rid}/review/{tail}"


def preview(client, rid, ids):
    r = client.get(u(rid, "preview"), params=[("inline", i) for i in ids])
    assert r.status_code == 200
    return r.json()


def approve(client, rid, h, ids):
    return client.post(u(rid, "post"), json={"preview_hash": h, "inline_finding_ids": ids})


def jobs(sf):
    with sf() as s:
        return list(s.scalars(
            sa.select(Job).where(Job.kind == "post_review").order_by(Job.created_at)
        ))


def review_state(sf, rid):
    with sf() as s:
        rev = s.get(PullRequestRevision, rid)
        review = s.scalars(sa.select(Review)).one()
        return rev.status, rev.error, review.ai_status, review.recommendation


def test_e2e_draft_preview_approve_post_and_repost(env, sf):
    client, drain, fake, tokens, _ = env
    api = fake["api"]
    rid, (a, b, c) = seed(sf)

    draft = client.get(u(rid, "draft")).json()
    assert draft["is_default"] is True
    r = client.put(u(rid, "draft"), json={"body": "Owner says: fix @alice's <b>bug</b>"})
    assert r.status_code == 200

    pv = preview(client, rid, [a, b])
    assert pv["write_enabled"] is True and pv["head_sha"] == HEAD
    assert [i["selected"] for i in pv["inline"]].count(True) == 2

    # A second approval before the worker runs: one job per pull request.
    r = approve(client, rid, pv["preview_hash"], [a, b])
    assert r.status_code == 202 and r.json()["queued"] is True
    job_id = r.json()["job_id"]
    r2 = approve(client, rid, pv["preview_hash"], [a, b])
    assert (r2.status_code, r2.json()) == (409, {"detail": "post in progress"})
    assert [str(j.id) for j in jobs(sf)] == [job_id]
    assert api.calls == []  # the endpoint never calls GitHub

    assert drain() == 1
    assert tokens == [TOKEN]
    [job] = jobs(sf)
    assert (job.status, job.attempts, job.last_error) == ("done", 1, None)
    assert api.names() == ["get_pull", "get_authenticated_login", "list_issue_comments",
                           "create_issue_comment", "create_pull_review"]
    [summary_body] = [w[3] for w in api.writes if w[0] == "create_issue_comment"]
    assert summary_body == pv["summary_body"]
    assert "> Owner says:" in summary_body  # the draft is posted as a blockquote
    assert "@alice" not in summary_body and "<b>" not in summary_body
    assert [x.line for x in api.writes[1][4]] == [3, 7]  # two inline comments, one review
    assert api.writes[1][3] == HEAD

    posted = client.get(u(rid, "posted")).json()
    assert posted["summary"]["status"] == "posted"
    assert posted["summary"]["github_comment_id"] == api.issue_comments[0].id
    assert posted["summary"]["error"] is None
    assert sorted(i["finding_id"] for i in posted["inline"]) == sorted([a, b])
    assert {i["status"] for i in posted["inline"]} == {"posted"}
    assert posted["last_job"]["status"] == "done" and posted["last_job"]["last_error"] is None
    assert "fingerprint" not in str(posted)

    # Re-approving the same preview after the job finished queues a no-op re-run.
    writes_before = list(api.writes)
    calls_before = len(api.calls)
    r = approve(client, rid, pv["preview_hash"], [a, b])
    assert r.status_code == 202 and r.json()["job_id"] != job_id
    assert drain() == 1
    assert api.writes == writes_before
    assert api.names()[calls_before:] == ["get_pull"]  # head check only
    assert [j.status for j in jobs(sf)] == ["done", "done"]
    with sf() as s:
        assert s.scalar(sa.select(sa.func.count()).select_from(PostedComment)) == 3

    # Editing the draft after the preview invalidates the old hash: no job.
    client.put(u(rid, "draft"), json={"body": "A different text"})
    r = approve(client, rid, pv["preview_hash"], [a, b])
    assert (r.status_code, r.json()) == (409, {"detail": "preview changed"})
    assert len(jobs(sf)) == 2

    # Approving the new preview updates the same summary comment; no duplicate inline.
    pv2 = preview(client, rid, [a, b, c])
    assert approve(client, rid, pv2["preview_hash"], [a, b, c]).status_code == 202
    calls_before = len(api.calls)
    assert drain() == 1
    assert api.names()[calls_before:] == ["get_pull", "update_issue_comment",
                                          "create_pull_review"]
    new = [w for w in api.writes if w not in writes_before]
    assert [w[0] for w in new] == ["update_issue_comment", "create_pull_review"]
    assert new[0][2] == posted["summary"]["github_comment_id"]
    assert [x.line for x in new[1][4]] == [9]  # only the newly selected finding
    after = client.get(u(rid, "posted")).json()
    assert after["summary"]["github_comment_id"] == posted["summary"]["github_comment_id"]
    assert sorted(i["finding_id"] for i in after["inline"]) == sorted([a, b, c])
    assert review_state(sf, rid) == ("ready", None, "done", "review_carefully")


def test_e2e_write_disabled_queues_nothing(env, sf, monkeypatch):
    client, drain, fake, _, settings = env
    rid, (a, _, _) = seed(sf)
    pv = preview(client, rid, [a])
    monkeypatch.setattr(settings, "github_write_enabled", False)
    r = approve(client, rid, pv["preview_hash"], [a])
    assert (r.status_code, r.json()) == (409, {"detail": "write disabled"})
    assert jobs(sf) == [] and drain() == 0 and fake["api"].calls == []


def run_failing(env, sf, api):
    client, drain, fake, _, _ = env
    fake["api"] = api
    rid, (a, _, _) = seed(sf)
    pv = preview(client, rid, [a])
    assert approve(client, rid, pv["preview_hash"], [a]).status_code == 202
    assert drain() == 1
    [job] = jobs(sf)
    return client, rid, job


def test_e2e_head_moved_fails_without_retry(env, sf):
    api = FakeApi(head_sha=HEAD2, allow_writes=False)
    client, rid, job = run_failing(env, sf, api)
    assert (job.status, job.attempts, job.last_error) == (
        "failed", 1, "superseded: head moved")
    assert api.names() == ["get_pull"]
    posted = client.get(u(rid, "posted")).json()
    assert posted["summary"] is None and posted["inline"] == []
    assert posted["last_job"]["status"] == "failed"
    assert posted["last_job"]["last_error"] == "superseded: head moved"
    assert review_state(sf, rid) == ("ready", None, "done", "review_carefully")


def test_e2e_missing_write_permission_fails_without_retry(env, sf):
    api = FakeApi()
    api.fail["create_issue_comment"] = GitHubPermissionDenied("403 " + TOKEN)
    client, rid, job = run_failing(env, sf, api)
    assert (job.status, job.attempts, job.last_error) == (
        "failed", 1, "github: write permission missing")
    posted = client.get(u(rid, "posted")).json()
    assert posted["summary"] is None and posted["inline"] == []
    assert posted["last_job"]["last_error"] == "github: write permission missing"
    assert review_state(sf, rid) == ("ready", None, "done", "review_carefully")


def test_e2e_rate_limit_on_summary_is_retried(env, sf):
    api = FakeApi()
    api.fail["create_issue_comment"] = GitHubRateLimited("slow down " + TOKEN)
    before = datetime.now(timezone.utc)
    client, rid, job = run_failing(env, sf, api)
    assert (job.status, job.attempts, job.last_error) == ("queued", 1, "github: rate limited")
    assert api.names() == ["get_pull", "get_authenticated_login", "list_issue_comments",
                           "create_issue_comment"]
    assert job.run_after > before
    assert job.run_after > datetime.now(timezone.utc)
    posted = client.get(u(rid, "posted")).json()
    assert posted["summary"] is None and posted["inline"] == []
    assert posted["last_job"]["status"] == "queued"
    assert review_state(sf, rid) == ("ready", None, "done", "review_carefully")
    # While the retry is pending, a new approval is refused.
    pv = preview(client, rid, [])
    r = approve(client, rid, pv["preview_hash"], [])
    assert (r.status_code, r.json()) == (409, {"detail": "post in progress"})
