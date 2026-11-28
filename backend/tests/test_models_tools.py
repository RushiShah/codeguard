import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from app.models import (
    Finding, Job, Organization, Project, PullRequest, PullRequestRevision, ToolRun,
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


def _run(session, org, rev, **kw):
    fields = dict(
        tool="ruff", status="ok", version="0.5.0", duration_ms=12, findings_total=3,
        findings_stored=2, error=None,
    )
    fields.update(kw)
    r = ToolRun(organization_id=org.id, revision_id=rev.id, **fields)
    session.add(r)
    session.flush()
    return r


def _finding(session, org, rev, **kw):
    fields = dict(
        tool="ruff", rule_id="F401", severity="low", confidence="high", title="Unused import",
        description="desc", path="a.py", start_line=1, end_line=2, snippet="import os",
        why="because", suggested_fix="remove it", in_diff=True, fingerprint="f" * 64,
    )
    fields.update(kw)
    f = Finding(organization_id=org.id, revision_id=rev.id, **fields)
    session.add(f)
    session.flush()
    return f


def _rejects(session, fn):
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            fn()


def test_tool_run_unique_per_revision_tool(session):
    org, rev = _rev(session)
    _run(session, org, rev)
    _rejects(session, lambda: _run(session, org, rev))
    _run(session, org, rev, tool="semgrep")


def test_tool_run_status_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _run(session, org, rev, status="bogus"))


@pytest.mark.parametrize("status", ["ok", "unavailable", "timeout", "failed", "output_too_large"])
def test_tool_run_statuses_accepted(session, status):
    org, rev = _rev(session)
    _run(session, org, rev, status=status)


def test_tool_run_round_trip(session):
    org, rev = _rev(session)
    r = _run(session, org, rev, status="failed", version=None, error="boom")
    rid = r.id
    session.expire_all()
    got = session.get(ToolRun, rid)
    assert got.revision_id == rev.id and got.organization_id == org.id
    assert got.tool == "ruff" and got.status == "failed" and got.version is None
    assert got.duration_ms == 12 and got.findings_total == 3 and got.findings_stored == 2
    assert got.error == "boom" and got.created_at is not None


def test_finding_unique_per_revision_fingerprint(session):
    org, rev = _rev(session)
    _finding(session, org, rev)
    _rejects(session, lambda: _finding(session, org, rev))
    _finding(session, org, rev, fingerprint="e" * 64)


def test_finding_severity_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _finding(session, org, rev, severity="bogus"))


def test_finding_confidence_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _finding(session, org, rev, confidence="bogus"))


def test_finding_source_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _finding(session, org, rev, source="bogus"))


@pytest.mark.parametrize("sev", ["critical", "high", "medium", "low", "info"])
def test_finding_severities_accepted(session, sev):
    org, rev = _rev(session)
    _finding(session, org, rev, severity=sev)


def test_finding_round_trip(session):
    org, rev = _rev(session)
    f = _finding(session, org, rev, source="ai_suspected", confidence="medium", suggested_fix=None)
    fid = f.id
    session.expire_all()
    got = session.get(Finding, fid)
    assert got.revision_id == rev.id and got.organization_id == org.id
    assert got.tool == "ruff" and got.rule_id == "F401" and got.severity == "low"
    assert got.confidence == "medium" and got.source == "ai_suspected"
    assert got.title == "Unused import" and got.description == "desc"
    assert got.path == "a.py" and got.start_line == 1 and got.end_line == 2
    assert got.snippet == "import os" and got.why == "because" and got.suggested_fix is None
    assert got.in_diff is True and got.fingerprint == "f" * 64 and got.created_at is not None


def test_finding_defaults(session):
    org, rev = _rev(session)
    session.execute(
        sa.text(
            "insert into findings (id, organization_id, revision_id, tool, rule_id, severity,"
            " confidence, title, description, path, start_line, end_line, snippet, why,"
            " fingerprint) values (gen_random_uuid(), :o, :r, 't', 'r', 'low', 'high', 't', 'd',"
            " 'p', 1, 1, 's', 'w', 'x')"
        ),
        {"o": org.id, "r": rev.id},
    )
    got = session.scalars(sa.select(Finding)).one()
    assert got.source == "tool_confirmed" and got.in_diff is False


def test_finding_python_defaults(session):
    org, rev = _rev(session)
    f = Finding(
        organization_id=org.id, revision_id=rev.id, tool="t", rule_id="r", severity="low",
        confidence="high", title="t", description="d", path="p", start_line=1, end_line=1,
        snippet="s", why="w", fingerprint="1" * 64,
    )
    session.add(f)
    session.flush()
    assert f.source == "tool_confirmed" and f.in_diff is False


def test_revision_with_findings_still_queryable(session):
    org, rev = _rev(session)
    _run(session, org, rev)
    _finding(session, org, rev)
    session.expire_all()
    got = session.get(PullRequestRevision, rev.id)
    assert got is not None and got.head_sha == "a" * 40


def test_job_kind_allows_run_tools(session):
    org, _ = _rev(session)
    session.add(Job(organization_id=org.id, kind="run_tools", dedupe_key="k", payload={}))
    session.flush()
    _rejects(
        session,
        lambda: (session.add(Job(organization_id=org.id, kind="bogus", dedupe_key="z")),
                 session.flush()),
    )
