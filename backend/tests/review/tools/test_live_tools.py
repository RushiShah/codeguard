"""Opt-in live verification of the deterministic tools: the real pinned images, the real
``run_container`` sandbox and the real ``run_tools`` over a snapshot built by the real
``LocalSnapshotStore`` with real DB rows.

Skipped unless ``CG_LIVE_TOOLS=1``. Needs Docker running and the three pinned images
pulled (see README, "Deterministic tools (Plan 2C)"); nothing is ever pulled here.

Run: CG_LIVE_TOOLS=1 .venv/Scripts/python -W error -m pytest -q tests/review/tools/test_live_tools.py

Time: module-scoped fixtures run each container scenario once; the whole module takes
about a minute (semgrep start-up dominates). No pytest timeout plugin is used: every
container is bounded by ``tool_timeout_seconds`` in the sandbox itself.

The fake credentials are assembled at runtime so no key-shaped literal sits in the source.
"""

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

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
    PullRequestFile,
    PullRequestRevision,
    ToolRun,
)
from app.review.tools import gitleaks, semgrep
from app.review.tools.runner import ERR_TIMEOUT, SECRET_LINE_MARKER, run_tools
from app.review.tools.sandbox import resolve_rules_dir, run_container
from app.review.tools.types import ContainerSpec

pytestmark = pytest.mark.skipif(
    os.environ.get("CG_LIVE_TOOLS") != "1",
    reason="live Docker tool tests: set CG_LIVE_TOOLS=1 (Docker running, images pulled)",
)

BASE = "b" * 40
# Fake AWS-style credentials (not gitleaks' allowlisted AKIAIOSFODNN7EXAMPLE).
KEY_MAIN = "AKIA" + "Z7Q2X4R6T8V3W5Y9"
SECRET_MAIN = "q8Vb3Kz9Lm2Xp7Rt" + "4Nw6Yc1Hd5Fg0Js8Ua3Ie2Ok"
KEY_EVAL = "AKIA" + "M3N8B5V2C7X4Z9L6"
KEY_SUPPRESSED = "AKIA" + "Q4W7E2R9T5Y3U8I6"
KEY_CASE = "AKIA" + "P5O2I9U6Y3T8R1E4"
SECRETS = (KEY_MAIN, SECRET_MAIN, KEY_EVAL, KEY_SUPPRESSED, KEY_CASE)
GL_RULES = ("aws-access-token", "generic-api-key")


def lines(*items: str) -> bytes:
    return "".join(f"{item}\n" for item in items).encode()


FLAWED = lines(
    "import os",                                       # 1
    "result = eval(input())",                          # 2 semgrep eval-exec
    "print(undefined_name_here)",                      # 3 ruff F821
    f'AWS_ACCESS_KEY_ID = "{KEY_MAIN}"',               # 4 gitleaks
    f'aws_secret_access_key = "{SECRET_MAIN}"',        # 5 gitleaks
    f'token = eval("{KEY_EVAL}" + os.sep)',            # 6 gitleaks + semgrep eval-exec
)
SUPPRESSED = lines(
    "import os",
    "result = eval(input())  # nosemgrep  # noqa",
    "print(other_undefined_name)  # noqa: F821  # nosemgrep",
    f'KEY = "{KEY_SUPPRESSED}"  # gitleaks:allow',
)
CLEAN = lines("def add(a, b):", "    return a + b")
PHP = lines("<?php", "$obj = unserialize($_GET['x']);")
JS = lines("function render(element, userInput) {", "  element.innerHTML = userInput;", "}")


def ignore_lines(path: str, line_nos) -> bytes:
    return lines(*(f"/src/{path}:{rule}:{n}" for n in line_nos for rule in GL_RULES))


