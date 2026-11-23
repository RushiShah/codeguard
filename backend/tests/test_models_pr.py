from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import (
    Job, Organization, Project, PullRequest, PullRequestFile, PullRequestRevision,
)


def _project(session):
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    p = Project(organization_id=org.id, name="p", source_type="github", github_repo="a/b")
    session.add(p)
    session.flush()
    return org, p


def _pr(session, org, p, number=1, **kw):
    fields = dict(
        title="t", author="u", state="open", draft=False, base_ref="main",
        head_ref="feat", head_repo="a/b", html_url="https://x/1", latest_head_sha="a" * 40,
    )
    fields.update(kw)
    pr = PullRequest(organization_id=org.id, project_id=p.id, number=number, **fields)
    session.add(pr)
    session.flush()
    return pr


def _rev(session, org, pr, head="a" * 40, **kw):
    fields = dict(base_sha="b" * 40, status="pending", files_total=0, patches_truncated=False)
    fields.update(kw)
    rev = PullRequestRevision(
        organization_id=org.id, pull_request_id=pr.id, head_sha=head, **fields
    )
    session.add(rev)
    session.flush()
    return rev


def _file(session, org, rev, path="a.py", **kw):
    fields = dict(
        status="modified", additions=1, deletions=0, patch_available=True, changed_ranges=[[1, 2]]
    )
    fields.update(kw)
    f = PullRequestFile(organization_id=org.id, revision_id=rev.id, path=path, **fields)
    session.add(f)
    session.flush()
    return f


def _job(session, org, **kw):
    fields = dict(
        kind="poll_project", dedupe_key="k", payload={}, status="queued", attempts=0,
        run_after=datetime.now(timezone.utc),
    )
    fields.update(kw)
    j = Job(organization_id=org.id, **fields)
    session.add(j)
    session.flush()
    return j


def _rejects(session, fn):
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            fn()


def test_project_polling_defaults(session):
    _, p = _project(session)
    session.expire_all()
    p = session.get(Project, p.id)
    assert p.review_enabled is False
    assert p.pulls_etag is None
    assert p.last_polled_at is None


def test_pr_unique_per_project_number(session):
    org, p = _project(session)
    _pr(session, org, p, number=1)
    _rejects(session, lambda: _pr(session, org, p, number=1))
    _pr(session, org, p, number=2)


def test_pr_state_check(session):
    org, p = _project(session)
    _rejects(session, lambda: _pr(session, org, p, state="bogus"))


def test_revision_unique_and_check(session):
    org, p = _project(session)
    pr = _pr(session, org, p)
    rev = _rev(session, org, pr)
    assert rev.snapshot_id is None and rev.error is None
    _rejects(session, lambda: _rev(session, org, pr))
    _rejects(session, lambda: _rev(session, org, pr, head="c" * 40, status="bogus"))


def test_file_unique_and_defaults(session):
    org, p = _project(session)
    rev = _rev(session, org, _pr(session, org, p))
    f = _file(session, org, rev)
    assert f.patch is None and f.previous_path is None
    _rejects(session, lambda: _file(session, org, rev))
    _file(session, org, rev, path="b.py")


def test_job_checks(session):
    org, _ = _project(session)
    _rejects(session, lambda: _job(session, org, kind="bogus"))
    _rejects(session, lambda: _job(session, org, status="bogus"))
    j = _job(session, org, dedupe_key="other")
    assert j.max_attempts == 3 and j.locked_at is None and j.last_error is None


def test_job_partial_unique_dedupe(session):
    org, _ = _project(session)
    first = _job(session, org, status="queued")
    _rejects(session, lambda: _job(session, org, status="queued"))
    _rejects(session, lambda: _job(session, org, status="running"))
    first.status = "done"
    session.flush()
    _job(session, org, status="queued")
    # different kind, same key is fine
    _job(session, org, kind="ingest_revision", status="queued")
