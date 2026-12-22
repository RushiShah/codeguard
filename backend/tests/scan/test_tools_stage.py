import sqlalchemy as sa

from app.config import Settings
from app.ingestion.builder import build_snapshot
from app.ingestion.types import RawFile
from app.models import Organization, Project, Scan, ScanFinding, ScanToolRun
from app.review.tools import runner as runner_mod
from app.scan.tools_stage import enqueue_scan, run_scan_tools

from ..review.tools.test_runner import (  # noqa: F401  (fixtures)
    APP,
    FakeAdapter,
    FakeRun,
    ctx,
    f,
    store,
)

SETTINGS = Settings(tools_enabled=["fake"])


def make_scan(session, store, ctx, files=None, project=None):
    proj = project or ctx[0]
    files = {"app.py": APP} if files is None else files
    snap = build_snapshot(
        session, store, proj, "main", [RawFile(p, d) for p, d in files.items()]
    )
    scan = Scan(organization_id=proj.organization_id, project_id=proj.id, snapshot_id=snap.id)
    session.add(scan)
    session.flush()
    return scan


def use(monkeypatch, *findings):
    monkeypatch.setitem(runner_mod.BUILTIN_ADAPTERS, "fake", FakeAdapter(findings=findings))


def rows(session, scan, model):
    return session.scalars(sa.select(model).where(model.scan_id == scan.id)).all()


def test_rows_written_and_scan_running(session, store, ctx, monkeypatch):
    use(monkeypatch, f("app.py", 2), f("app.py", 3, rule="r2", severity="high"))
    scan = make_scan(session, store, ctx)
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    assert scan.status == "running" and scan.started_at is not None
    [tr] = rows(session, scan, ScanToolRun)
    assert (tr.tool, tr.status, tr.findings_total, tr.findings_stored) == ("fake", "ok", 2, 2)
    assert tr.organization_id == scan.organization_id
    fs = rows(session, scan, ScanFinding)
    assert len(fs) == 2
    assert {x.source for x in fs} == {"tool_confirmed"}
    assert all(x.triage is None and x.hotspot_rank is None for x in fs)
    assert scan.gaps == []


def test_second_run_leaves_one_set(session, store, ctx, monkeypatch):
    use(monkeypatch, f("app.py", 2))
    scan = make_scan(session, store, ctx)
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    assert len(rows(session, scan, ScanFinding)) == 1
    assert len(rows(session, scan, ScanToolRun)) == 1


def test_cap_from_settings_and_gap(session, store, ctx, monkeypatch):
    use(monkeypatch, *[f("app.py", i, rule=f"r{i}") for i in (1, 2, 3)])
    scan = make_scan(session, store, ctx)
    run_scan_tools(
        session, store, scan, Settings(tools_enabled=["fake"], scan_max_findings_per_tool=2),
        run=FakeRun(),
    )
    assert len(rows(session, scan, ScanFinding)) == 2
    assert [g["kind"] for g in scan.gaps] == ["findings_capped"]


def test_empty_snapshot(session, store, ctx, monkeypatch):
    use(monkeypatch)
    scan = make_scan(session, store, ctx, files={})
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    assert rows(session, scan, ScanFinding) == []
    assert "nothing_scannable" in [g["kind"] for g in scan.gaps]


def test_zip_project(session, store, ctx, monkeypatch):
    use(monkeypatch, f("app.py", 1))
    org = ctx[0].organization_id
    zp = Project(organization_id=org, name="z", source_type="zip", github_repo=None)
    session.add(zp)
    session.flush()
    scan = make_scan(session, store, ctx, project=zp)
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    assert scan.status == "running" and len(rows(session, scan, ScanFinding)) == 1


def test_odd_path_round_trips(session, store, ctx, monkeypatch):
    # The snapshot builder drops "|" in file names (unportable), so "|" is exercised in
    # the rule id and snippet, which the fingerprint joins with "|".
    name = "src/a`b\u00e9\u4e2d.py"
    use(monkeypatch, f(name, 1, rule="r|1", snippet="a|b`c"))
    scan = make_scan(session, store, ctx, files={name: APP})
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    [fd] = rows(session, scan, ScanFinding)
    assert fd.path == name and fd.rule_id == "r|1" and fd.snippet == "a|b`c"


