import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.auth import create_token
from app.config import get_settings
from app.models import (
    Job, Organization, Project, Scan, ScanFinding, ScanToolRun, Snapshot,
)
from app.org import get_or_create_default_org
from app.review.tools.runner import SECRET_LINE_MARKER

SEVERITIES = ("critical", "high", "medium", "low", "info")
SCAN_OUT = {
    "id", "project_id", "snapshot_id", "status", "error", "started_at", "finished_at",
    "created_at", "ai_status", "ai_error", "ai_model", "ai_summary", "input_tokens",
    "output_tokens",
}
FINDING_OUT = {
    "id", "tool", "rule_id", "severity", "confidence", "source", "title", "description", "path",
    "start_line", "end_line", "snippet", "why", "suggested_fix", "triage", "triage_note",
    "hotspot_rank",
}


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", secrets.token_hex(32))


@pytest.fixture
def api(client):
    client.headers["Authorization"] = f"Bearer {create_token()}"
    return client


_n = [0]


def mk_project(session, org=None, name="demo", source_type="zip", **kw):
    org = org or get_or_create_default_org(session)
    p = Project(organization_id=org.id, name=name, source_type=source_type, **kw)
    session.add(p)
    session.flush()
    return p


def mk_snap(session, project, ref="main", status="ready", age=0):
    s = Snapshot(
        organization_id=project.organization_id, project_id=project.id, source_ref=ref,
        status=status, stack={"languages": ["python"]},
        created_at=datetime.now(timezone.utc) - timedelta(minutes=age),
    )
    session.add(s)
    session.flush()
    return s


def mk_scan(session, project, snap=None, status="ready", age=0, **kw):
    snap = snap or mk_snap(session, project)
    sc = Scan(
        organization_id=project.organization_id, project_id=project.id, snapshot_id=snap.id,
        status=status, created_at=datetime.now(timezone.utc) - timedelta(minutes=age), **kw,
    )
    session.add(sc)
    session.flush()
    return sc


def mk_f(session, scan, *, tool="semgrep", severity="medium", confidence="high",
         source="tool_confirmed", path="a.py", line=1, triage=None, rank=None, title="t",
         snippet="x", **kw):
    _n[0] += 1
    f = ScanFinding(
        organization_id=scan.organization_id, scan_id=scan.id, tool=tool, rule_id="r",
        severity=severity, confidence=confidence, source=source, title=title,
        description="d", path=path, start_line=line, end_line=line, snippet=snippet, why="w",
        fingerprint=f"fp{_n[0]}", triage=triage, hotspot_rank=rank, **kw,
    )
    session.add(f)
    session.flush()
    return f


def ids(items):
    return [i["id"] for i in items]


# ---- auth ----

def test_every_route_requires_login(client):
    u = uuid.uuid4()
    calls = [
        ("post", f"/projects/{u}/scans"), ("get", f"/projects/{u}/scans"), ("get", "/scans"),
        ("get", f"/scans/{u}"), ("get", f"/scans/{u}/top"), ("get", f"/scans/{u}/findings"),
        ("get", f"/scans/{u}/export.md"),
    ]
    for method, url in calls:
        assert getattr(client, method)(url).status_code == 401, url


# ---- create ----

def test_create_picks_newest_ready_snapshot(api, session):
    p = mk_project(session)
    mk_snap(session, p, "old", age=10)
    new = mk_snap(session, p, "new", age=1)
    mk_snap(session, p, "failed", status="failed", age=0)
    r = api.post(f"/projects/{p.id}/scans", json={"snapshot_id": None})
    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body) == SCAN_OUT and "organization_id" not in body
    assert body["snapshot_id"] == str(new.id) and body["status"] == "queued"
    assert body["ai_status"] == "pending"
    job = session.scalars(sa.select(Job).where(Job.kind == "scan_tools")).one()
    assert job.payload == {"scan_id": body["id"]}


def test_create_without_body_field_and_github_project(api, session):
    p = mk_project(session, source_type="github", github_repo="o/r")
    mk_snap(session, p)
    assert api.post(f"/projects/{p.id}/scans", json={}).status_code == 201


