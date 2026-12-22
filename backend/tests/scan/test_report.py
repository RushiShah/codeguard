import uuid

from app.models import ScanToolRun
from app.org import get_or_create_default_org
from app.scan import report

from ..api.test_scans_api import mk_f, mk_project, mk_scan


def test_gaps_and_tool_runs_round_trip(session):
    p = mk_project(session)
    gaps = [{"kind": "tool_not_run", "count": 1, "detail": "semgrep: unavailable",
             "examples": []}]
    sc = mk_scan(session, p, gaps=gaps)
    for tool in ("ruff", "semgrep"):
        session.add(ScanToolRun(
            organization_id=sc.organization_id, scan_id=sc.id, tool=tool, status="ok",
            version="1", duration_ms=3, findings_total=2, findings_stored=1, error=None,
        ))
    session.flush()
    d = report.scan_detail(session, sc.organization_id, sc.id)
    assert d.gaps == gaps
    assert [(r.tool, r.status, r.findings_total, r.findings_stored) for r in d.tool_runs] == [
        ("ruff", "ok", 2, 1), ("semgrep", "ok", 2, 1)
    ]


def test_counts_exclude_false_positives_and_report_them(session):
    sc = mk_scan(session, mk_project(session))
    mk_f(session, sc, severity="high")
    mk_f(session, sc, severity="high", triage="likely_false_positive", path="b.py")
    mk_f(session, sc, severity="low", triage="unsure", path="c.py")
    d = report.scan_detail(session, sc.organization_id, sc.id)
    assert d.counts.by_severity["high"] == 1 and d.counts.by_severity["low"] == 1
    assert d.likely_false_positive == 1


def test_unknown_and_foreign_scan_is_none(session):
    org = get_or_create_default_org(session)
    assert report.scan_detail(session, org.id, uuid.uuid4()) is None
    sc = mk_scan(session, mk_project(session))
    assert report.scan_detail(session, uuid.uuid4(), sc.id) is None


def test_malformed_hotspots_are_skipped(session):
    sc = mk_scan(session, mk_project(session), stats={"hotspots": [
        {"path": "a.py", "score": 1.0, "reasons": []}, {"bad": 1}, "x"]})
    d = report.scan_detail(session, sc.organization_id, sc.id)
    assert [h.path for h in d.hotspots] == ["a.py"]