def test_foreign_snapshot_project_does_nothing(session, store, ctx, monkeypatch):
    use(monkeypatch, f("app.py", 1))
    org2 = Organization(name="other")
    session.add(org2)
    session.flush()
    other = Project(organization_id=org2.id, name="o", source_type="zip")
    session.add(other)
    session.flush()
    scan = make_scan(session, store, ctx)
    scan.project_id = other.id  # the snapshot belongs to ctx's project
    session.flush()
    calls = FakeRun()
    run_scan_tools(session, store, scan, SETTINGS, run=calls)
    assert scan.status == "queued" and calls.specs == []
    assert rows(session, scan, ScanToolRun) == []


def test_foreign_org_does_nothing(session, store, ctx, monkeypatch):
    use(monkeypatch, f("app.py", 1))
    scan = make_scan(session, store, ctx)
    org2 = Organization(name="other")
    session.add(org2)
    session.flush()
    scan.organization_id = org2.id
    session.flush()
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    assert scan.status == "queued"


def test_finished_scan_not_rerun(session, store, ctx, monkeypatch):
    use(monkeypatch, f("app.py", 1))
    scan = make_scan(session, store, ctx)
    scan.status = "ready"
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    assert scan.status == "ready" and rows(session, scan, ScanFinding) == []


def test_enqueue_scan_dedupes(session, store, ctx):
    scan = make_scan(session, store, ctx)
    job = enqueue_scan(session, scan)
    assert job.kind == "scan_tools" and job.dedupe_key == str(scan.id)
    assert job.payload == {"scan_id": str(scan.id)}
    assert enqueue_scan(session, scan) is None


def test_snippets_are_redacted_when_gitleaks_did_not_cover_them(
    session, store, ctx, monkeypatch
):
    from app.review.tools.types import ContainerResult
    from app.scan import export, report

    secret = "Zq9" * 4
    line = f'password = "{secret}"'
    text = f"def f():\n    {line}\n    return 1\n"
    finding = f("app.py", 2, snippet=f"def f():\n    {line}\n    return 1", title=line,
                why=line, fix=line)
    monkeypatch.setitem(runner_mod.BUILTIN_ADAPTERS, "fake", FakeAdapter(findings=[finding]))
    monkeypatch.setitem(
        runner_mod.BUILTIN_ADAPTERS, "gitleaks",
        FakeAdapter(name="gitleaks", image="img/gitleaks:1"),
    )
    scan = make_scan(session, store, ctx, files={"app.py": text.encode()})
    run = FakeRun(results={"img/gitleaks:1": ContainerResult("timeout", None, b"", 5)})
    run_scan_tools(session, store, scan, Settings(tools_enabled=["gitleaks", "fake"]), run=run)
    runs = {r.tool: r.status for r in rows(session, scan, ScanToolRun)}
    assert runs["gitleaks"] == "timeout" and runs["fake"] == "ok"
    [fd] = rows(session, scan, ScanFinding)
    stored = " ".join(filter(None, [fd.snippet, fd.title, fd.description, fd.why,
                                    fd.suggested_fix]))
    assert secret not in stored
    assert fd.snippet.count("\n") == 2  # line count kept
    detail = report.scan_detail(session, scan.organization_id, scan.id)
    top = report.top_findings(session, scan.id, 10)
    page = report.findings_page(session, scan.id, limit=export.MAX_RENDERED, offset=0)
    md = export.render_markdown(
        detail, [report.ScanFindingOut.model_validate(r) for r in top], page.items)
    assert secret not in md


def test_redaction_growth_is_rebounded(session, store, ctx, monkeypatch):
    tok = "AKIA" + "ABCDEFGHIJKLMNOP"  # assembled shape of an AWS key id (20 chars)
    title = (tok + " ") * 24  # 504 chars
    lines = [f"x = '{tok}'" for _ in range(190)]  # ~ 1900 chars before redaction
    snippet = "\n".join(lines)
    use(monkeypatch, f("app.py", 1, title=title, snippet=snippet, why=title * 8))
    scan = make_scan(session, store, ctx)
    run_scan_tools(session, store, scan, SETTINGS, run=FakeRun())
    assert scan.status == "running"
    [fd] = rows(session, scan, ScanFinding)
    assert len(fd.title) <= 512 and tok not in fd.title
    assert len(fd.snippet) <= 2000 and tok not in fd.snippet
    assert not fd.snippet.endswith("\n") and len(fd.why) <= 4000 and tok not in fd.why
