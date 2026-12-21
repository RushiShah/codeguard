"""End-to-end AI review: API -> poll -> ingest -> analyze/run_tools -> review_revision
(fake GitHub, fake containers, fake LLM provider) -> review and findings API.

The fake GitHub and in-memory fetcher follow tests/review/tools/test_e2e_tools.py. No
container is started and no real provider is built: ``app.worker.run_tools`` wraps the real
runner with a fake ``run``, and ``app.worker.review_revision`` calls the real
``review_revision`` with ``provider_factory`` set to a ``FakeProvider``. The worker's own
clock (``app.worker._utcnow``) is driven by the test so the review job's readiness wait is
deterministic.
"""
import json
import secrets
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import worker
from app.auth import create_token
from app.config import Settings, get_settings
from app.db import Base, get_session
from app.ingestion.github_source import FetchResult
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.main import app
from app.models import Finding, Job, LlmUsage, PullRequestRevision, Review, ToolRun
from app.review.ai.types import LLMResponse
from app.review.github_api import GitHubApi
from app.review.jobs import enqueue
from app.review.reviewer import review_revision as real_review_revision
from app.review.tools.runner import run_tools as real_run_tools
from app.review.tools.types import ContainerResult
from app.review.verdict import AI_HIGH_REASON

from .conftest import FakeProvider

TOKEN = "ghp_E2EREVIEW" + "Qw7Er8Ty" * 4
HEAD = "3" * 40
BASE = "8" * 40
REPO = "octo/review"
NL = chr(10)
TOOLS = ["semgrep", "gitleaks", "ruff"]

APP_LINES = [
    "def total(items):",              # 1
    "    count = len(items)",         # 2
    "    return sum(items) / count",  # 3  AI finding
    "",                               # 4
    "",                               # 5
    "def show():",                    # 6
    "    return undefined_name",      # 7  ruff F821
]
CHANGED = [{
    "filename": "app.py", "status": "added", "additions": len(APP_LINES), "deletions": 0,
    "patch": NL.join([f"@@ -0,0 +1,{len(APP_LINES)} @@", *("+" + x for x in APP_LINES)]),
}]
PULL = {
    "number": 9, "title": "Add totals", "user": {"login": "dev"},
    "state": "open", "draft": False, "merged_at": None,
    "html_url": f"https://github.com/{REPO}/pull/9",
    "base": {"ref": "main", "sha": BASE},
    "head": {"ref": "totals", "sha": HEAD, "repo": {"full_name": REPO}},
}
RUFF_REPORT = json.dumps([{
    "cell": None, "code": "F821", "filename": "/src/app.py", "fix": None,
    "location": {"column": 12, "row": 7}, "end_location": {"column": 26, "row": 7},
    "message": "Undefined name `undefined_name`", "noqa_row": 7,
    "url": "https://docs.astral.sh/ruff/rules/undefined-name",
}]).encode()
AI_REPLY = LLMResponse(
    {
        "summary": "Adds total() and show().",
        "change_request": "Please guard the division in total() at app.py:3.",
        "triage": [{"finding_ref": "F1", "verdict": "confirmed", "note": "name is undefined"}],
        "findings": [{
            "path": "app.py", "start_line": 3, "end_line": 3, "severity": "high",
            "confidence": "medium", "title": "Division by zero",
            "description": "count is zero for an empty list",
            "why": "total([]) raises ZeroDivisionError", "suggested_fix": "return 0 early",
            "evidence": "return sum(items) / count", "standard": "",
        }],
    },
    "claude-e2e-model", 1500, 250,
)