def test_create_explicit_snapshot(api, session):
    p = mk_project(session)
    old = mk_snap(session, p, "old", age=10)
    mk_snap(session, p, "new")
    r = api.post(f"/projects/{p.id}/scans", json={"snapshot_id": str(old.id)})
    assert r.status_code == 201 and r.json()["snapshot_id"] == str(old.id)


def test_create_foreign_project_snapshot_is_404(api, session):
    p = mk_project(session)
    other = mk_project(session, name="other")
    foreign = mk_snap(session, other)
    r = api.post(f"/projects/{p.id}/scans", json={"snapshot_id": str(foreign.id)})
    assert r.status_code == 404
    assert api.post(
        f"/projects/{p.id}/scans", json={"snapshot_id": str(uuid.uuid4())}
    ).status_code == 404
    assert session.scalars(sa.select(Scan)).all() == []


def test_create_other_org_project_and_snapshot_404(api, session):
    org = Organization(name="other")
    session.add(org)
    session.flush()
    p = mk_project(session, org)
    mk_snap(session, p)
    assert api.post(f"/projects/{p.id}/scans", json={}).status_code == 404
    assert api.post(f"/projects/{uuid.uuid4()}/scans", json={}).status_code == 404


def test_create_without_ready_snapshot_is_409(api, session):
    p = mk_project(session)
    r = api.post(f"/projects/{p.id}/scans", json={})
    assert r.status_code == 409 and r.json()["detail"] == "No snapshot to scan"
    mk_snap(session, p, status="failed")
    assert api.post(f"/projects/{p.id}/scans", json={}).status_code == 409


def test_create_explicit_failed_snapshot_is_409(api, session):
    p = mk_project(session)
    bad = mk_snap(session, p, status="failed")
    r = api.post(f"/projects/{p.id}/scans", json={"snapshot_id": str(bad.id)})
    assert r.status_code == 409


def test_second_active_scan_is_409(api, session):
    p = mk_project(session)
    mk_snap(session, p)
    assert api.post(f"/projects/{p.id}/scans", json={}).status_code == 201
    r = api.post(f"/projects/{p.id}/scans", json={})
    assert r.status_code == 409
    assert r.json()["detail"] == "A scan of this snapshot is already running"
    assert len(session.scalars(sa.select(Scan)).all()) == 1


@pytest.mark.parametrize("status", ["queued", "running"])
def test_active_statuses_block_but_finished_do_not(api, session, status):
    p = mk_project(session)
    snap = mk_snap(session, p)
    mk_scan(session, p, snap, status=status)
    assert api.post(f"/projects/{p.id}/scans", json={}).status_code == 409


@pytest.mark.parametrize("status", ["ready", "failed"])
def test_finished_scan_allows_another(api, session, status):
    p = mk_project(session)
    snap = mk_snap(session, p)
    mk_scan(session, p, snap, status=status)
    assert api.post(f"/projects/{p.id}/scans", json={}).status_code == 201


def test_create_rejects_unknown_fields_and_bad_ids(api, session):
    p = mk_project(session)
    mk_snap(session, p)
    assert api.post(f"/projects/{p.id}/scans", json={"organization_id": "x"}).status_code == 422
    assert api.post(f"/projects/{p.id}/scans", json={"snapshot_id": "nope"}).status_code == 422
    assert api.post("/projects/nope/scans", json={}).status_code == 422


# ---- lists ----

def test_project_scan_list_newest_first_and_scoped(api, session):
    p = mk_project(session)
    old = mk_scan(session, p, age=5)
    new = mk_scan(session, p, age=1)
    other = mk_project(session, name="o2")
    mk_scan(session, other)
    got = api.get(f"/projects/{p.id}/scans").json()
    assert ids(got) == [str(new.id), str(old.id)]
    assert set(got[0]) == SCAN_OUT
    assert api.get(f"/projects/{uuid.uuid4()}/scans").status_code == 404


def test_list_caps_at_100(api, session):
    p = mk_project(session)
    snap = mk_snap(session, p)
    for i in range(102):
        mk_scan(session, p, snap, age=i)
    assert len(api.get(f"/projects/{p.id}/scans").json()) == 100
    assert len(api.get("/scans").json()) == 100


