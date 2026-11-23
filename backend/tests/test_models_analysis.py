import pytest
from sqlalchemy.exc import IntegrityError

from app.models import (
    Job, Organization, Project, PullRequest, PullRequestRevision, RevisionAnalysis,
)


def _rev(session):
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    p = Project(organization_id=org.id, name="p", source_type="github", github_repo="a/b")
    session.add(p)
    session.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=p.id, number=1, title="t", author="u",
        state="open", draft=False, base_ref="main", head_ref="f", head_repo="a/b",
        html_url="https://x/1", latest_head_sha="a" * 40,
    )
    session.add(pr)
    session.flush()
    rev = PullRequestRevision(
        organization_id=org.id, pull_request_id=pr.id, head_sha="a" * 40, base_sha="b" * 40,
        status="ready",
    )
    session.add(rev)
    session.flush()
    return org, rev


def _analysis(session, org, rev, **kw):
    fields = dict(
        status="ready", risk_level="low", risk_reasons=[], changed_symbols=[], impacts=[],
        stats={},
    )
    fields.update(kw)
    a = RevisionAnalysis(organization_id=org.id, revision_id=rev.id, **fields)
    session.add(a)
    session.flush()
    return a


def _rejects(session, fn):
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            fn()


def test_unique_per_revision(session):
    org, rev = _rev(session)
    _analysis(session, org, rev)
    _rejects(session, lambda: _analysis(session, org, rev))


def test_status_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _analysis(session, org, rev, status="bogus"))


def test_risk_level_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _analysis(session, org, rev, risk_level="extreme"))


@pytest.mark.parametrize("level", ["low", "medium", "high", "unknown"])
def test_risk_levels_accepted(session, level):
    org, rev = _rev(session)
    _analysis(session, org, rev, risk_level=level)


def test_json_round_trip(session):
    org, rev = _rev(session)
    a = _analysis(
        session, org, rev, status="failed", error="boom", risk_level="high",
        risk_reasons=["r1", "r2"],
        changed_symbols=[{"qualname": "a.b", "start_line": 3, "is_public": True}],
        impacts=[{"symbol": {"name": "b"}, "callers": [{"path": "x.py", "line": 2}]}],
        stats={"files_indexed": 4, "base_files_skipped": 0},
    )
    aid = a.id
    session.expire_all()
    got = session.get(RevisionAnalysis, aid)
    assert got.status == "failed" and got.error == "boom" and got.risk_level == "high"
    assert got.risk_reasons == ["r1", "r2"]
    assert got.changed_symbols == [{"qualname": "a.b", "start_line": 3, "is_public": True}]
    assert got.impacts[0]["callers"][0] == {"path": "x.py", "line": 2}
    assert got.stats == {"files_indexed": 4, "base_files_skipped": 0}
    assert got.organization_id == org.id and got.created_at is not None


def test_job_kind_allows_analyze_revision(session):
    org, _ = _rev(session)
    for kind in ("poll_project", "ingest_revision", "analyze_revision"):
        session.add(Job(organization_id=org.id, kind=kind, dedupe_key="k", payload={}))
        session.flush()
    _rejects(
        session,
        lambda: (session.add(Job(organization_id=org.id, kind="bogus", dedupe_key="z")),
                 session.flush()),
    )