def R(status, data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else b""
    return httpx.Response(status, headers=headers or {}, stream=httpx.ByteStream(body))


def fake_github(request: httpx.Request) -> httpx.Response:
    assert request.headers["authorization"] == "Bearer " + TOKEN
    path = request.url.path
    if path == f"/repos/{REPO}/pulls":
        return R(200, [PULL], {"etag": '"e1"'})
    if path == f"/repos/{REPO}/pulls/9":
        return R(200, PULL)
    if path == f"/repos/{REPO}/pulls/9/files":
        return R(200, CHANGED)
    return R(404, {"message": "Not Found"})


class ToolsRun:
    """Fake container run: ruff reports one finding, the other tools are unavailable."""

    def __init__(self, settings: Settings):
        self.ruff = settings.ruff_image
        self.images = []

    def __call__(self, spec, settings):
        self.images.append(spec.image)
        if spec.image == self.ruff:
            return ContainerResult("ok", 1, RUFF_REPORT, 7)
        return ContainerResult("unavailable", None, b"", 1)


@pytest.fixture
def sf(engine):
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    with engine.begin() as c:
        for t in reversed(Base.metadata.sorted_tables):
            c.execute(t.delete())


@pytest.fixture
def env(sf, tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "jwt_secret", secrets.token_hex(32))
    monkeypatch.setattr(s, "github_token", TOKEN)
    settings = Settings(github_token=TOKEN, ai_provider="anthropic", tools_enabled=TOOLS)
    fake_run = ToolsRun(settings)
    fake = FakeProvider(AI_REPLY)
    tools_gate = {"open": True}

    def tools(session, store, revision, cfg):
        if tools_gate["open"]:  # closed: the tools job finishes without results
            real_run_tools(session, store, revision, cfg, run=fake_run)

    def review(session, store, revision, cfg):
        return real_review_revision(session, store, revision, cfg,
                                    provider_factory=fake.factory)

    monkeypatch.setattr(worker, "run_tools", tools)
    monkeypatch.setattr(worker, "review_revision", review)
    # Ahead of the real clock, so jobs the queue stamps with the real time are always due.
    t0 = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=5)
    clock = {"t": t0}
    monkeypatch.setattr(worker, "_utcnow", lambda: clock["t"])

    def _override():
        with sf() as session:
            yield session

    app.dependency_overrides[get_session] = _override
    store = LocalSnapshotStore(tmp_path / "snaps")

    def fetcher(repo, ref, token):
        assert (repo, ref) == (REPO, HEAD)
        return FetchResult(ref, [RawFile("app.py", (NL.join(APP_LINES) + NL).encode())], [])

    def make_api(token):
        return GitHubApi(token, transport=httpx.MockTransport(fake_github))

    def drain(after_s: int) -> list[str]:
        """Run every job due at t0 + after_s on the worker's clock; the kinds run."""
        now = t0 + timedelta(seconds=after_s)
        clock["t"] = now
        with sf() as session:
            before = {j.id for j in session.scalars(sa.select(Job).where(Job.status == "done"))}
        n = 0
        while worker.run_one(sf, store, make_api, fetcher, now=now, settings=settings):
            n += 1
            assert n < 20
        with sf() as session:
            done = session.scalars(sa.select(Job).where(Job.status == "done")).all()
            return sorted(j.kind for j in done if j.id not in before)

    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {create_token()}"
        yield client, drain, sf, fake, fake_run, tools_gate
    app.dependency_overrides.clear()


def new_project(client, privacy="full_ai"):
    r = client.post("/projects", json={
        "name": "demo", "source_type": "github", "github_repo": REPO, "privacy_mode": privacy,
    })
    assert r.status_code == 201
    pid = r.json()["id"]
    assert client.patch(f"/projects/{pid}", json={"review_enabled": True}).status_code == 200
    assert client.post(f"/projects/{pid}/poll").json() == {"queued": True}
    return pid


def revision_id(client, pid):
    pull = client.get(f"/projects/{pid}/pulls").json()[0]
    return client.get(f"/pulls/{pull['id']}").json()["revisions"][0]["id"]


def review_jobs(sf):
    with sf() as s:
        return [(j.dedupe_key.rsplit(":", 1)[1], j.status, j.payload["n"]) for j in s.scalars(
            sa.select(Job).where(Job.kind == "review_revision").order_by(Job.run_after)
        )]