def test_all_scans_items(api, session):
    p = mk_project(session, name="Alpha")
    snap = mk_snap(session, p, ref="zip:abc")
    sc = mk_scan(session, p, snap)
    mk_f(session, sc, severity="high")
    mk_f(session, sc, severity="high", path="b.py")
    mk_f(session, sc, severity="low", path="c.py")
    mk_f(session, sc, severity="critical", triage="likely_false_positive", path="d.py")
    [item] = api.get("/scans").json()
    assert set(item) == SCAN_OUT | {
        "project_name", "snapshot_ref", "findings_total", "severity_counts"
    }
    assert item["project_name"] == "Alpha" and item["snapshot_ref"] == "zip:abc"
    assert item["findings_total"] == 3
    assert item["severity_counts"] == {
        "critical": 0, "high": 2, "medium": 0, "low": 1, "info": 0
    }


def test_all_scans_other_org_excluded(api, session):
    org = Organization(name="other")
    session.add(org)
    session.flush()
    p = mk_project(session, org)
    mk_scan(session, p)
    assert api.get("/scans").json() == []


def test_all_scans_bounded_queries(api, session, engine):
    for i in range(4):
        p = mk_project(session, name=f"p{i}")
        sc = mk_scan(session, p)
        mk_f(session, sc)
    statements = []

    def spy(conn, cursor, statement, *a):
        statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", spy)
    try:
        assert len(api.get("/scans").json()) == 4
    finally:
        sa.event.remove(engine, "before_cursor_execute", spy)
    assert len(statements) <= 4


# ---- detail ----

def test_detail(api, session):
    p = mk_project(session, name="Alpha", privacy_mode="tools_only")
    snap = mk_snap(session, p, ref="zip:abc")
    sc = mk_scan(
        session, p, snap, ai_status="skipped_privacy", ai_summary=None,
        gaps=[{"kind": "binary_skipped", "count": 1, "detail": "d", "examples": ["x.bin"]}],
        stats={"hotspots": [{"path": "a.py", "score": 3.5, "reasons": ["large file"]}]},
    )
    session.add(ScanToolRun(
        organization_id=sc.organization_id, scan_id=sc.id, tool="semgrep", status="ok",
        version="1.0", duration_ms=5, findings_total=4, findings_stored=3, error=None,
    ))
    mk_f(session, sc, severity="high", tool="semgrep")
    mk_f(session, sc, severity="low", tool="ruff", path="b.py")
    mk_f(session, sc, severity="high", tool="ai", source="ai_suspected", path="c.py")
    mk_f(session, sc, severity="critical", tool="semgrep", triage="likely_false_positive",
         path="d.py")
    body = api.get(f"/scans/{sc.id}").json()
    assert set(body) >= SCAN_OUT | {
        "project_name", "privacy_mode", "snapshot_ref", "stack", "gaps", "tool_runs", "counts",
        "likely_false_positive", "hotspots",
    }
    assert "organization_id" not in body and "scan_id" not in str(body.keys())
    assert body["project_name"] == "Alpha" and body["privacy_mode"] == "tools_only"
    assert body["snapshot_ref"] == "zip:abc" and body["stack"] == {"languages": ["python"]}
    assert body["gaps"][0]["kind"] == "binary_skipped"
    assert body["tool_runs"] == [{
        "tool": "semgrep", "status": "ok", "duration_ms": 5, "findings_total": 4,
        "findings_stored": 3, "error": None,
    }]
    assert body["counts"]["by_severity"]["high"] == 2
    assert body["counts"]["by_severity"]["critical"] == 0
    assert body["counts"]["by_source"] == {"tool_confirmed": 2, "ai_suspected": 1}
    assert body["counts"]["by_tool"] == {"semgrep": 1, "ruff": 1, "ai": 1}
    assert body["likely_false_positive"] == 1
    assert body["hotspots"] == [{"path": "a.py", "score": 3.5, "reasons": ["large file"]}]


def test_detail_without_hotspots_or_findings(api, session):
    sc = mk_scan(session, mk_project(session))
    body = api.get(f"/scans/{sc.id}").json()
    assert body["hotspots"] == [] and body["likely_false_positive"] == 0
    assert sum(body["counts"]["by_severity"].values()) == 0


def test_unknown_foreign_and_malformed_ids(api, session):
    org = Organization(name="other")
    session.add(org)
    session.flush()
    foreign = mk_scan(session, mk_project(session, org))
    for sid in (uuid.uuid4(), foreign.id):
        for suffix in ("", "/top", "/findings", "/export.md"):
            r = api.get(f"/scans/{sid}{suffix}")
            assert r.status_code == 404, (sid, suffix)
    assert api.get("/scans/not-a-uuid").status_code == 422


