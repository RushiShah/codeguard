import secrets

import pytest
import sqlalchemy as sa

from app.auth import create_token
from app.config import get_settings
from app.models import Organization, PostedComment, Project, PullRequest, ReviewDraft

from .test_findings_api import mk_rev
from .test_review_api import mk_review

FIELDS = {
    "pull_id", "project_id", "project_name", "number", "title", "author", "draft", "html_url",
    "latest_head_sha", "revision_id", "revision_status", "recommendation", "risk_level",
    "ai_status", "has_draft", "posted",
}


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", secrets.token_hex(32))


@pytest.fixture
def api(client):
    client.headers["Authorization"] = f"Bearer {create_token()}"
    return client


def enabled_rev(session, org=None, review=True, **review_kw):
    """An open PR on a review-enabled project, with a review unless review=False."""
    rev = mk_rev(session, org)
    pr = session.get(PullRequest, rev.pull_request_id)
    session.get(Project, pr.project_id).review_enabled = True
    if review:
        mk_review(session, rev, **review_kw)
    session.flush()
    return rev


def test_requires_login(client, session):
    assert client.get("/inbox").status_code == 401


def test_empty(api):
    r = api.get("/inbox")
    assert r.status_code == 200 and r.json() == []


def test_item_with_review_and_draft(api, session):
    rev = enabled_rev(session, recommendation="request_changes", risk_level="high")
    session.add(ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id, body="x"))
    session.flush()
    items = api.get("/inbox").json()
    assert len(items) == 1
    it = items[0]
    assert set(it) == FIELDS
    assert it["pull_id"] == str(rev.pull_request_id)
    assert it["project_name"] == "demo" and it["number"] == 1
    assert it["revision_id"] == str(rev.id) and it["revision_status"] == "ready"
    assert it["recommendation"] == "request_changes" and it["risk_level"] == "high"
    assert it["ai_status"] == "done"
    assert it["has_draft"] is True and it["posted"] is False


def test_closed_and_disabled_excluded(api, session):
    closed = enabled_rev(session)
    session.get(PullRequest, closed.pull_request_id).state = "closed"
    off = enabled_rev(session)
    pr = session.get(PullRequest, off.pull_request_id)
    session.get(Project, pr.project_id).review_enabled = False
    session.flush()
    assert api.get("/inbox").json() == []


def test_ordering(api, session):
    bare = enabled_rev(session, review=False)
    ok = enabled_rev(session, recommendation="no_blocking_issues_found")
    bad = enabled_rev(session, recommendation="request_changes")
    mid = enabled_rev(session, recommendation="review_carefully")
    got = [i["pull_id"] for i in api.get("/inbox").json()]
    assert got == [str(r.pull_request_id) for r in (bad, mid, ok, bare)]


def test_no_revision_gives_nulls(api, session):
    rev = enabled_rev(session)
    pr = session.get(PullRequest, rev.pull_request_id)
    pr.latest_head_sha = "c" * 40  # no revision for this head yet
    session.flush()
    it = api.get("/inbox").json()[0]
    assert it["latest_head_sha"] == "c" * 40
    for k in ("revision_id", "revision_status", "recommendation", "risk_level", "ai_status"):
        assert it[k] is None
    assert it["has_draft"] is False and it["posted"] is False


def test_posted_summary(api, session):
    rev = enabled_rev(session)
    for kind, status in (("inline", "posted"), ("summary", "failed")):
        session.add(PostedComment(
            organization_id=rev.organization_id, pull_request_id=rev.pull_request_id,
            revision_id=rev.id, kind=kind, dedupe_key=kind, body_hash="h" * 64, status=status,
        ))
    session.flush()
    assert api.get("/inbox").json()[0]["posted"] is False
    session.add(PostedComment(
        organization_id=rev.organization_id, pull_request_id=rev.pull_request_id,
        revision_id=rev.id, kind="summary", dedupe_key="s2", body_hash="h" * 64,
        status="posted",
    ))
    session.flush()
    assert api.get("/inbox").json()[0]["posted"] is True


def test_posted_for_older_head_is_not_posted(api, session):
    rev = enabled_rev(session)
    session.add(PostedComment(
        organization_id=rev.organization_id, pull_request_id=rev.pull_request_id,
        revision_id=rev.id, kind="summary", dedupe_key="s", body_hash="h" * 64,
        status="posted",
    ))
    session.get(PullRequest, rev.pull_request_id).latest_head_sha = "d" * 40
    session.flush()
    assert api.get("/inbox").json()[0]["posted"] is False


def test_other_org_excluded(api, session):
    org = Organization(name="other")
    session.add(org)
    session.flush()
    enabled_rev(session, org)
    assert api.get("/inbox").json() == []


def test_at_most_three_queries(api, session, engine):
    for _ in range(3):
        enabled_rev(session)
    statements = []

    def spy(conn, cursor, statement, *a):
        statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", spy)
    try:
        assert len(api.get("/inbox").json()) == 3
    finally:
        sa.event.remove(engine, "before_cursor_execute", spy)
    assert len(statements) <= 3