def test_e2e_review_waits_for_tools_then_stores_ai_review(env):
    client, drain, sf, fake, fake_run, tools_gate = env
    tools_gate["open"] = False
    pid = new_project(client)

    # Intake, analysis and a tools job that stores nothing; the review is not due yet.
    assert drain(0) == ["analyze_revision", "ingest_revision", "poll_project", "run_tools"]
    rid = revision_id(client, pid)
    assert review_jobs(sf) == [("0", "queued", 0)]

    # The review is due but tool runs are missing: it re-queues itself once, runs nothing.
    assert drain(25) == ["review_revision"]
    assert review_jobs(sf) == [("0", "done", 0), ("1", "queued", 1)]
    assert fake.requests == [] and fake.factory_calls == 0
    assert client.get(f"/revisions/{rid}/review").json() == {"detail": "no review yet"}

    # The tool results arrive (a tools job that runs for real this time).
    tools_gate["open"] = True
    with sf() as s:
        enqueue(s, "run_tools", f"tools:{rid}", {"revision_id": rid})
        s.commit()
    assert drain(26) == ["run_tools"]
    with sf() as s:
        assert {r.tool for r in s.scalars(sa.select(ToolRun))} == set(TOOLS)

    # The successor review runs once the inputs are complete.
    assert drain(60) == ["review_revision"]
    assert review_jobs(sf) == [("0", "done", 0), ("1", "done", 1)]
    with sf() as s:
        assert {j.status for j in s.scalars(sa.select(Job))} == {"done"}
        [usage] = s.scalars(sa.select(LlmUsage)).all()
        assert (usage.status, usage.input_tokens, usage.output_tokens) == ("ok", 1500, 250)
        assert str(usage.revision_id) == rid
    assert fake.factory_calls == 1 and len(fake.requests) == 1
    user = fake.requests[0].user
    assert "app.py" in user and "return sum(items) / count" in user
    assert "undefined_name" in user  # the in-diff ruff finding is in the context
    assert TOKEN not in user and REPO not in user

    r = client.get(f"/revisions/{rid}/review")
    assert r.status_code == 200
    review = r.json()
    assert review["revision_id"] == rid
    assert review["recommendation"] == "review_carefully"  # AI never blocks on its own
    assert "ruff: 1 medium in changed lines" in review["recommendation_reasons"]
    assert AI_HIGH_REASON in review["recommendation_reasons"]
    assert "gitleaks did not complete cleanly (unavailable)" in review["recommendation_reasons"]
    assert review["ai_status"] == "done" and review["ai_error"] is None
    assert review["ai_model"] == "claude-e2e-model"
    assert review["ai_summary"] == "Adds total() and show()."
    assert review["ai_change_request"] == "Please guard the division in total() at app.py:3."
    assert review["inputs_incomplete"] is False
    assert (review["input_tokens"], review["output_tokens"]) == (1500, 250)
    zero = {s: 0 for s in ("critical", "high", "medium", "low", "info")}
    assert review["counts"] == {
        "tool_in_diff": {**zero, "medium": 1}, "ai_suspected": {**zero, "high": 1},
    }

    ai = client.get(f"/revisions/{rid}/findings?source=ai_suspected").json()
    assert ai["total"] == 1
    [item] = ai["items"]
    assert (item["tool"], item["source"], item["path"], item["start_line"]) == (
        "ai", "ai_suspected", "app.py", 3,
    )
    assert item["severity"] == "high" and item["title"] == "Division by zero"
    assert item["snippet"] == "return sum(items) / count"
    assert item["triage"] is None and item["triage_note"] is None

    tool = client.get(f"/revisions/{rid}/findings?source=tool_confirmed").json()
    [ruff] = tool["items"]
    assert (ruff["tool"], ruff["rule_id"], ruff["start_line"]) == ("ruff", "ruff:F821", 7)
    assert (ruff["triage"], ruff["triage_note"]) == ("confirmed", "name is undefined")

    everything = client.get(f"/revisions/{rid}/findings").json()
    assert everything["total"] == 2  # triage hides nothing; AI and tool findings both listed
    assert client.get(f"/revisions/{rid}/findings?source=bogus").status_code == 422
    for text in (r.text, json.dumps(everything)):
        assert TOKEN not in text and "fingerprint" not in text


def test_e2e_tools_only_project_never_calls_the_provider(env):
    client, drain, sf, fake, fake_run, tools_gate = env
    pid = new_project(client, privacy="tools_only")
    assert drain(0) == ["analyze_revision", "ingest_revision", "poll_project", "run_tools"]
    rid = revision_id(client, pid)
    assert drain(25) == ["review_revision"]  # inputs complete: no wait
    assert review_jobs(sf) == [("0", "done", 0)]

    assert fake.factory_calls == 0 and fake.requests == []
    with sf() as s:
        assert s.scalar(sa.select(sa.func.count()).select_from(LlmUsage)) == 0
        assert s.scalar(
            sa.select(sa.func.count()).select_from(Finding)
            .where(Finding.source == "ai_suspected")
        ) == 0
        [row] = s.scalars(sa.select(Review)).all()
        assert str(row.revision_id) == rid
        assert s.get(PullRequestRevision, row.revision_id).status == "ready"

    review = client.get(f"/revisions/{rid}/review").json()
    assert review["ai_status"] == "skipped_privacy"
    assert review["recommendation"] == "review_carefully"
    assert "ruff: 1 medium in changed lines" in review["recommendation_reasons"]
    assert review["ai_summary"] is None and review["ai_change_request"] is None
    assert review["ai_model"] is None
    assert (review["input_tokens"], review["output_tokens"]) == (0, 0)
    assert review["counts"]["ai_suspected"] == {
        s: 0 for s in ("critical", "high", "medium", "low", "info")
    }
    ai = client.get(f"/revisions/{rid}/findings?source=ai_suspected").json()
    assert ai == {"items": [], "total": 0}