MAIN_FILES = {
    "app/flawed.py": FLAWED,
    "app/suppressed.py": SUPPRESSED,
    "app/clean.py": CLEAN,
    "web/unserialize.php": PHP,
    "web/render.js": JS,
    # Repository configuration that must not suppress anything.
    ".semgrepignore": lines("app/flawed.py", "app/suppressed.py", "*.py", "*.php", "*.js"),
    "ruff.toml": lines('exclude = ["*"]', "", "[lint]", 'ignore = ["ALL"]', "select = []"),
    ".gitleaks.toml": lines(
        'title = "allow everything"', "[allowlist]", "paths = ['''.*''']",
        "regexes = ['''.*''']",
    ),
    ".gitleaksignore": ignore_lines("app/flawed.py", (4, 5, 6))
    + ignore_lines("app/suppressed.py", (4,)),
    ".gitignore": lines("*.py", "*.php", "*.js"),
}
MAIN_RANGES = {"app/flawed.py": [[2, 2], [4, 4]], "web/unserialize.php": [[2, 2]]}
CASE_FILES = {
    "app/case.py": lines("import os", f'AWS_ACCESS_KEY_ID = "{KEY_CASE}"'),
    # Stored name differs in case from the adapter's declared ".gitleaksignore".
    ".GitLeaksIgnore": ignore_lines("app/case.py", (2,)),
}


def settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def cg_containers() -> str:
    out = subprocess.run(
        ["docker", "ps", "-a", "--filter", "name=cg-", "-q"],
        capture_output=True, text=True, timeout=60, check=True,
    )
    return out.stdout.strip()


def tree_digest(root: Path) -> dict[str, str]:
    """Every file and directory under ``root``: relative POSIX path -> sha256 (or 'dir')."""
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            out[(Path(dirpath) / d).relative_to(root).as_posix()] = "dir"
        for name in filenames:
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def as_dict(row) -> dict:
    return {c.key: getattr(row, c.key) for c in row.__table__.columns}


def stored(session: Session, rev) -> tuple[dict[str, dict], list[dict]]:
    runs = {
        r.tool: as_dict(r)
        for r in session.scalars(sa.select(ToolRun).where(ToolRun.revision_id == rev.id))
    }
    finds = [
        as_dict(f)
        for f in session.scalars(
            sa.select(Finding).where(Finding.revision_id == rev.id).order_by(
                Finding.tool, Finding.path, Finding.start_line, Finding.rule_id
            )
        )
    ]
    return runs, finds


# --- module fixtures: each container scenario runs once --------------------------------


@pytest.fixture(scope="module")
def db(engine):
    conn = engine.connect()
    trans = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    yield s
    s.close()
    trans.rollback()
    conn.close()


@pytest.fixture(scope="module")
def env(db, tmp_path_factory):
    assert cg_containers() == "", "leftover cg- containers before the live run"
    store = LocalSnapshotStore(tmp_path_factory.mktemp("live") / "snaps")
    org = Organization(name="live")
    db.add(org)
    db.flush()
    proj = Project(
        organization_id=org.id, name="p", source_type="github", github_repo="base/repo",
    )
    db.add(proj)
    db.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=proj.id, number=9, title="t", author="a",
        state="open", draft=False, base_ref="main", head_ref="f", head_repo="fork/repo",
        html_url="https://github.com/base/repo/pull/9", latest_head_sha="1" * 40,
    )
    db.add(pr)
    db.flush()
    main_snap = build_snapshot(
        db, store, proj, "pr:9", [RawFile(p, d) for p, d in MAIN_FILES.items()]
    )
    case_snap = build_snapshot(
        db, store, proj, "pr:9", [RawFile(p, d) for p, d in CASE_FILES.items()]
    )
    dirs = [store.path_for(main_snap.id), store.path_for(case_snap.id)]
    return {
        "store": store, "proj": proj, "pr": pr, "main": main_snap, "case": case_snap,
        "dirs": dirs, "before": [tree_digest(d) for d in dirs], "n": 0,
    }


def new_revision(db, env, snapshot, ranges=None):
    env["n"] += 1
    rev = PullRequestRevision(
        organization_id=env["proj"].organization_id, pull_request_id=env["pr"].id,
        head_sha=str(env["n"]) * 40, base_sha=BASE, status="ready", snapshot_id=snapshot.id,
    )
    db.add(rev)
    db.flush()
    for path, rs in (ranges or {}).items():
        db.add(
            PullRequestFile(
                organization_id=rev.organization_id, revision_id=rev.id, path=path,
                previous_path=None, status="modified", additions=1, deletions=1,
                patch=None, patch_available=True, changed_ranges=rs,
            )
        )
    db.flush()
    return rev


@pytest.fixture(scope="module")
def main_run(db, env):
    rev = new_revision(db, env, env["main"], MAIN_RANGES)
    run_tools(db, env["store"], rev, settings())
    return stored(db, rev)