# ---- top ----

def test_top_ordering(api, session):
    sc = mk_scan(session, mk_project(session))
    a = mk_f(session, sc, severity="critical", source="tool_confirmed", path="z.py")
    b = mk_f(session, sc, severity="critical", source="ai_suspected", tool="ai", path="a.py")
    c = mk_f(session, sc, severity="high", rank=2, path="a.py")
    d = mk_f(session, sc, severity="high", rank=1, path="z.py")
    e = mk_f(session, sc, severity="high", rank=None, path="a.py", line=9)
    f = mk_f(session, sc, severity="high", confidence="low", rank=1, path="a.py")
    g = mk_f(session, sc, severity="info", path="a.py")
    mk_f(session, sc, severity="critical", triage="likely_false_positive", path="fp.py")
    got = api.get(f"/scans/{sc.id}/top").json()
    assert ids(got) == [str(x.id) for x in (a, b, d, c, e, f, g)]
    assert set(got[0]) == FINDING_OUT


def test_top_limit(api, session):
    sc = mk_scan(session, mk_project(session))
    for i in range(30):
        mk_f(session, sc, path=f"f{i:02}.py")
    assert len(api.get(f"/scans/{sc.id}/top").json()) == get_settings().scan_top_findings
    assert len(api.get(f"/scans/{sc.id}/top?limit=3").json()) == 3
    assert len(api.get(f"/scans/{sc.id}/top?limit=100").json()) == 30
    assert api.get(f"/scans/{sc.id}/top?limit=101").status_code == 422
    assert api.get(f"/scans/{sc.id}/top?limit=0").status_code == 422


# ---- findings ----

def test_findings_filters_and_pagination(api, session):
    sc = mk_scan(session, mk_project(session))
    mk_f(session, sc, severity="high", tool="semgrep", path="a.py")
    mk_f(session, sc, severity="low", tool="ruff", path="b.py")
    mk_f(session, sc, severity="high", tool="ai", source="ai_suspected", path="c.py")
    url = f"/scans/{sc.id}/findings"
    page = api.get(url).json()
    assert set(page) == {"items", "total"} and page["total"] == 3
    assert set(page["items"][0]) == FINDING_OUT
    assert api.get(url + "?severity=high").json()["total"] == 2
    assert api.get(url + "?source=ai_suspected").json()["total"] == 1
    assert api.get(url + "?tool=ruff").json()["total"] == 1
    assert api.get(url + "?tool=ai").json()["total"] == 1
    assert api.get(url + "?severity=nope").status_code == 422
    assert api.get(url + "?source=nope").status_code == 422
    assert api.get(url + "?tool=nope").status_code == 422
    p1 = api.get(url + "?limit=2&offset=0").json()
    p2 = api.get(url + "?limit=2&offset=2").json()
    assert p1["total"] == p2["total"] == 3 and len(p1["items"]) == 2 and len(p2["items"]) == 1
    assert not set(ids(p1["items"])) & set(ids(p2["items"]))
    assert api.get(url + "?limit=201").status_code == 422
    assert api.get(url + "?limit=0").status_code == 422
    assert api.get(url + "?offset=-1").status_code == 422


def test_findings_q_is_literal_case_insensitive_substring(api, session):
    sc = mk_scan(session, mk_project(session))
    pct = mk_f(session, sc, path="src/100%_done.py")
    mk_f(session, sc, path="src/1000xdone.py")
    back = mk_f(session, sc, path="src\\win.py")
    mk_f(session, sc, path="src/Other.py")
    url = f"/scans/{sc.id}/findings"
    assert ids(api.get(url, params={"q": "%_"}).json()["items"]) == [str(pct.id)]
    assert api.get(url, params={"q": "_"}).json()["total"] == 1
    assert api.get(url, params={"q": "%"}).json()["total"] == 1
    assert ids(api.get(url, params={"q": "\\"}).json()["items"]) == [str(back.id)]
    assert api.get(url, params={"q": "OTHER"}).json()["total"] == 1
    assert api.get(url, params={"q": "src/"}).json()["total"] == 3
    assert api.get(url, params={"q": "x" * 200}).status_code == 200
    assert api.get(url, params={"q": "x" * 201}).status_code == 422


