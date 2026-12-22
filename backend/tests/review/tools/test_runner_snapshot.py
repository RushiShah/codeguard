"""run_tools_on_snapshot: tools run on a bare snapshot (no revision), validated findings."""
import pytest
import sqlalchemy as sa

from app.config import Settings
from app.models import Finding, ToolRun
from app.review.tools import runner as runner_mod
from app.review.tools.runner import SECRET_LINE_MARKER, run_tools_on_snapshot
from app.review.tools.types import ContainerResult

from .test_runner import (  # noqa: F401  (fixtures)
    APP,
    CREDS,
    FakeAdapter,
    FakeRun,
    ctx,
    f,
    make_rev,
    store,
)


def snap(session, store, ctx, files=None):
    rev = make_rev(session, store, ctx, files=files)
    return rev.snapshot_id, ctx[0]


def go(session, store, ctx, adapters, run=None, files=None, **kw):
    snapshot_id, project = snap(session, store, ctx, files)
    settings = Settings(**kw.pop("settings", {}))
    return run_tools_on_snapshot(
        session, store, snapshot_id, project, settings, adapters=adapters,
        run=run or FakeRun(), **kw,
    )


def test_findings_validated_and_lines_clamped(session, store, ctx):
    a = FakeAdapter(findings=[f("app.py", 8, 99, severity="high")])
    [res] = go(session, store, ctx, [a])
    assert res.status == "ok" and res.error is None and res.scan_gaps == 0
    [sf] = res.findings
    assert (sf.finding.start_line, sf.finding.end_line) == (8, 10)
    assert sf.finding.snippet == "line 8\nline 9\nline 10"
    assert len(sf.fingerprint) == 64


def test_missing_path_dropped(session, store, ctx):
    a = FakeAdapter(findings=[f("nope.py", 1), f("app.py", 1)])
    [res] = go(session, store, ctx, [a])
    assert [s.finding.path for s in res.findings] == ["app.py"]
    assert res.findings_total == 1


def test_secret_line_redacted_in_other_tools_snippet(session, store, ctx):
    leak = FakeAdapter(
        name="gitleaks", findings=[f("creds.py", 1, tool="gitleaks", snippet="REDACTED")]
    )
    other = FakeAdapter(name="other", findings=[f("creds.py", 1, 2, tool="other")])
    res = go(session, store, ctx, [leak, other], files={"creds.py": CREDS})
    snippet = res[1].findings[0].finding.snippet
    assert snippet.split("\n")[0] == SECRET_LINE_MARKER
    assert "AKIA" not in snippet
    assert res[0].findings[0].finding.snippet == "REDACTED"


def test_cap_and_total(session, store, ctx):
    a = FakeAdapter(findings=[f("app.py", i, rule=f"r{i}") for i in (1, 2, 3)])
    [res] = go(session, store, ctx, [a], max_findings_per_tool=2)
    assert len(res.findings) == 2 and res.findings_total == 3


def test_default_cap_from_settings(session, store, ctx):
    a = FakeAdapter(findings=[f("app.py", i, rule=f"r{i}") for i in (1, 2, 3)])
    [res] = go(session, store, ctx, [a], settings={"max_findings_per_tool": 1})
    assert len(res.findings) == 1 and res.findings_total == 3


def test_severity_then_path_order_without_ranges(session, store, ctx):
    a = FakeAdapter(findings=[
        f("app.py", 1, rule="lo", severity="low"), f("app.py", 2, rule="hi", severity="high"),
    ])
    [res] = go(session, store, ctx, [a], max_findings_per_tool=1)
    assert res.findings[0].finding.rule_id == "hi"


def test_timeout_fixed_error(session, store, ctx):
    run = FakeRun(default=ContainerResult("timeout", None, b"", 5))
    [res] = go(session, store, ctx, [FakeAdapter()], run=run)
    assert res.status == "timeout" and res.error == runner_mod.ERR_TIMEOUT
    assert res.findings == [] and res.scan_gaps is None


def test_standards_dir_removed_when_tool_raises(session, store, ctx, tmp_path, monkeypatch):
    made = tmp_path / "std"
    made.mkdir()
    (made / "r.yml").write_text("x")
    monkeypatch.setattr(runner_mod, "_write_standards", lambda *a, **k: made)
    monkeypatch.setattr(runner_mod, "_standards_args", lambda adapter: ("--config", "/standards"))
    run = FakeRun(results={"img/fake:1": ValueError("boom")})
    [res] = go(session, store, ctx, [FakeAdapter()], run=run)
    assert res.status == "failed" and res.error == runner_mod.ERR_FAILED
    assert not made.exists()
    assert run.specs[0].standards_dir == made


def test_standards_dir_removed_when_run_raises_other(session, store, ctx, tmp_path, monkeypatch):
    made = tmp_path / "std"
    made.mkdir()
    monkeypatch.setattr(runner_mod, "_write_standards", lambda *a, **k: made)
    monkeypatch.setattr(runner_mod, "_standards_args", lambda adapter: ("--config", "/standards"))
    run = FakeRun(results={"img/fake:1": RuntimeError("x")})
    with pytest.raises(RuntimeError):
        go(session, store, ctx, [FakeAdapter()], run=run)
    assert not made.exists()


def test_standards_value_error_runs_tool_with_note(session, store, ctx, monkeypatch):
    def boom(*a, **k):
        raise ValueError("overlap")

    monkeypatch.setattr(runner_mod, "_write_standards", boom)
    monkeypatch.setattr(runner_mod, "_standards_args", lambda adapter: ("--config", "/standards"))
    [res] = go(session, store, ctx, [FakeAdapter()])
    assert res.status == "ok" and "standards rules not applied" in res.error


def test_nothing_written_to_tables(session, store, ctx):
    a = FakeAdapter(findings=[f("app.py", 1)])
    go(session, store, ctx, [a])
    assert session.scalar(sa.select(sa.func.count()).select_from(Finding)) == 0
    assert session.scalar(sa.select(sa.func.count()).select_from(ToolRun)) == 0


def test_real_write_standards_path_through_snapshot_run(session, store, ctx, tmp_path):
    from tests.review.test_standards_pipeline import STD_ARGS, StdAdapter, mk_rule, settings

    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    seen = {}

    def on_call(spec):
        d = spec.standards_dir
        assert d is not None and d.is_dir()
        seen["dir"] = d
        seen["files"] = sorted(p.name for p in d.iterdir())

    run = FakeRun(on_call=on_call)
    snapshot_id, project = snap(session, store, ctx)
    run_tools_on_snapshot(
        session, store, snapshot_id, project, settings(tmp_path),
        adapters=[StdAdapter()], run=run,
    )
    assert seen["files"] == ["no-print.yml"]
    assert run.specs[0].args == ["scan", *STD_ARGS, "/src"]
    assert not seen["dir"].exists()  # removed after the run