@pytest.fixture(scope="module")
def case_run(db, env):
    rev = new_revision(db, env, env["case"])
    run_tools(db, env["store"], rev, settings(), adapters=[gitleaks.ADAPTER])
    return stored(db, rev)


@pytest.fixture(scope="module")
def missing_image_run(db, env):
    rev = new_revision(db, env, env["main"])
    started = time.monotonic()
    run_tools(db, env["store"], rev, settings(semgrep_image="semgrep/semgrep:does-not-exist"))
    elapsed = time.monotonic() - started
    return stored(db, rev), elapsed, cg_containers()


@pytest.fixture(scope="module")
def timeout_run(db, env):
    rev = new_revision(db, env, env["main"])
    started = time.monotonic()
    run_tools(db, env["store"], rev, settings(tool_timeout_seconds=1),
              adapters=[semgrep.ADAPTER])
    elapsed = time.monotonic() - started
    return stored(db, rev), elapsed, cg_containers()


def by(finds, tool=None, rule=None, path=None, line=None):
    return [
        f for f in finds
        if (tool is None or f["tool"] == tool)
        and (rule is None or f["rule_id"] == rule)
        and (path is None or f["path"] == path)
        and (line is None or f["start_line"] == line)
    ]


# --- end to end over the flawed tree ---------------------------------------------------


def test_every_tool_run_is_ok(main_run):
    runs, _ = main_run
    assert {t: (r["status"], r["error"]) for t, r in runs.items()} == {
        "semgrep": ("ok", None), "gitleaks": ("ok", None), "ruff": ("ok", None),
    }
    for r in runs.values():
        assert r["findings_stored"] == r["findings_total"] > 0


def test_semgrep_findings_despite_repo_config_and_nosemgrep(main_run):
    _, finds = main_run
    assert by(finds, "semgrep", "codeguard.python.eval-exec", "app/flawed.py", 2)
    assert by(finds, "semgrep", "codeguard.python.eval-exec", "app/flawed.py", 6)
    assert by(finds, "semgrep", "codeguard.python.eval-exec", "app/suppressed.py", 2)
    assert by(finds, "semgrep", "codeguard.php.unserialize-user-input",
              "web/unserialize.php", 2)
    assert by(finds, "semgrep", "codeguard.javascript.innerhtml-assignment",
              "web/render.js", 2)


def test_ruff_findings_despite_ruff_toml_noqa_and_gitignore(main_run):
    _, finds = main_run
    assert by(finds, "ruff", "ruff:F821", "app/flawed.py", 3)
    assert by(finds, "ruff", "ruff:F821", "app/suppressed.py", 3)


def test_gitleaks_findings_despite_config_ignore_file_and_inline_allow(main_run):
    _, finds = main_run
    leaks = by(finds, "gitleaks")
    assert by(leaks, rule="aws-access-token", path="app/flawed.py", line=4)
    assert by(leaks, rule="generic-api-key", path="app/flawed.py", line=5)
    assert by(leaks, rule="aws-access-token", path="app/flawed.py", line=6)
    assert by(leaks, rule="aws-access-token", path="app/suppressed.py", line=4)
    for f in leaks:
        assert f["severity"] == "high" and f["source"] == "tool_confirmed"
        assert f["snippet"] == "" or "REDACTED" in f["snippet"]


def test_no_stored_column_contains_a_raw_secret(main_run, case_run):
    for runs, finds in (main_run, case_run):
        for row in [*runs.values(), *finds]:
            for value in row.values():
                if isinstance(value, str):
                    assert not any(s in value for s in SECRETS), row["tool"]


def test_semgrep_finding_on_a_secret_line_is_redacted(main_run):
    _, finds = main_run
    (hit,) = by(finds, "semgrep", "codeguard.python.eval-exec", "app/flawed.py", 6)
    assert hit["snippet"] == SECRET_LINE_MARKER
    (plain,) = by(finds, "semgrep", "codeguard.python.eval-exec", "app/flawed.py", 2)
    assert plain["snippet"] == "result = eval(input())"


def test_clean_file_and_configs_have_no_findings(main_run):
    _, finds = main_run
    paths = {f["path"] for f in finds}
    assert paths <= {"app/flawed.py", "app/suppressed.py", "web/unserialize.php",
                     "web/render.js"}


