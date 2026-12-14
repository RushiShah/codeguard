from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from app.models import Job, PostedComment, ReviewDraft
from tests.test_models_tools import _rejects, _rev


def _draft(session, org, rev, **kw):
    fields = dict(body="hello")
    fields.update(kw)
    d = ReviewDraft(organization_id=org.id, revision_id=rev.id, **fields)
    session.add(d)
    session.flush()
    return d


def _posted(session, org, rev, **kw):
    fields = dict(
        kind="summary", dedupe_key="summary", body_hash="a" * 64, status="posted",
        pull_request_id=rev.pull_request_id, revision_id=rev.id,
    )
    fields.update(kw)
    c = PostedComment(organization_id=org.id, **fields)
    session.add(c)
    session.flush()
    return c


def test_draft_unique_per_revision(session):
    org, rev = _rev(session)
    _draft(session, org, rev)
    _rejects(session, lambda: _draft(session, org, rev))


def test_draft_defaults_and_nullables(session):
    org, rev = _rev(session)
    d = _draft(session, org, rev)
    assert d.seeded_hash is None
    assert d.updated_at.tzinfo is not None
    assert abs((datetime.now(timezone.utc) - d.updated_at).total_seconds()) < 60


def test_draft_round_trip(session):
    org, rev = _rev(session)
    d = _draft(session, org, rev, body="x" * 5000, seeded_hash="b" * 64)
    session.expire_all()
    got = session.get(ReviewDraft, d.id)
    assert got.body == "x" * 5000 and got.seeded_hash == "b" * 64
    assert got.revision_id == rev.id and got.organization_id == org.id


def test_posted_unique_pr_kind_key(session):
    org, rev = _rev(session)
    _posted(session, org, rev)
    _rejects(session, lambda: _posted(session, org, rev))
    _posted(session, org, rev, dedupe_key="fp1", kind="inline")
    _posted(session, org, rev, dedupe_key="fp2", kind="inline")
    _rejects(session, lambda: _posted(session, org, rev, dedupe_key="fp2", kind="inline"))
    _posted(session, org, rev, dedupe_key="fp1", kind="summary")


def test_posted_kind_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _posted(session, org, rev, kind="bogus"))


@pytest.mark.parametrize("kind", ["summary", "inline"])
def test_posted_kinds_accepted(session, kind):
    org, rev = _rev(session)
    _posted(session, org, rev, kind=kind)


def test_posted_status_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _posted(session, org, rev, status="bogus"))


@pytest.mark.parametrize("st", ["posted", "failed", "skipped"])
def test_posted_statuses_accepted(session, st):
    org, rev = _rev(session)
    _posted(session, org, rev, status=st)


def test_posted_defaults_nullables(session):
    org, rev = _rev(session)
    c = _posted(session, org, rev, revision_id=None)
    assert c.revision_id is None and c.github_comment_id is None
    assert c.path is None and c.line is None and c.error is None and c.posted_at is None
    assert c.created_at is not None


def test_posted_body_hash_required(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _posted(session, org, rev, body_hash=None))


def test_posted_round_trip(session):
    org, rev = _rev(session)
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    c = _posted(
        session, org, rev, kind="inline", dedupe_key="f" * 128, github_comment_id=2**40,
        path="a/" + "b" * 1000, line=42, status="failed", error="rate_limited", posted_at=when,
    )
    session.expire_all()
    got = session.get(PostedComment, c.id)
    assert got.github_comment_id == 2**40 and got.line == 42 and got.error == "rate_limited"
    assert got.path == "a/" + "b" * 1000 and got.posted_at == when
    assert got.pull_request_id == rev.pull_request_id and got.revision_id == rev.id


def test_job_kind_allows_post_review(session):
    org, _ = _rev(session)
    session.add(Job(organization_id=org.id, kind="post_review", dedupe_key="k", payload={}))
    session.flush()
    _rejects(
        session,
        lambda: (session.add(Job(organization_id=org.id, kind="bogus", dedupe_key="z")),
                 session.flush()),
    )