def test_false_positives_hidden_by_default(api, session):
    sc = mk_scan(session, mk_project(session))
    keep = mk_f(session, sc, path="a.py")
    unsure = mk_f(session, sc, path="b.py", triage="unsure")
    fp = mk_f(session, sc, path="c.py", triage="likely_false_positive")
    url = f"/scans/{sc.id}/findings"
    page = api.get(url).json()
    assert page["total"] == 2 and set(ids(page["items"])) == {str(keep.id), str(unsure.id)}
    page = api.get(url + "?include_false_positives=true").json()
    assert page["total"] == 3 and str(fp.id) in ids(page["items"])


# ---- export ----

def test_export_headers_and_structure(api, session):
    p = mk_project(session, name="Alpha")
    sc = mk_scan(session, p, ai_summary="AI wrote this", ai_status="done", gaps=[
        {"kind": "binary_skipped", "count": 2, "detail": "binary files are not scanned",
         "examples": ["x.bin"]}],
        stats={"hotspots": [{"path": "hot.py", "score": 9.0, "reasons": ["large file"]}]})
    mk_f(session, sc, severity="high", path="a.py", title="Bad thing")
    mk_f(session, sc, severity="high", tool="ai", source="ai_suspected", path="b.py")
    r = api.get(f"/scans/{sc.id}/export.md")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/markdown; charset=utf-8"
    assert r.headers["x-content-type-options"] == "nosniff"
    cd = r.headers["content-disposition"]
    assert cd.startswith("attachment") and "Alpha" not in cd
    md = r.text
    for needle in ("Alpha", "hot.py", "binary files are not scanned", "Bad thing", "a.py"):
        assert needle in md
    assert "AI-suggested, untrusted" in md and "AI wrote this" in md


@pytest.mark.parametrize("status", ["queued", "running"])
def test_export_of_unfinished_scan_is_409(api, session, status):
    sc = mk_scan(session, mk_project(session), status=status)
    r = api.get(f"/scans/{sc.id}/export.md")
    assert r.status_code == 409 and r.json()["detail"] == "Scan is not finished"


def test_export_of_failed_scan_still_works(api, session):
    sc = mk_scan(session, mk_project(session), status="failed")
    assert api.get(f"/scans/{sc.id}/export.md").status_code == 200


def test_export_hostile_values_stay_fenced(api, session):
    sc = mk_scan(session, mk_project(session, name="p`` ` | name"))
    nasty = "src/`a`|``b```|é日本.py"
    mk_f(
        session, sc, path=nasty, title="# injected\n| x | y |\n```` close",
        snippet="line\n````\n# not a heading\n" + SECRET_LINE_MARKER + "\n`````````",
    )
    md = api.get(f"/scans/{sc.id}/export.md").text
    assert nasty in md
    # every fence opens and closes properly, and no content run of backticks is >= its fence
    import re
    lines = md.split("\n")
    i = 0
    fences = 0
    while i < len(lines):
        m = re.fullmatch(r"(`{3,})", lines[i])
        if m:
            width = len(m.group(1))
            j = i + 1
            while j < len(lines) and lines[j] != "`" * width:
                assert not re.match(r"`{%d,}" % width, lines[j]), lines[j]
                j += 1
            assert j < len(lines), "unterminated fence"
            fences += 1
            i = j
        else:
            assert "|" not in lines[i], lines[i]  # no table syntax outside fences
            assert "injected" not in lines[i]
        i += 1
    assert fences >= 2
    assert SECRET_LINE_MARKER in md


def test_export_caps_rendered_findings(api, session):
    sc = mk_scan(session, mk_project(session))
    for i in range(503):
        mk_f(session, sc, path=f"f{i:04}.py")
    md = api.get(f"/scans/{sc.id}/export.md").text
    assert "3 more not shown" in md
    assert md.count("f0499.py") >= 1 and "f0500.py" not in md


def test_export_snippet_capped(api, session):
    sc = mk_scan(session, mk_project(session))
    mk_f(session, sc, snippet="s" * 5000)
    md = api.get(f"/scans/{sc.id}/export.md").text
    assert "s" * 800 in md and "s" * 801 not in md
