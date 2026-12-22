"""Plan 3B Task 5: owner executable standards run through the Semgrep sandbox.

Fake container ``run``, real DB rows, real temporary directories.
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa

from app.config import Settings
from app.models import Finding, StandardRule, ToolRun
from app.review.tools import runner as runner_mod
from app.review.tools import semgrep
from app.review.tools.runner import run_tools
from app.review.tools.sandbox import resolve_standards_tmp_dir, run_container
from app.review.tools.types import ContainerResult, ContainerSpec
from app.standards.rules import build_semgrep_yaml, validate_rendered, validate_rule_fields
from app.standards.service import write_standards_dir
from tests.review.tools.test_runner import (  # noqa: F401  (fixtures)
    BACKEND,
    FakeAdapter,
    FakeRun,
    ctx,
    make_rev,
    store,
)
from tests.review.tools.test_sandbox import FakePopen

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
PY_BODY = "languages: [python]\npattern: print(...)\n"
EVAL_BODY = "# owner comment\nlanguages: [python]\npattern: eval(...)\n"
STD_ARGS = ("--config", "/standards")


class StdAdapter(FakeAdapter):
    standards_args = STD_ARGS


def mk_rule(session, project, key, *, scope="org", **kw):
    f = dict(
        title="No print", kind="executable", ecosystem="python", severity="medium",
        origin="custom", guidance="Use logging.", semgrep_yaml=PY_BODY, status="active",
        enabled=True, updated_at=NOW,
    )
    f.update(kw)
    row = StandardRule(
        organization_id=project.organization_id,
        project_id=project.id if scope == "project" else None,
        key=key,
        **f,
    )
    session.add(row)
    session.flush()
    return row


def settings(tmp_path, **kw) -> Settings:
    kw.setdefault("standards_tmp_dir", str(tmp_path / "std-tmp"))
    return Settings(_env_file=None, **kw)


def run(session, store, rev, adapters, s, fake=None):
    fake = fake or FakeRun()
    run_tools(session, store, rev, s, adapters=adapters, run=fake)
    return fake


def canonical(key, title, severity, body, guidance="Use logging."):
    v = validate_rule_fields(
        key=key, title=title, kind="executable", ecosystem="python", severity=severity,
        guidance=guidance, semgrep_yaml=body,
    )
    return build_semgrep_yaml(v)


def tmp_children(tmp_path):
    root = tmp_path / "std-tmp"
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


# --- runner ---------------------------------------------------------------------------


def test_no_executable_rules_means_no_standards_dir(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "guide-only", kind="guidance", semgrep_yaml=None,
            guidance="Keep functions short.")
    rev = make_rev(session, store, ctx)
    fake = run(session, store, rev, [StdAdapter()], settings(tmp_path))
    spec = fake.specs[0]
    assert spec.standards_dir is None
    assert spec.args == ["scan", "/src"]
    assert tmp_children(tmp_path) == []


def test_two_rules_written_mounted_and_removed(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    mk_rule(session, proj, "no-eval", title="No eval", severity="low", semgrep_yaml=EVAL_BODY)
    mk_rule(session, proj, "no-eval", scope="project", title="No eval", severity="high",
            semgrep_yaml=EVAL_BODY)
    rev = make_rev(session, store, ctx)
    seen = {}

    def on_call(spec):
        d = spec.standards_dir
        assert d is not None and d.is_dir()
        seen["dir"] = d
        seen["files"] = {p.name: p.read_text(encoding="ascii") for p in d.iterdir()}

    fake = run(session, store, rev, [StdAdapter()], settings(tmp_path), FakeRun(on_call=on_call))
    spec = fake.specs[0]
    assert spec.args == ["scan", "--config", "/standards", "/src"]
    assert set(seen["files"]) == {"no-print.yml", "no-eval.yml"}
    for text in seen["files"].values():
        validate_rendered(text)
    assert seen["files"]["no-print.yml"] == canonical("no-print", "No print", "medium", PY_BODY)
    # The project override's severity wins; the owner's raw YAML (comment) is never written.
    assert seen["files"]["no-eval.yml"] == canonical("no-eval", "No eval", "high", EVAL_BODY)
    assert "owner comment" not in seen["files"]["no-eval.yml"]
    assert seen["dir"].parent == (tmp_path / "std-tmp").resolve()
    assert not seen["dir"].exists()
    assert tmp_children(tmp_path) == []


def test_rules_follow_the_revisions_own_snapshot_ecosystems(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")  # python
    mk_rule(session, proj, "php-rule", ecosystem="php",
            semgrep_yaml="languages: [php]\npattern: eval(...)\n")
    from app.models import PullRequest

    proj, pr = ctx
    pr_b = PullRequest(
        organization_id=proj.organization_id, project_id=proj.id, number=8, title="t",
        author="a", state="open", draft=False, base_ref="main", head_ref="g",
        head_repo="fork/repo", html_url="https://github.com/base/repo/pull/8",
        latest_head_sha=pr.latest_head_sha,
    )
    session.add(pr_b)
    session.flush()
    rev_a = make_rev(session, store, ctx)  # PR A, app.py: python
    # PR B, newer, php only
    make_rev(session, store, (proj, pr_b), files={"index.php": b"<?php echo 1;\n"})
    seen = {}

    def on_call(spec):
        seen["files"] = sorted(p.name for p in spec.standards_dir.iterdir())

    run(session, store, rev_a, [StdAdapter()], settings(tmp_path), FakeRun(on_call=on_call))
    assert seen["files"] == ["no-print.yml"]


def test_dir_removed_when_run_raises(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)
    dirs = []
    fake = FakeRun(on_call=lambda spec: dirs.append(spec.standards_dir))
    fake.default = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        run(session, store, rev, [StdAdapter()], settings(tmp_path), fake)
    assert dirs and dirs[0] is not None and not dirs[0].exists()
    assert tmp_children(tmp_path) == []


def test_only_adapters_declaring_standards_args_get_the_dir(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)
    plain = FakeAdapter(name="plain", image="img/plain:1")
    fake = run(session, store, rev, [plain, StdAdapter()], settings(tmp_path))
    assert fake.specs[0].standards_dir is None and fake.specs[0].args == ["scan", "/src"]
    assert fake.specs[1].standards_dir is not None
    assert fake.specs[1].args == ["scan", "--config", "/standards", "/src"]


def test_no_standards_adapter_writes_nothing(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)
    fake = run(session, store, rev, [FakeAdapter()], settings(tmp_path))
    assert fake.specs[0].standards_dir is None
    assert not (tmp_path / "std-tmp").exists()


def test_inactive_rules_are_not_written(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "off-rule", enabled=False)
    mk_rule(session, proj, "sugg-rule", scope="project", status="suggested", origin="suggested")
    mk_rule(session, proj, "rej-rule", scope="project", status="rejected", origin="suggested",
            enabled=False)
    # A disabled project override hides an enabled organisation rule.
    mk_rule(session, proj, "hidden")
    mk_rule(session, proj, "hidden", scope="project", enabled=False)
    rev = make_rev(session, store, ctx)
    fake = run(session, store, rev, [StdAdapter()], settings(tmp_path))
    assert fake.specs[0].standards_dir is None
    assert fake.specs[0].args == ["scan", "/src"]
    assert tmp_children(tmp_path) == []


def test_standards_disabled_writes_nothing(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)
    fake = run(session, store, rev, [StdAdapter()], settings(tmp_path, standards_enabled=False))
    assert fake.specs[0].standards_dir is None
    assert fake.specs[0].args == ["scan", "/src"]
    assert not (tmp_path / "std-tmp").exists()


def test_corrupted_stored_rule_is_skipped(session, store, ctx, tmp_path, caplog):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    mk_rule(session, proj, "broken-yaml", semgrep_yaml="languages: [python\npattern: [")
    mk_rule(session, proj, "bad-key-op", semgrep_yaml="languages: [python]\nfix: x\npattern: a\n")
    mk_rule(session, proj, "placeholder", title="Avoid $X")
    rev = make_rev(session, store, ctx)
    seen = {}
    fake = FakeRun(on_call=lambda spec: seen.update(files=sorted(
        p.name for p in spec.standards_dir.iterdir())))
    with caplog.at_level(logging.INFO):
        run(session, store, rev, [StdAdapter()], settings(tmp_path), fake)
    assert seen["files"] == ["no-print.yml"]
    tr = session.scalars(sa.select(ToolRun).where(ToolRun.revision_id == rev.id)).one()
    assert tr.status == "ok" and tr.error is None
    msgs = [r.getMessage() for r in caplog.records if "standards" in r.getMessage()]
    assert any("written=1" in m and "skipped=3" in m for m in msgs), msgs
    assert not any("$X" in r.getMessage() or "[python" in r.getMessage() for r in caplog.records)


def test_only_corrupted_rules_gives_no_dir(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "broken-yaml", semgrep_yaml="languages: [python\npattern: [")
    rev = make_rev(session, store, ctx)
    fake = run(session, store, rev, [StdAdapter()], settings(tmp_path))
    assert fake.specs[0].standards_dir is None
    assert tmp_children(tmp_path) == []


def test_cleanup_failure_does_not_raise(session, store, ctx, tmp_path, monkeypatch, caplog):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)

    def broken(path, *a, **kw):
        raise OSError("locked")

    monkeypatch.setattr(runner_mod.shutil, "rmtree", broken)
    with caplog.at_level(logging.WARNING):
        fake = run(session, store, rev, [StdAdapter()], settings(tmp_path))
    monkeypatch.undo()
    assert any("standards" in r.getMessage() and "cleanup" in r.getMessage()
               for r in caplog.records)
    assert "locked" not in caplog.text
    d = fake.specs[0].standards_dir
    assert d.exists()  # left behind, not raised


@pytest.mark.parametrize("bad", ["std,tmp", 'std"tmp'])
def test_odd_standards_tmp_dir_skips_standards_with_note(session, store, ctx, tmp_path, bad,
                                                         caplog):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)
    s = settings(tmp_path, standards_tmp_dir=str(tmp_path / bad))
    with caplog.at_level(logging.WARNING):
        fake = run(session, store, rev, [StdAdapter()], s)
    assert fake.specs[0].standards_dir is None
    assert fake.specs[0].args == ["scan", "/src"]
    assert not (tmp_path / bad).exists()
    tr = session.scalars(sa.select(ToolRun).where(ToolRun.revision_id == rev.id)).one()
    assert tr.status == "ok" and tr.error == runner_mod.ERR_STANDARDS_NOT_APPLIED
    assert bad not in caplog.text


def test_standards_tmp_dir_inside_snapshot_store_is_refused(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)
    s = settings(tmp_path, standards_tmp_dir=str(store.root / "std"))
    fake = run(session, store, rev, [StdAdapter()], s)
    assert fake.specs[0].standards_dir is None
    assert not (store.root / "std").exists()
    tr = session.scalars(sa.select(ToolRun).where(ToolRun.revision_id == rev.id)).one()
    assert tr.error == runner_mod.ERR_STANDARDS_NOT_APPLIED


@pytest.mark.parametrize("where", ["same", "inside", "parent"])
def test_standards_tmp_dir_overlapping_rules_dir_is_refused(session, store, ctx, tmp_path,
                                                            where):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)
    rules = tmp_path / "rules" / "bundled"
    rules.mkdir(parents=True)
    tmp = {"same": rules, "inside": rules / "std", "parent": rules.parent}[where]
    s = settings(tmp_path, standards_tmp_dir=str(tmp), rules_dir=str(rules))
    fake = run(session, store, rev, [StdAdapter()], s)
    assert fake.specs[0].standards_dir is None
    assert fake.specs[0].args == ["scan", "/src"]
    assert sorted(p.name for p in rules.iterdir()) == []
    assert sorted(p.name for p in rules.parent.iterdir()) == ["bundled"]
    tr = session.scalars(sa.select(ToolRun).where(ToolRun.revision_id == rev.id)).one()
    assert tr.error == runner_mod.ERR_STANDARDS_NOT_APPLIED


def test_resolve_standards_tmp_dir(tmp_path):
    s = Settings(_env_file=None)
    assert s.standards_enabled is True and s.standards_tmp_dir == "standards-tmp"
    assert resolve_standards_tmp_dir(s) == BACKEND / "standards-tmp"
    assert resolve_standards_tmp_dir(Settings(_env_file=None, standards_tmp_dir=str(tmp_path))) \
        == tmp_path
    for bad in ("a,b", 'a"b', "a\nb", "a\rb", "a\x00b"):
        with pytest.raises(ValueError):
            resolve_standards_tmp_dir(Settings(_env_file=None, standards_tmp_dir=bad))


def test_zero_standards_semgrep_spec_unchanged(session, store, ctx, tmp_path):
    rev = make_rev(session, store, ctx)
    fake = FakeRun(default=ContainerResult("ok", 0, b'{"results": [], "errors": []}', 5))
    run(session, store, rev, [semgrep.ADAPTER], settings(tmp_path), fake)
    spec = fake.specs[0]
    assert spec.args == list(semgrep._ARGS) and spec.standards_dir is None
    assert semgrep.ADAPTER.standards_args == ("--config", "/standards")


# --- semgrep findings through the runner ----------------------------------------------


def sg_result(check_id, line, *, severity="high", message="No print"):
    return {
        "check_id": check_id,
        "path": "/src/app.py",
        "start": {"line": line, "col": 1, "offset": 0},
        "end": {"line": line, "col": 5, "offset": 4},
        "extra": {
            "message": message,
            "metadata": {
                "severity": severity, "confidence": "medium", "why": "Use logging.",
                "category": "standard", "fix": "",
            },
            "severity": "ERROR",
            "lines": "requires login",
        },
    }


def report(results, errors=()):
    return json.dumps({"results": results, "errors": list(errors), "paths": {}}).encode()


def test_standards_findings_stored_tool_confirmed_with_in_diff(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print", severity="high")
    rev = make_rev(session, store, ctx, ranges={"app.py": [[2, 2]]})
    out = report([
        sg_result("standards.standards.no-print", 2),
        sg_result("standards.standards.no-print", 5),
    ])
    fake = FakeRun(default=ContainerResult("ok", 0, out, 5))
    run(session, store, rev, [semgrep.ADAPTER], settings(tmp_path), fake)
    assert fake.specs[0].args[-3:] == ["--config", "/standards", "/src"]
    assert fake.specs[0].args[:-3] == list(semgrep._ARGS[:-1])
    rows = session.scalars(sa.select(Finding).where(Finding.revision_id == rev.id)
                           .order_by(Finding.start_line)).all()
    assert [(r.rule_id, r.start_line, r.in_diff) for r in rows] == [
        ("standards.no-print", 2, True), ("standards.no-print", 5, False)]
    assert all(r.source == "tool_confirmed" and r.tool == "semgrep" for r in rows)
    assert all(r.severity == "high" and r.title == "No print" for r in rows)
    assert rows[0].snippet == "line 2"


def test_rule_parse_error_in_standards_keeps_run_ok_with_note(session, store, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    rev = make_rev(session, store, ctx)
    err = {"code": 2, "level": "error", "type": "Rule parse error",
           "rule_id": "standards.standards.broken", "message": "def ((( secret code"}
    out = report([sg_result("rules.semgrep.codeguard.python.eval-exec", 1)], [err])
    fake = FakeRun(default=ContainerResult("ok", 2, out, 5))
    run(session, store, rev, [semgrep.ADAPTER], settings(tmp_path), fake)
    tr = session.scalars(sa.select(ToolRun).where(ToolRun.revision_id == rev.id)).one()
    assert tr.status == "ok"
    assert tr.error == "1 standards rule(s) failed to load"
    [row] = session.scalars(sa.select(Finding).where(Finding.revision_id == rev.id)).all()
    assert row.rule_id == "codeguard.python.eval-exec"


@pytest.mark.parametrize(
    "errors",
    [
        [],
        [{"level": "error", "type": "Rule parse error",
          "rule_id": "rules.semgrep.codeguard.python.eval-exec"}],
        [{"level": "error", "type": "Rule parse error", "rule_id": "standards.standards.a"},
         {"level": "error", "type": "Fatal error"}],
    ],
)
def test_exit_2_without_only_standards_rule_errors_fails(session, store, ctx, tmp_path, errors):
    rev = make_rev(session, store, ctx)
    fake = FakeRun(default=ContainerResult("ok", 2, report([], errors), 5))
    run(session, store, rev, [semgrep.ADAPTER], settings(tmp_path), fake)
    tr = session.scalars(sa.select(ToolRun).where(ToolRun.revision_id == rev.id)).one()
    assert tr.status == "failed" and tr.error == "tool exited with code 2"


# --- semgrep adapter ------------------------------------------------------------------


@pytest.mark.parametrize(
    "check_id, expected",
    [
        ("standards.standards.no-bare-except", "standards.no-bare-except"),
        ("rules.semgrep.standards.no-bare-except", "standards.no-bare-except"),
        ("tmp.standards.x", "standards.x"),
        ("standards.x", "standards.x"),
        ("standards.standards.py.no-print", "standards.py.no-print"),
        # A key that itself starts with "standards." or "codeguard." keeps its own segments.
        ("standards.standards.standards.k", "standards.standards.k"),
        ("standards.standards.codeguard.k", "standards.codeguard.k"),
        ("rules.semgrep.codeguard.python.eval-exec", "codeguard.python.eval-exec"),
    ],
)
def test_semgrep_standards_rule_ids(check_id, expected):
    [f] = semgrep.ADAPTER.parse(report([sg_result(check_id, 1, severity="low")]))
    assert f.rule_id == expected
    if expected.startswith("standards."):
        assert f.title == "No print" and f.severity == "low"


def test_semgrep_standards_title_falls_back_to_key():
    [f] = semgrep.ADAPTER.parse(report([sg_result("standards.standards.no-x", 1, message="")]))
    assert f.title == "no-x"


def test_scan_gaps_ignore_standards_rule_errors():
    errs = [
        {"level": "error", "type": "Rule parse error", "rule_id": "standards.standards.a"},
        {"level": "warn", "type": "Syntax error", "path": "/src/x.py"},
    ]
    out = report([], errs)
    assert semgrep.ADAPTER.scan_gaps(out) == 1
    assert semgrep.ADAPTER.standards_rule_errors(out) == 1


# --- sandbox --------------------------------------------------------------------------


def test_sandbox_mounts_standards_read_only(tmp_path):
    src = tmp_path / "snap"
    src.mkdir()
    std = tmp_path / "std"
    std.mkdir()
    fake = FakePopen(code=0)
    sp = ContainerSpec(image="i:1", args=["--json", "/src"], src_dir=src, rules_dir=None,
                       standards_dir=std)
    run_container(sp, Settings(_env_file=None), popen=fake)
    argv = fake.run_argv
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "--mount"]
    assert mounts == [
        f"type=bind,source={src.resolve()},target=/src,readonly",
        f"type=bind,source={std.resolve()},target=/standards,readonly",
    ]


@pytest.mark.parametrize("bad", ["a,b", 'a"b'])
def test_sandbox_rejects_odd_standards_path(tmp_path, bad):
    std = tmp_path / bad
    sp = ContainerSpec(image="i", args=[], src_dir=tmp_path, rules_dir=None, standards_dir=std)
    fake = FakePopen(code=0)
    with pytest.raises(ValueError):
        run_container(sp, Settings(_env_file=None), popen=fake)
    assert fake.calls == []


# --- writer ---------------------------------------------------------------------------


def test_writer_returns_none_without_rules(session, ctx, tmp_path):
    proj, _ = ctx
    assert write_standards_dir(session, proj, tmp_path / "p") is None
    assert not (tmp_path / "p").exists()


def test_writer_respects_settings_flag(session, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    off = Settings(_env_file=None, standards_enabled=False)
    assert write_standards_dir(session, proj, tmp_path / "p", settings=off) is None
    d = write_standards_dir(session, proj, tmp_path / "p")
    assert d is not None and [p.name for p in d.iterdir()] == ["no-print.yml"]


def test_writer_avoids_windows_device_names(session, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "nul")
    mk_rule(session, proj, "con.x")
    d = write_standards_dir(session, proj, tmp_path / "p")
    names = sorted(p.name for p in d.iterdir())
    assert names == ["_con.x.yml", "_nul.yml"]
    for p in d.iterdir():
        validate_rendered(p.read_text(encoding="ascii"))


def test_writer_device_name_escape_cannot_collide_with_another_key(session, ctx, tmp_path):
    proj, _ = ctx
    mk_rule(session, proj, "nul")
    mk_rule(session, proj, "rule-nul")  # the old escape's output, now a key of its own
    d = write_standards_dir(session, proj, tmp_path / "p")
    assert sorted(p.name for p in d.iterdir()) == ["_nul.yml", "rule-nul.yml"]


def test_writer_ignores_other_org_and_project_rules(session, ctx, tmp_path):
    from app.models import Organization, Project

    proj, _ = ctx
    other_org = Organization(name="other")
    session.add(other_org)
    session.flush()
    other = Project(organization_id=other_org.id, name="x", source_type="github",
                    github_repo="x/y")
    session.add(other)
    session.flush()
    mk_rule(session, other, "theirs")
    sibling = Project(organization_id=proj.organization_id, name="sib", source_type="github",
                      github_repo="s/t")
    session.add(sibling)
    session.flush()
    mk_rule(session, sibling, "sibling-only", scope="project")
    assert write_standards_dir(session, proj, tmp_path / "p") is None


def test_writer_files_world_readable(session, ctx, tmp_path):
    import os
    import stat

    proj, _ = ctx
    mk_rule(session, proj, "no-print")
    d = write_standards_dir(session, proj, tmp_path / "p")
    if os.name != "nt":
        assert stat.S_IMODE(d.stat().st_mode) == 0o755
        assert stat.S_IMODE((d / "no-print.yml").stat().st_mode) == 0o644
    assert Path(d / "no-print.yml").read_bytes().isascii()
