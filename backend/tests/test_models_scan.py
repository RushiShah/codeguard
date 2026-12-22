import pytest
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.models import (
    Job, LlmUsage, Organization, Project, Scan, ScanFinding, ScanToolRun, Snapshot,
)


def _scan(session, **kw):
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    p = Project(organization_id=org.id, name="p", source_type="github", github_repo="a/b")
    session.add(p)
    session.flush()
    snap = Snapshot(organization_id=org.id, project_id=p.id, source_ref="main", status="ready")
    session.add(snap)
    session.flush()
    s = Scan(organization_id=org.id, project_id=p.id, snapshot_id=snap.id, **kw)
    session.add(s)
    session.flush()
    return org, s


def _finding(session, org, scan, **kw):
    fields = dict(
        tool="ruff", rule_id="F401", severity="low", confidence="high", title="t",
        description="d", path="a.py", start_line=1, end_line=2, snippet="s", why="w",
        fingerprint="f" * 64,
    )
    fields.update(kw)
    f = ScanFinding(organization_id=org.id, scan_id=scan.id, **fields)
    session.add(f)
    session.flush()
    return f


def _run(session, org, scan, **kw):
    fields = dict(
        tool="ruff", status="ok", version="1", duration_ms=1, findings_total=1,
        findings_stored=1,
    )
    fields.update(kw)
    r = ScanToolRun(organization_id=org.id, scan_id=scan.id, **fields)
    session.add(r)
    session.flush()
    return r


def test_scan_defaults(session):
    _, s = _scan(session)
    assert s.status == "queued"
    assert s.ai_status == "pending"
    assert s.gaps == [] and s.stats == {}
    assert s.input_tokens == 0 and s.output_tokens == 0
    assert s.error is None and s.started_at is None


def test_scan_bad_status(session):
    with pytest.raises(IntegrityError):
        _scan(session, status="bogus")


def test_finding_defaults_and_bad_values(session):
    org, s = _scan(session)
    f = _finding(session, org, s)
    assert f.source == "tool_confirmed" and f.hotspot_rank is None
    for bad in (dict(severity="x"), dict(confidence="x"), dict(source="x"), dict(triage="x")):
        with pytest.raises(IntegrityError):
            with session.begin_nested():
                _finding(session, org, s, fingerprint="e" * 64, **bad)


def test_finding_unique_fingerprint(session):
    org, s = _scan(session)
    _finding(session, org, s)
    with pytest.raises(IntegrityError):
        _finding(session, org, s)


def test_tool_run_unique_and_status(session):
    org, s = _scan(session)
    _run(session, org, s)
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            _run(session, org, s)
    with pytest.raises(IntegrityError):
        _run(session, org, s, tool="semgrep", status="bogus")


@pytest.mark.parametrize("kind", ["scan_tools", "scan_report"])
def test_job_scan_kinds(session, kind):
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    session.add(Job(organization_id=org.id, kind=kind, dedupe_key="k"))
    session.flush()


def test_job_bad_kind(session):
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    session.add(Job(organization_id=org.id, kind="nope", dedupe_key="k"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_llm_usage_without_scan_or_revision(session):
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    u = LlmUsage(
        organization_id=org.id, scan_id=None, revision_id=None, provider="a", model="m",
        input_tokens=1, output_tokens=1, status="ok",
    )
    session.add(u)
    session.flush()


def test_llm_usage_scan_id(session):
    org, s = _scan(session)
    u = LlmUsage(
        organization_id=org.id, scan_id=s.id, provider="a", model="m", input_tokens=1,
        output_tokens=1, status="ok",
    )
    session.add(u)
    session.flush()
    assert u.scan_id == s.id


def test_scan_settings_defaults():
    s = Settings(_env_file=None)
    assert (s.scan_max_findings_per_tool, s.scan_top_findings) == (2000, 20)
    assert (s.scan_ai_max_files, s.scan_ai_max_file_chars) == (15, 12_000)
