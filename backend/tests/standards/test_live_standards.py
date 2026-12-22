"""Opt-in live verification of owner standards in the real Semgrep sandbox (Plan 3B Task 5).

Every executable starter-pack rule is adopted through the real service, written by the
real ``write_standards_dir``, mounted at ``/standards`` by the real ``run_container`` and
run by the pinned Semgrep image over a snapshot holding each rule's ``sample_bad`` and
``sample_good`` (JavaScript/TypeScript rules over both a ``.js`` and a ``.ts`` copy).
Each ``sample_bad`` must give a ``standards.<key>`` finding and each ``sample_good``
none. A project override changes one rule's severity. A second scenario adds an owner rule
whose pattern semgrep cannot parse: the run stays ok, the built-in rules still report.

Skipped unless ``CG_LIVE_TOOLS=1``. Needs Docker running and semgrep/semgrep:1.99.0
pulled; nothing is ever pulled here.

Run: CG_LIVE_TOOLS=1 .venv/Scripts/python -W error -m pytest -q tests/standards/test_live_standards.py
"""

import os
import subprocess
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingestion.builder import build_snapshot
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.models import (
    Finding,
    Organization,
    Project,
    PullRequest,
    PullRequestRevision,
    StandardRule,
    ToolRun,
)
from app.review.tools import semgrep
from app.review.tools.runner import run_tools
from app.standards import service
from app.standards.packs import PACKS

pytestmark = pytest.mark.skipif(
    os.environ.get("CG_LIVE_TOOLS") != "1",
    reason="live Docker tool tests: set CG_LIVE_TOOLS=1 (Docker running, images pulled)",
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
EXTS = {"python": (".py",), "js_ts": (".js", ".ts"), "php": (".php",), "dart": (".dart",)}
OVERRIDE_KEY = "no-print-statements"  # starter severity low; the project override: high

EXECUTABLE = [
    (pack.ecosystem, rule) for pack in PACKS.values() for rule in pack.rules
    if rule.kind == "executable"
]
CASES = [(rule.key, ext) for eco, rule in EXECUTABLE for ext in EXTS[eco]]


def cg_containers() -> str:
    out = subprocess.run(
        ["docker", "ps", "-a", "--filter", "name=cg-", "-q"],
        capture_output=True, text=True, timeout=60, check=True,
    )
    return out.stdout.strip()


def as_dict(row) -> dict:
    return {c.key: getattr(row, c.key) for c in row.__table__.columns}


@pytest.fixture(scope="module")
def db(engine):
    conn = engine.connect()
    trans = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    yield s
    s.close()
    trans.rollback()
    conn.close()


def scenario(db, store, name, files):
    org = Organization(name=name)
    db.add(org)
    db.flush()
    proj = Project(organization_id=org.id, name=name, source_type="github",
                   github_repo="base/repo")
    db.add(proj)
    db.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=proj.id, number=3, title="t", author="a",
        state="open", draft=False, base_ref="main", head_ref="f", head_repo="fork/repo",
        html_url="https://github.com/base/repo/pull/3", latest_head_sha="3" * 40,
    )
    db.add(pr)
    db.flush()
    snap = build_snapshot(db, store, proj, "pr:3", [RawFile(p, d) for p, d in files.items()])
    rev = PullRequestRevision(
        organization_id=org.id, pull_request_id=pr.id, head_sha="3" * 40, base_sha="b" * 40,
        status="ready", snapshot_id=snap.id,
    )
    db.add(rev)
    db.flush()
    return org, proj, rev


def run(db, store, rev, tmp):
    s = Settings(_env_file=None, standards_tmp_dir=str(tmp))
    run_tools(db, store, rev, s, adapters=[semgrep.ADAPTER])
    runs = {r.tool: as_dict(r) for r in db.scalars(
        sa.select(ToolRun).where(ToolRun.revision_id == rev.id))}
    finds = [as_dict(f) for f in db.scalars(
        sa.select(Finding).where(Finding.revision_id == rev.id))]
    return runs, finds