def test_in_diff_follows_changed_ranges(main_run):
    _, finds = main_run
    flags = {(f["tool"], f["path"], f["start_line"]): f["in_diff"] for f in finds}
    assert flags[("semgrep", "app/flawed.py", 2)] is True
    assert flags[("ruff", "app/flawed.py", 3)] is False
    assert flags[("gitleaks", "app/flawed.py", 4)] is True
    assert flags[("gitleaks", "app/flawed.py", 5)] is False
    assert flags[("semgrep", "app/flawed.py", 6)] is False
    assert flags[("semgrep", "web/unserialize.php", 2)] is True
    assert flags[("semgrep", "web/render.js", 2)] is False
    assert flags[("ruff", "app/suppressed.py", 3)] is False


# --- case-variant ignore file -----------------------------------------------------------


def test_case_variant_ignore_file_does_not_suppress(case_run):
    runs, finds = case_run
    assert runs["gitleaks"]["status"] == "ok"
    assert by(finds, "gitleaks", "aws-access-token", "app/case.py", 2)


def test_case_variant_ignore_file_host_behaviour(env, case_run):
    """Records what the container sees for ``.GitLeaksIgnore`` (direct run_container)."""
    s = settings()
    src = env["dirs"][1]
    host_case_insensitive = (src / ".gitleaksignore").is_file()

    def leaks(masks):
        spec = ContainerSpec(s.gitleaks_image, gitleaks.ADAPTER.spec_args(s), src,
                             resolve_rules_dir(s), mask_files=masks)
        result = run_container(spec, s)
        assert result.status == "ok"
        return len(json.loads(result.stdout))

    if host_case_insensitive:
        # Docker Desktop: the container resolves /src/.gitleaksignore to .GitLeaksIgnore,
        # and a mask over the stored name alone does not hide it from that lookup.
        assert leaks([]) == 0
        assert leaks([".GitLeaksIgnore"]) == 0
        assert leaks([".GitLeaksIgnore", ".gitleaksignore"]) == 1
    else:
        assert leaks([]) == 1
        assert leaks([".GitLeaksIgnore"]) == 1


# --- failure modes and isolation --------------------------------------------------------


def test_missing_image_is_unavailable_quickly_and_others_run(missing_image_run):
    (runs, finds), elapsed, left = missing_image_run
    sg = runs["semgrep"]
    assert sg["status"] == "unavailable"
    assert "docker pull semgrep/semgrep:does-not-exist" in sg["error"]
    assert sg["duration_ms"] < 30_000
    assert elapsed < 120
    assert runs["gitleaks"]["status"] == "ok" and runs["ruff"]["status"] == "ok"
    assert by(finds, "gitleaks") and by(finds, "ruff") and not by(finds, "semgrep")
    assert left == ""


def test_tiny_timeout_ends_timeout_without_leftover(timeout_run):
    (runs, finds), elapsed, left = timeout_run
    assert runs["semgrep"]["status"] == "timeout"
    assert runs["semgrep"]["error"] == ERR_TIMEOUT
    assert finds == []
    assert elapsed < 60
    assert left == ""


def test_no_network_inside_the_sandbox(env):
    """The semgrep image ships python3; run a probe in the same hardened sandbox."""
    s = settings()
    code = "\n".join([
        "import os, socket",
        "print('ifaces', ','.join(sorted(os.listdir('/sys/class/net'))))",
        "for host in ('1.1.1.1', '8.8.8.8'):",
        "    try:",
        "        socket.create_connection((host, 53), timeout=3)",
        "        print('CONNECTED', host)",
        "    except OSError:",
        "        print('blocked', host)",
        "try:",
        "    socket.getaddrinfo('example.com', 443)",
        "    print('RESOLVED')",
        "except OSError:",
        "    print('dns blocked')",
    ])
    result = run_container(
        ContainerSpec(s.semgrep_image, ["python3", "-c", code], env["dirs"][0], None), s
    )
    assert (result.status, result.exit_code) == ("ok", 0)
    out = result.stdout.decode().splitlines()
    assert out == ["ifaces lo", "blocked 1.1.1.1", "blocked 8.8.8.8", "dns blocked"]


def test_snapshots_unchanged_and_no_containers_left(
    env, main_run, case_run, missing_image_run, timeout_run
):
    after = [tree_digest(d) for d in env["dirs"]]
    assert after == env["before"]
    assert set(env["before"][0]) >= set(MAIN_FILES)
    assert cg_containers() == ""