@pytest.fixture(scope="module")
def live(db, tmp_path_factory):
    assert cg_containers() == "", "leftover cg- containers before the live run"
    base = tmp_path_factory.mktemp("live-std")
    store = LocalSnapshotStore(base / "snaps")
    tmp = base / "std-tmp"

    files = {}
    for eco, rule in EXECUTABLE:
        for ext in EXTS[eco]:
            files[f"bad/{rule.key}{ext}"] = rule.sample_bad.encode()
            files[f"good/{rule.key}{ext}"] = rule.sample_good.encode()
    org, proj, rev = scenario(db, store, "live-standards", files)
    for pack in PACKS.values():
        service.adopt_pack(db, org.id, pack.id, now=NOW)
    service.override_rule(db, proj, key=OVERRIDE_KEY, enabled=None, severity="high", now=NOW)
    main = run(db, store, rev, tmp)

    # Scenario 2: an owner rule semgrep cannot parse next to a valid one.
    bad_files = {"app/flawed.py": b"x = eval(input())\nprint(x)\n"}
    org2, proj2, rev2 = scenario(db, store, "live-broken", bad_files)
    for key, body, title in (
        ("broken-pattern", "languages: [python]\npattern: 'def ((('\n", "Broken"),
        ("no-print-here", "languages: [python]\npattern: print(...)\n", "No print here"),
    ):
        db.add(StandardRule(
            organization_id=org2.id, project_id=None, key=key, title=title,
            kind="executable", ecosystem="python", severity="medium", guidance=None,
            semgrep_yaml=body, status="active", enabled=True, origin="custom", updated_at=NOW,
        ))
    db.flush()
    broken = run(db, store, rev2, tmp)
    left = sorted(p.name for p in tmp.iterdir()) if tmp.exists() else []
    return {"main": main, "broken": broken, "tmp_left": left, "containers": cg_containers()}


def test_main_run_is_ok(live):
    runs, _ = live["main"]
    assert (runs["semgrep"]["status"], runs["semgrep"]["error"]) == ("ok", None)


@pytest.mark.parametrize("key, ext", CASES)
def test_sample_bad_fires(live, key, ext):
    _, finds = live["main"]
    hits = [f for f in finds if f["path"] == f"bad/{key}{ext}"]
    assert hits, f"FAIL {key}{ext}: no finding on sample_bad"
    assert {f["rule_id"] for f in hits} == {f"standards.{key}"}
    for f in hits:
        assert f["tool"] == "semgrep" and f["source"] == "tool_confirmed"


@pytest.mark.parametrize("key, ext", CASES)
def test_sample_good_is_clean(live, key, ext):
    _, finds = live["main"]
    assert [f for f in finds if f["path"] == f"good/{key}{ext}"] == []


def test_titles_and_severities_come_from_the_rules(live):
    _, finds = live["main"]
    rules = {rule.key: rule for _, rule in EXECUTABLE}
    for f in finds:
        key = f["rule_id"][len("standards."):]
        expected = "high" if key == OVERRIDE_KEY else rules[key].severity
        assert f["severity"] == expected, key
        assert f["title"] == rules[key].title
        assert f["why"] == rules[key].guidance


def test_override_severity_applied(live):
    _, finds = live["main"]
    hits = [f for f in finds if f["rule_id"] == f"standards.{OVERRIDE_KEY}"]
    assert hits and {f["severity"] for f in hits} == {"high"}


def test_unparseable_owner_rule_keeps_builtin_and_other_findings(live):
    runs, finds = live["broken"]
    assert runs["semgrep"]["status"] == "ok"
    assert runs["semgrep"]["error"] == "1 standards rule(s) failed to load"
    ids = {(f["rule_id"], f["start_line"]) for f in finds}
    assert ("codeguard.python.eval-exec", 1) in ids
    assert ("standards.no-print-here", 2) in ids


def test_no_temp_dirs_or_containers_left(live):
    assert live["tmp_left"] == []
    assert live["containers"] == ""
