import hashlib
import json
import logging
from pathlib import Path

import pytest
import sqlalchemy as sa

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
    SnapshotFile,
    ToolRun,
)
from app.review.tools import gitleaks, ruff, semgrep
from app.review.tools.runner import run_tools
from app.review.tools.types import ContainerResult, ToolFinding

HEAD = "a" * 40
BASE = "b" * 40
BACKEND = Path(__file__).resolve().parents[3]
SECRET = "AKIAZQ7RAWSECRET4242"

APP = "".join(f"line {i}\n" for i in range(1, 11)).encode()  # 10 lines
BIG = "".join(f"x{i} = {i}\n" for i in range(1, 701)).encode()  # 700 lines
BINARY = b"\x00\x01\x02 binary\n"
CREDS = f'aws_key = "{SECRET}"\nother = 1\n'.encode()


class FakeAdapter:
    def __init__(
        self, name="fake", findings=(), *, uses_rules=False, ok=frozenset({0, 1}),
        mask_paths=(), env=None, error=None, image="img/fake:1",
    ):
        self.name = name
        self.uses_rules = uses_rules
        self.ok_exit_codes = ok
        self.mask_paths = mask_paths
        if env is not None:
            self.env = env
        self._findings = list(findings)
        self._error = error
        self._image = image
        self.parsed = []

    def image(self, settings):
        return self._image

    def spec_args(self, settings):
        return ["scan", "/src"]

    def parse(self, stdout):
        self.parsed.append(stdout)
        if self._error is not None:
            raise self._error
        return list(self._findings)


class BareAdapter:
    """An adapter without the optional ``mask_paths``/``env`` attributes."""

    name = "bare"
    uses_rules = False
    ok_exit_codes = frozenset({0})

    def image(self, settings):
        return "img/bare:1"

    def spec_args(self, settings):
        return []

    def parse(self, stdout):
        return []


class FakeRun:
    """Records each ContainerSpec; returns results by image (default ok/0)."""

    def __init__(self, results=None, default=None, on_call=None):
        self.results = dict(results or {})
        self.default = default or ContainerResult("ok", 0, b"[]", 12)
        self.specs = []
        self.on_call = on_call

    def __call__(self, spec, settings):
        self.specs.append(spec)
        if self.on_call is not None:
            self.on_call(spec)
        result = self.results.get(spec.image, self.default)
        if isinstance(result, BaseException):
            raise result
        return result


def f(path="app.py", start=1, end=None, *, tool="fake", rule="r1", severity="medium",
      snippet="", title="t", description="d", why="w", fix=None, confidence="high"):
    return ToolFinding(
        tool=tool, rule_id=rule, severity=severity, title=title, description=description,
        path=path, start_line=start, end_line=start if end is None else end,
        snippet=snippet, why=why, suggested_fix=fix, confidence=confidence,
    )


@pytest.fixture
def store(tmp_path):
    return LocalSnapshotStore(tmp_path / "snaps")


@pytest.fixture
def ctx(session):
    org = Organization(name="o")
    session.add(org)
    session.flush()
    proj = Project(
        organization_id=org.id, name="p", source_type="github", github_repo="base/repo",
    )
    session.add(proj)
    session.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=proj.id, number=7, title="t", author="a",
        state="open", draft=False, base_ref="main", head_ref="f", head_repo="fork/repo",
        html_url="https://github.com/base/repo/pull/7", latest_head_sha=HEAD,
    )
    session.add(pr)
    session.flush()
    return proj, pr


def make_rev(session, store, ctx, files=None, ranges=None, status="ready", snapshot=True):
    proj, pr = ctx
    files = {"app.py": APP, "bin.dat": BINARY} if files is None else files
    snap = build_snapshot(
        session, store, proj, "pr:7", [RawFile(p, d) for p, d in files.items()]
    )
    rev = PullRequestRevision(
        organization_id=proj.organization_id, pull_request_id=pr.id, head_sha=HEAD,
        base_sha=BASE, status=status, snapshot_id=snap.id if snapshot else None,
    )
    session.add(rev)
    session.flush()
    for path, rs in (ranges or {}).items():
        session.add(
            PullRequestFile(
                organization_id=proj.organization_id, revision_id=rev.id, path=path,
                previous_path=None, status="modified", additions=1, deletions=1,
                patch=None, patch_available=True, changed_ranges=rs,
            )
        )
    session.flush()
    return rev


def go(session, store, rev, adapters, run=None, clock=None, **settings):
    run = run or FakeRun()
    kw = {"adapters": adapters, "run": run}
    if clock is not None:
        kw["clock"] = clock
    run_tools(session, store, rev, Settings(**settings), **kw)
    return run


def tool_runs(session, rev):
    rows = session.scalars(
        sa.select(ToolRun).where(ToolRun.revision_id == rev.id).order_by(ToolRun.tool)
    ).all()
    return {r.tool: r for r in rows}


def findings(session, rev, tool=None):
    q = sa.select(Finding).where(Finding.revision_id == rev.id)
    if tool is not None:
        q = q.where(Finding.tool == tool)
    return list(session.scalars(q.order_by(Finding.path, Finding.start_line, Finding.rule_id)))


def columns(row):
    return [getattr(row, c.key) for c in row.__table__.columns]


# --- happy path, in_diff, specs ------------------------------------------------------


def test_in_diff_flags_and_tool_run_row(session, store, ctx):
    rev = make_rev(session, store, ctx, ranges={"app.py": [[3, 4]]})
    adapter = FakeAdapter(findings=[f(start=1), f(start=4, rule="r2"), f(start=2, end=3, rule="r3")])
    run = go(session, store, rev, [adapter])
    rows = findings(session, rev)
    assert [(r.start_line, r.in_diff) for r in rows] == [(1, False), (2, True), (4, True)]
    tr = tool_runs(session, rev)["fake"]
    assert (tr.status, tr.error, tr.findings_total, tr.findings_stored) == ("ok", None, 3, 3)
    assert tr.duration_ms == 12 and tr.version is None
    assert tr.organization_id == rev.organization_id
    assert all(r.organization_id == rev.organization_id for r in rows)
    assert all(r.source == "tool_confirmed" and r.tool == "fake" for r in rows)
    assert adapter.parsed == [b"[]"]
    spec = run.specs[0]
    assert spec.image == "img/fake:1" and spec.args == ["scan", "/src"]
    assert spec.src_dir == store.path_for(rev.snapshot_id)
    assert spec.rules_dir is None and spec.mask_files == [] and spec.env == {}


def test_rules_dir_resolved_against_backend_for_rule_using_adapters(session, store, ctx, tmp_path):
    rev = make_rev(session, store, ctx)
    run = go(session, store, rev, [FakeAdapter(uses_rules=True)])
    assert run.specs[0].rules_dir == BACKEND / "rules"
    run = go(session, store, rev, [FakeAdapter(uses_rules=True)], rules_dir=str(tmp_path))
    assert run.specs[0].rules_dir == tmp_path


def test_fingerprint_and_snippet_rebuilt_from_snapshot(session, store, ctx):
    rev = make_rev(session, store, ctx)
    go(session, store, rev, [FakeAdapter(findings=[f(start=2, end=3), f(start=5, rule="r2", snippet="own")])])
    a, b = findings(session, rev)
    assert a.snippet == "line 2\nline 3"
    assert b.snippet == "own"
    expected = hashlib.sha256("fake|r1|app.py|2|line 2\nline 3".encode()).hexdigest()
    assert a.fingerprint == expected


def test_bad_changed_ranges_entries_are_tolerated(session, store, ctx):
    bad = [[1], "x", [True, 3], None, [5, "7"], {"a": 1}, [8, 9]]
    rev = make_rev(session, store, ctx, ranges={"app.py": bad})
    go(session, store, rev, [FakeAdapter(findings=[f(start=1), f(start=3, rule="b"), f(start=9, rule="c")])])
    assert [(r.start_line, r.in_diff) for r in findings(session, rev)] == [
        (1, False), (3, False), (9, True),
    ]


def test_ranges_for_other_paths_do_not_count(session, store, ctx):
    rev = make_rev(
        session, store, ctx, files={"app.py": APP, "lib.py": APP},
        ranges={"lib.py": [[1, 10]]},
    )
    go(session, store, rev, [FakeAdapter(findings=[f(start=1), f("lib.py", 1)])])
    assert [(r.path, r.in_diff) for r in findings(session, rev)] == [
        ("app.py", False), ("lib.py", True),
    ]


# --- validation ----------------------------------------------------------------------


def test_invalid_paths_and_lines_dropped_or_clamped(session, store, ctx):
    rev = make_rev(session, store, ctx)
    adapter = FakeAdapter(findings=[
        f("missing.py", 1, rule="a"),
        f("../app.py", 1, rule="b"),
        f("/src/app.py", 1, rule="c"),
        f("app.py", 0, rule="d"),
        f("app.py", 11, rule="e"),
        f("bin.dat", 1, rule="f"),
        f("app.py", 9, 50, rule="g"),
        f("app.py", 10, rule="h"),
    ])
    go(session, store, rev, [adapter])
    rows = findings(session, rev)
    # bin.dat is a binary-flagged snapshot file: kept without a snapshot slice (final review I2).
    assert [(r.rule_id, r.start_line, r.end_line) for r in rows] == [
        ("g", 9, 10), ("h", 10, 10), ("f", 1, 1),
    ]
    assert rows[0].snippet == "line 9\nline 10" and rows[2].snippet == ""
    tr = tool_runs(session, rev)["fake"]
    assert (tr.findings_total, tr.findings_stored, tr.error) == (3, 3, None)


def test_binary_flagged_file_finding_kept_with_adapter_snippet(session, store, ctx):
    # Deliberate change (final review I2): one NUL byte flags a file as binary, so dropping
    # its findings let an author hide them. They are kept, with the adapter's snippet only.
    rev = make_rev(session, store, ctx)
    adapter = FakeAdapter(findings=[
        f("bin.dat", 1, snippet="x", rule="own"),
        f("bin.dat", 1, rule="empty"),
        f("bin.dat", 5, 900, rule="long"),
        f("bin.dat", 0, rule="zero"),
        f("bin.dat", 4, 3, rule="reversed"),
    ])
    go(session, store, rev, [adapter])
    rows = {r.rule_id: r for r in findings(session, rev)}
    assert set(rows) == {"own", "empty", "long"}
    assert rows["own"].snippet == "x" and rows["empty"].snippet == ""
    assert (rows["long"].start_line, rows["long"].end_line) == (5, 205)
    tr = tool_runs(session, rev)["fake"]
    assert (tr.status, tr.error, tr.findings_total) == ("ok", None, 3)


def test_binary_flagged_file_never_read_from_store(session, store, ctx):
    rev = make_rev(session, store, ctx)
    reads = []

    class Spy:
        def path_for(self, sid):
            return store.path_for(sid)

        def get(self, sid, path):
            reads.append(path)
            return store.get(sid, path)

    go(session, Spy(), rev, [FakeAdapter(findings=[f("bin.dat", 1)])])
    assert reads == [] and len(findings(session, rev)) == 1


def test_gitleaks_finding_on_binary_flagged_file_kept_redacted(session, store, ctx):
    data = b"\x00" + CREDS
    rev = make_rev(session, store, ctx, files={"creds.env": data})
    leak = FakeAdapter("gitleaks", [
        f("creds.env", 1, tool="gitleaks", rule="aws", snippet='aws_key = "***REDACTED***"'),
    ], image="img/gitleaks")
    sem = FakeAdapter("semgrep", [
        f("creds.env", 1, tool="semgrep", rule="own", snippet=f'aws_key = "{SECRET}"'),
        f("creds.env", 2, tool="semgrep", rule="empty"),
    ], image="img/semgrep")
    go(session, store, rev, [sem, leak])
    rows = {r.rule_id: r for r in findings(session, rev)}
    assert rows["aws"].snippet == 'aws_key = "***REDACTED***"'
    assert rows["own"].snippet == MARK and rows["empty"].snippet == ""
    for row in [*rows.values(), *tool_runs(session, rev).values()]:
        for value in columns(row):
            assert SECRET not in str(value)


def test_unreadable_file_is_skipped(session, store, ctx):
    rev = make_rev(session, store, ctx)

    class Broken:
        def path_for(self, sid):
            return store.path_for(sid)

        def get(self, sid, path):
            raise FileNotFoundError(path)

    adapter = FakeAdapter(findings=[f(start=1), f(start=2), f("missing.py", 1)])
    go(session, Broken(), rev, [adapter])
    assert findings(session, rev) == []
    tr = tool_runs(session, rev)["fake"]
    assert (tr.status, tr.findings_total) == ("ok", 0)
    # Unreadable snapshot files are counted (not-in-snapshot paths are not).
    assert tr.error == "2 finding(s) dropped (file unreadable)"


def test_duplicates_collapse(session, store, ctx):
    rev = make_rev(session, store, ctx)
    go(session, store, rev, [FakeAdapter(findings=[f(start=2), f(start=2), f(start=2, end=3, snippet="line 2")])])
    rows = findings(session, rev)
    assert len(rows) == 1
    tr = tool_runs(session, rev)["fake"]
    assert (tr.findings_total, tr.findings_stored) == (1, 1)


def test_text_cleaned_and_truncated(session, store, ctx):
    rev = make_rev(session, store, ctx)
    dirty = "a\x00b\ud800c"
    adapter = FakeAdapter(findings=[f(
        start=1, rule="r" * 300 + dirty, title="T" * 600 + dirty, description="D" * 5000,
        why=dirty * 2000, fix="F" * 5000, snippet="S" * 2500 + dirty,
        severity="BOGUS", confidence="nope",
    ), f(start=2, rule="", title="", fix="")])
    go(session, store, rev, [adapter])
    a, b = findings(session, rev)
    assert len(a.rule_id) == 255 and len(a.title) == 512
    assert len(a.description) == 4000 and len(a.suggested_fix) == 4000
    assert len(a.snippet) == 2000 and len(a.why) <= 4000
    assert a.why.startswith("abc")
    assert (a.severity, a.confidence) == ("medium", "medium")
    assert b.rule_id == "unknown" and b.title == "unknown" and b.suggested_fix is None
    for row in (a, b, tool_runs(session, rev)["fake"]):
        for value in columns(row):
            if isinstance(value, str):
                assert "\x00" not in value
                assert not any(0xD800 <= ord(c) <= 0xDFFF for c in value)


# --- cap -----------------------------------------------------------------------------


def test_cap_keeps_in_diff_findings_first(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"big.py": BIG}, ranges={"big.py": [[650, 652]]})
    legacy = [f("big.py", i, severity="critical") for i in range(1, 601)]
    fresh = [f("big.py", i, severity="info") for i in (650, 651, 652)]
    go(session, store, rev, [FakeAdapter(findings=legacy + fresh)])
    tr = tool_runs(session, rev)["fake"]
    assert (tr.findings_total, tr.findings_stored) == (603, 500)
    rows = findings(session, rev)
    assert len(rows) == 500
    assert sorted(r.start_line for r in rows if r.in_diff) == [650, 651, 652]
    # The legacy findings kept are the first by path/line.
    assert max(r.start_line for r in rows if not r.in_diff) == 497


def test_cap_orders_by_severity_then_path_and_line(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"a.py": APP, "b.py": APP})
    adapter = FakeAdapter(findings=[
        f("a.py", 1, rule="low", severity="low"),
        f("b.py", 3, rule="crit-b", severity="critical"),
        f("a.py", 7, rule="crit-a7", severity="critical"),
        f("a.py", 2, rule="crit-a2", severity="critical"),
        f("a.py", 4, rule="high", severity="high"),
    ])
    go(session, store, rev, [adapter], max_findings_per_tool=4)
    kept = {r.rule_id for r in findings(session, rev)}
    assert kept == {"crit-a2", "crit-a7", "crit-b", "high"}
    tr = tool_runs(session, rev)["fake"]
    assert (tr.findings_total, tr.findings_stored) == (5, 4)


# --- statuses ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("result", "parse_error", "status", "error"),
    [
        (ContainerResult("unavailable", None, b"", 5), None, "unavailable",
         "docker or the tool image is not available: run docker pull img/fake:1"),
        (ContainerResult("timeout", None, b"", 5), None, "timeout", "tool timed out"),
        (ContainerResult("output_too_large", None, b"", 5), None, "output_too_large",
         "tool output too large"),
        (ContainerResult("failed", None, b"", 5), None, "failed", "tool run failed"),
        (ContainerResult("weird", None, b"", 5), None, "failed", "tool run failed"),
        (ContainerResult("ok", 2, b"[]", 5), None, "failed", "tool exited with code 2"),
        (ContainerResult("ok", 0, b"junk", 5), ValueError("boom " + SECRET), "failed",
         "unparseable tool output"),
        (ContainerResult("ok", 0, b"[[[[", 5), RecursionError("deep"), "failed",
         "unparseable tool output"),
    ],
)
def test_status_mapping(session, store, ctx, result, parse_error, status, error):
    rev = make_rev(session, store, ctx)
    adapter = FakeAdapter(findings=[f(start=1)], error=parse_error)
    go(session, store, rev, [adapter], run=FakeRun(default=result))
    tr = tool_runs(session, rev)["fake"]
    assert (tr.status, tr.error) == (status, error)
    assert (tr.findings_total, tr.findings_stored, tr.duration_ms) == (0, 0, 5)
    assert findings(session, rev) == []


def test_unavailable_error_is_bounded(session, store, ctx):
    rev = make_rev(session, store, ctx)
    adapter = FakeAdapter(image="img/" + "x" * 400)
    go(session, store, rev, [adapter], run=FakeRun(default=ContainerResult("unavailable", None, b"", 1)))
    err = tool_runs(session, rev)["fake"].error
    assert len(err) == 255 and err.startswith("docker or the tool image is not available")


def test_failing_tool_does_not_stop_next(session, store, ctx):
    rev = make_rev(session, store, ctx)
    first = FakeAdapter("one", image="img/one:1")
    second = FakeAdapter("two", [f(start=1, tool="two")], image="img/two:1")
    run = FakeRun({"img/one:1": ContainerResult("timeout", None, b"", 9)})
    go(session, store, rev, [first, second], run=run)
    runs = tool_runs(session, rev)
    assert runs["one"].status == "timeout" and runs["two"].status == "ok"
    assert [r.tool for r in findings(session, rev)] == ["two"]


def test_time_budget_exhaustion(session, store, ctx):
    rev = make_rev(session, store, ctx)
    now = [100.0]

    def advance(spec):
        now[0] += 11

    run = FakeRun(on_call=advance)
    adapters = [FakeAdapter(n, [f(start=1, tool=n)], image=f"img/{n}") for n in ("a", "b", "c")]
    go(session, store, rev, adapters, run=run, clock=lambda: now[0], tools_total_budget_seconds=10)
    assert [s.image for s in run.specs] == ["img/a"]
    runs = tool_runs(session, rev)
    assert runs["a"].status == "ok"
    for name in ("b", "c"):
        assert (runs[name].status, runs[name].error) == ("failed", "time budget exhausted")
        assert (runs[name].findings_total, runs[name].findings_stored) == (0, 0)
        assert runs[name].duration_ms == 0
    assert [r.tool for r in findings(session, rev)] == ["a"]


def test_within_budget_runs_everything(session, store, ctx):
    rev = make_rev(session, store, ctx)
    now = [0.0]
    run = FakeRun(on_call=lambda spec: now.__setitem__(0, now[0] + 4))
    adapters = [FakeAdapter(n, image=f"img/{n}") for n in ("a", "b", "c")]
    go(session, store, rev, adapters, run=run, clock=lambda: now[0], tools_total_budget_seconds=10)
    assert len(run.specs) == 3


# --- spec details: masks, env --------------------------------------------------------


def test_mask_passed_only_when_file_exists(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"app.py": APP, ".gitleaksignore": b"abc\n"})
    adapter = FakeAdapter(mask_paths=(".gitleaksignore", "missing.cfg", ".gitleaksignore"))
    run = go(session, store, rev, [adapter])
    assert run.specs[0].mask_files == [".gitleaksignore"]


def test_mask_not_passed_when_file_absent(session, store, ctx):
    rev = make_rev(session, store, ctx)
    run = go(session, store, rev, [gitleaks.ADAPTER])
    assert run.specs[0].mask_files == []
    assert run.specs[0].rules_dir == BACKEND / "rules"


def test_real_gitleaks_adapter_masks_existing_ignore_file(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"app.py": APP, ".gitleaksignore": b"x\n"})
    run = go(session, store, rev, [gitleaks.ADAPTER])
    assert run.specs[0].mask_files == [".gitleaksignore"]


@pytest.mark.parametrize("stored", [".GitLeaksIgnore", ".GITLEAKSIGNORE", ".gitleaksignore"])
def test_mask_matches_stored_name_case_insensitively(session, store, ctx, stored):
    # On a case-insensitive host (Docker Desktop bind mounts on Windows/macOS) gitleaks'
    # lookup of /src/.gitleaksignore resolves to the stored name, so that name is masked,
    # and (live-verified) the declared name too, since only a mount at the exact name
    # gitleaks opens hides the file. On a case-sensitive host only the stored name.
    rev = make_rev(session, store, ctx, files={"app.py": APP, stored: b"x\n"})
    host_resolves = (store.path_for(rev.snapshot_id) / ".gitleaksignore").is_file()
    run = go(session, store, rev, [gitleaks.ADAPTER])
    extra = [".gitleaksignore"] if host_resolves and stored != ".gitleaksignore" else []
    assert run.specs[0].mask_files == [stored, *extra]


class _DirStore:
    """The real store for reads, but ``path_for`` returns a chosen directory."""

    def __init__(self, inner, directory):
        self._inner = inner
        self._directory = directory

    def get(self, snapshot_id, rel_path):
        return self._inner.get(snapshot_id, rel_path)

    def path_for(self, snapshot_id):
        return self._directory


def test_declared_mask_name_added_when_host_resolves_it(session, store, ctx, tmp_path):
    # Stored as ".GitLeaksIgnore"; the mounted directory resolves ".gitleaksignore" (as a
    # case-insensitive host does): both names are masked, stored name first.
    rev = make_rev(session, store, ctx, files={"app.py": APP, ".GitLeaksIgnore": b"x\n"})
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    (mounted / ".gitleaksignore").write_bytes(b"x\n")
    run = go(session, _DirStore(store, mounted), rev, [gitleaks.ADAPTER])
    assert run.specs[0].mask_files == [".GitLeaksIgnore", ".gitleaksignore"]


def test_declared_mask_name_not_added_when_host_lacks_it(session, store, ctx, tmp_path):
    # A case-sensitive host: ".gitleaksignore" does not exist, so mounting over it would
    # fail; only the stored name is masked.
    rev = make_rev(session, store, ctx, files={"app.py": APP, ".GitLeaksIgnore": b"x\n"})
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    run = go(session, _DirStore(store, mounted), rev, [gitleaks.ADAPTER])
    assert run.specs[0].mask_files == [".GitLeaksIgnore"]


def test_declared_mask_name_masked_when_casefold_disagrees_with_host(
    session, store, ctx, tmp_path
):
    # The stored name uses a dotless i (U+0131): NFC + casefold does not equate it with
    # ".gitleaksignore", but a host whose case table does would let gitleaks read it.
    # Masking follows the host: the mounted directory resolves the declared name (here
    # it really holds that file, so the test is deterministic on every host).
    dotless = ".gitleaks" + chr(0x131) + "gnore"
    rev = make_rev(session, store, ctx, files={"app.py": APP, dotless: b"x\n"})
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    (mounted / ".gitleaksignore").write_bytes(b"x\n")
    run = go(session, _DirStore(store, mounted), rev, [gitleaks.ADAPTER])
    assert ".gitleaksignore" in run.specs[0].mask_files
    assert run.specs[0].mask_files == [".gitleaksignore"]


def test_declared_mask_name_never_added_outside_src(session, store, ctx, tmp_path):
    # A declared name that resolves outside the mounted directory is not masked.
    rev = make_rev(session, store, ctx)
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    (tmp_path / "outside.cfg").write_bytes(b"x\n")
    run = go(session, _DirStore(store, mounted), rev, [FakeAdapter(mask_paths=("../outside.cfg",))])
    assert run.specs[0].mask_files == []


def test_mask_matches_unicode_normalised_name(session, store, ctx):
    nfc = "café.cfg"
    rev = make_rev(session, store, ctx, files={"app.py": APP, nfc: b"x\n"})
    declared = "CAFÉ.CFG"  # NFD, upper case
    # A host that resolves the declared name (macOS APFS is normalisation- and
    # case-insensitive) also gets that exact name masked.
    host_resolves = (store.path_for(rev.snapshot_id) / declared).is_file()
    run = go(session, store, rev, [FakeAdapter(mask_paths=(declared,))])
    assert run.specs[0].mask_files == [nfc, *([declared] if host_resolves else [])]


def test_mask_absent_in_any_case_gives_no_mask(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"app.py": APP, "gitleaksignore.txt": b"x\n"})
    run = go(session, store, rev, [gitleaks.ADAPTER])
    assert run.specs[0].mask_files == []


def test_every_stored_case_variant_is_masked_once(session, store, ctx):
    # A case-sensitive store can hold two variants (the builder rejects them, so add the
    # second row directly); both are masked, each once, even if declared twice.
    rev = make_rev(session, store, ctx, files={"app.py": APP, ".gitleaksignore": b"x\n"})
    session.add(SnapshotFile(
        organization_id=rev.organization_id, snapshot_id=rev.snapshot_id,
        path=".GitLeaksIgnore", size_bytes=2, sha256="0" * 64, is_binary=False,
    ))
    session.flush()
    adapter = FakeAdapter(mask_paths=(".gitleaksignore", ".GITLEAKSIGNORE", 7))
    host_resolves = (store.path_for(rev.snapshot_id) / ".GITLEAKSIGNORE").is_file()
    run = go(session, store, rev, [adapter])
    # The declared ".GITLEAKSIGNORE" is masked by its own name only where the host
    # resolves it (case-insensitive filesystem).
    extra = [".GITLEAKSIGNORE"] if host_resolves else []
    assert run.specs[0].mask_files == [".GitLeaksIgnore", ".gitleaksignore", *extra]


def test_env_passed_through(session, store, ctx):
    rev = make_rev(session, store, ctx)
    run = go(session, store, rev, [semgrep.ADAPTER, FakeAdapter(env={"A": "1"})],
             run=FakeRun({"semgrep/semgrep:1.99.0": ContainerResult("ok", 0, b'{"results": []}', 3)}))
    assert run.specs[0].env == {"HOME": "/tmp"} and type(run.specs[0].env) is dict
    assert run.specs[1].env == {"A": "1"}


def test_adapter_without_optional_attributes(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"app.py": APP, ".gitleaksignore": b"x\n"})
    run = go(session, store, rev, [BareAdapter()])
    assert run.specs[0].mask_files == [] and run.specs[0].env == {}
    assert tool_runs(session, rev)["bare"].status == "ok"


# --- adapter selection ---------------------------------------------------------------


def test_adapters_named_in_settings(session, store, ctx, caplog):
    rev = make_rev(session, store, ctx)
    run = FakeRun()
    with caplog.at_level(logging.WARNING, logger="app.review.tools.runner"):
        run_tools(
            session, store, rev, Settings(tools_enabled=["ruff", "bogus", "gitleaks"]), run=run,
        )
    assert [s.image for s in run.specs] == [Settings().ruff_image, Settings().gitleaks_image]
    assert set(tool_runs(session, rev)) == {"ruff", "gitleaks"}
    assert all(r.status == "ok" for r in tool_runs(session, rev).values())
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "bogus" in warnings[0]


def test_default_tools_enabled_uses_all_three(session, store, ctx):
    rev = make_rev(session, store, ctx)
    run = FakeRun({"semgrep/semgrep:1.99.0": ContainerResult("ok", 0, b'{"results": []}', 3)})
    run_tools(session, store, rev, Settings(), run=run)
    assert [s.image for s in run.specs] == [
        semgrep.ADAPTER.image(Settings()), gitleaks.ADAPTER.image(Settings()),
        ruff.ADAPTER.image(Settings()),
    ]


# --- store problems ------------------------------------------------------------------


class NoPathStore:
    def __init__(self, inner):
        self.inner = inner

    def get(self, sid, path):
        return self.inner.get(sid, path)


class MissingDirStore(NoPathStore):
    def path_for(self, sid):
        raise FileNotFoundError("gone")


@pytest.mark.parametrize("wrapper", [NoPathStore, MissingDirStore])
def test_store_without_snapshot_dir_marks_all_unavailable(session, store, ctx, wrapper):
    rev = make_rev(session, store, ctx)
    run = FakeRun()
    go(session, wrapper(store), rev, [FakeAdapter("a"), FakeAdapter("b")], run=run)
    assert run.specs == []
    runs = tool_runs(session, rev)
    for name in ("a", "b"):
        assert (runs[name].status, runs[name].error) == (
            "unavailable", "snapshot directory not available",
        )
        assert (runs[name].findings_total, runs[name].findings_stored) == (0, 0)


# --- no-ops --------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["pending", "ingesting", "failed"])
def test_non_ready_revision_is_noop(session, store, ctx, status):
    rev = make_rev(session, store, ctx, status=status)
    run = go(session, store, rev, [FakeAdapter(findings=[f(start=1)])])
    assert run.specs == [] and tool_runs(session, rev) == {} and findings(session, rev) == []


def test_revision_without_snapshot_is_noop(session, store, ctx):
    rev = make_rev(session, store, ctx, snapshot=False)
    run = go(session, store, rev, [FakeAdapter(findings=[f(start=1)])])
    assert run.specs == [] and tool_runs(session, rev) == {}


# --- re-runs and persistence ---------------------------------------------------------


def test_rerun_replaces_and_only_touches_rerun_tools(session, store, ctx):
    rev = make_rev(session, store, ctx)
    one = FakeAdapter("one", [f(start=1, tool="one"), f(start=2, tool="one")], image="img/one")
    two = FakeAdapter("two", [f(start=3, tool="two")], image="img/two")
    go(session, store, rev, [one, two])
    before_two = {r.id for r in findings(session, rev, "two")}
    two_run_id = tool_runs(session, rev)["two"].id
    go(session, store, rev, [one])
    go(session, store, rev, [one])
    assert len(findings(session, rev, "one")) == 2
    assert {r.id for r in findings(session, rev, "two")} == before_two
    assert tool_runs(session, rev)["two"].id == two_run_id
    assert session.scalar(
        sa.select(sa.func.count()).select_from(ToolRun).where(ToolRun.revision_id == rev.id)
    ) == 2
    # A re-run with fewer findings replaces, never accumulates.
    go(session, store, rev, [FakeAdapter("one", [f(start=5, tool="one")], image="img/one")])
    assert [r.start_line for r in findings(session, rev, "one")] == [5]


def test_other_revision_rows_untouched(session, store, ctx):
    rev = make_rev(session, store, ctx)
    go(session, store, rev, [FakeAdapter(findings=[f(start=1)])])
    proj, pr = ctx
    other = PullRequestRevision(
        organization_id=proj.organization_id, pull_request_id=pr.id, head_sha="c" * 40,
        base_sha=BASE, status="ready", snapshot_id=rev.snapshot_id,
    )
    session.add(other)
    session.flush()
    go(session, store, other, [FakeAdapter(findings=[f(start=2)])])
    assert [r.start_line for r in findings(session, rev)] == [1]
    assert [r.start_line for r in findings(session, other)] == [2]


def test_persistence_failure_rolls_back_and_keeps_previous_rows(session, store, ctx):
    rev = make_rev(session, store, ctx)
    go(session, store, rev, [FakeAdapter(findings=[f(start=1)])])
    dup = [FakeAdapter(findings=[f(start=2)]), FakeAdapter(findings=[f(start=3)])]
    with pytest.raises(sa.exc.IntegrityError):
        go(session, store, rev, dup)
    assert [r.start_line for r in findings(session, rev)] == [1]
    assert set(tool_runs(session, rev)) == {"fake"}


def test_unexpected_run_exception_propagates_without_rows(session, store, ctx):
    rev = make_rev(session, store, ctx)
    run = FakeRun({"img/fake:1": RuntimeError("daemon exploded")})
    with pytest.raises(RuntimeError):
        go(session, store, rev, [FakeAdapter()], run=run)
    assert tool_runs(session, rev) == {}


def test_does_not_commit(session, store, ctx, monkeypatch):
    rev = make_rev(session, store, ctx)

    def no_commit():
        raise AssertionError("run_tools must not commit")

    monkeypatch.setattr(session, "commit", no_commit)
    go(session, store, rev, [FakeAdapter(findings=[f(start=1)])])
    assert len(findings(session, rev)) == 1


# --- secrets and logs ----------------------------------------------------------------


def test_secret_never_reintroduced_from_snapshot(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"creds.py": CREDS}, ranges={"creds.py": [[1, 1]]})
    adapter = FakeAdapter("gitleaks", [
        f("creds.py", 1, tool="gitleaks", rule="aws-access-token",
          snippet='aws_key = "***REDACTED***"'),
        f("creds.py", 1, tool="gitleaks", rule="generic-api-key", snippet=""),
        f("creds.py", 1, 2, tool="gitleaks", rule="gitleaks-multi", snippet=""),
    ], uses_rules=True)
    go(session, store, rev, [adapter])
    rows = findings(session, rev)
    assert len(rows) == 3
    assert {r.snippet for r in rows} == {'aws_key = "***REDACTED***"', ""}
    for row in [*rows, *tool_runs(session, rev).values()]:
        for value in columns(row):
            assert SECRET not in str(value)


def test_real_gitleaks_report_never_stores_raw_secret(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"creds.py": CREDS})
    line = f'aws_key = "{SECRET}"'
    report = [
        {"RuleID": "aws-access-token", "Description": "AWS key", "File": "/src/creds.py",
         "StartLine": 1, "EndLine": 1, "Line": line, "Match": SECRET, "Secret": SECRET},
        # No Secret field: the adapter fails closed with an empty snippet.
        {"RuleID": "generic", "Description": "Generic", "File": "/src/creds.py",
         "StartLine": 1, "EndLine": 1, "Line": line, "Match": SECRET},
    ]
    run = FakeRun(default=ContainerResult("ok", 1, json.dumps(report).encode(), 7))
    go(session, store, rev, [gitleaks.ADAPTER], run=run)
    rows = findings(session, rev)
    assert len(rows) == 2
    for row in [*rows, *tool_runs(session, rev).values()]:
        for value in columns(row):
            assert SECRET not in str(value)


def test_info_log_per_tool_has_counts_only(session, store, ctx, caplog):
    rev = make_rev(session, store, ctx, files={"creds.py": CREDS})
    adapter = FakeAdapter("gitleaks", [
        f("creds.py", 1, tool="gitleaks", rule="r", snippet="", title=SECRET,
          description=SECRET),
    ])
    bad = FakeAdapter("broken", error=ValueError(SECRET), image="img/broken")
    with caplog.at_level(logging.DEBUG, logger="app.review.tools.runner"):
        go(session, store, rev, [adapter, bad])
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 2
    assert "gitleaks" in infos[0] and "status=ok" in infos[0] and "findings_total=1" in infos[0]
    assert "broken" in infos[1] and "status=failed" in infos[1]
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert "creds.py" not in record.getMessage()


# --- review fixes: secret lines in other tools' snippets, robustness ------------------

MARK = "***REDACTED (secret detected on this line)***"


def leak_adapter(*lines):
    return FakeAdapter("gitleaks", [
        f("creds.py", n, tool="gitleaks", rule=f"leak{n}", snippet='aws_key = "***REDACTED***"')
        for n in lines
    ], image="img/gitleaks")


def test_other_tools_snippets_redact_secret_lines(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"creds.py": CREDS})
    sem = FakeAdapter("semgrep", [
        f("creds.py", 1, tool="semgrep", rule="rebuilt"),
        f("creds.py", 1, 2, tool="semgrep", rule="multi"),
        f("creds.py", 1, tool="semgrep", rule="own", snippet=f'aws_key = "{SECRET}"\nother = 1'),
        f("creds.py", 2, tool="semgrep", rule="clean"),
    ], image="img/semgrep")
    # semgrep runs before gitleaks: redaction must still see gitleaks' lines.
    go(session, store, rev, [sem, leak_adapter(1)])
    rows = {r.rule_id: r for r in findings(session, rev, "semgrep")}
    assert rows["rebuilt"].snippet == MARK
    assert rows["multi"].snippet == MARK + "\nother = 1"
    assert rows["own"].snippet == MARK + "\nother = 1"
    assert rows["clean"].snippet == "other = 1"
    assert rows["rebuilt"].fingerprint == hashlib.sha256(
        f"semgrep|rebuilt|creds.py|1|{MARK}".encode()
    ).hexdigest()
    for row in [*findings(session, rev), *tool_runs(session, rev).values()]:
        for value in columns(row):
            assert SECRET not in str(value)


def test_stored_gitleaks_rows_redact_when_gitleaks_not_rerun(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"creds.py": CREDS})
    go(session, store, rev, [leak_adapter(1)])
    sem = FakeAdapter("semgrep", [f("creds.py", 1, tool="semgrep")], image="img/semgrep")
    go(session, store, rev, [sem])
    assert [r.snippet for r in findings(session, rev, "semgrep")] == [MARK]


def test_secret_lines_include_gitleaks_findings_dropped_by_cap(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"creds.py": CREDS})
    sem = FakeAdapter("semgrep", [f("creds.py", 2, tool="semgrep")], image="img/semgrep")
    go(session, store, rev, [leak_adapter(1, 2), sem], max_findings_per_tool=1)
    assert tool_runs(session, rev)["gitleaks"].findings_stored == 1
    assert [r.snippet for r in findings(session, rev, "semgrep")] == [MARK]


def test_run_value_error_recorded_as_failed(session, store, ctx, caplog):
    rev = make_rev(session, store, ctx)
    run = FakeRun({"img/one": ValueError(f"unsupported character in mount source: {SECRET}")})
    one = FakeAdapter("one", image="img/one")
    two = FakeAdapter("two", [f(start=1, tool="two")], image="img/two")
    with caplog.at_level(logging.DEBUG, logger="app.review.tools.runner"):
        go(session, store, rev, [one, two], run=run)
    runs = tool_runs(session, rev)
    assert (runs["one"].status, runs["one"].error) == ("failed", "tool run failed")
    assert runs["two"].status == "ok"
    assert all(SECRET not in r.getMessage() for r in caplog.records)
    assert any("ValueError" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("exc", [TypeError("t"), KeyError("k"), AttributeError("a")])
def test_any_parse_exception_is_unparseable(session, store, ctx, exc):
    rev = make_rev(session, store, ctx)
    go(session, store, rev, [FakeAdapter(error=exc)])
    tr = tool_runs(session, rev)["fake"]
    assert (tr.status, tr.error) == ("failed", "unparseable tool output")


def test_reversed_and_non_positive_ranges_ignored(session, store, ctx):
    rev = make_rev(session, store, ctx, ranges={"app.py": [[9, 8], [0, 3], [-5, 2]]})
    go(session, store, rev, [FakeAdapter(findings=[f(start=1), f(start=8, end=9, rule="b")])])
    assert [r.in_diff for r in findings(session, rev)] == [False, False]


def test_overlong_path_dropped_not_truncated():
    from app.review.tools import runner

    long_path = "a/" * 600 + "x.py"

    class AnyFiles:
        def get(self, path):
            return APP

    assert runner._normalize("fake", f(long_path, 1), AnyFiles(), {}, {}) == runner.MISSING
    assert runner._normalize("fake", f("x.py", 1), AnyFiles(), {}, {}).__class__ is runner._Stored


def test_adapter_with_none_env_and_mask_paths(session, store, ctx):
    rev = make_rev(session, store, ctx)
    adapter = FakeAdapter(env={"X": "1"})
    adapter.env = None
    adapter.mask_paths = None
    run = go(session, store, rev, [adapter])
    assert run.specs[0].env == {} and run.specs[0].mask_files == []


# --- final review: scan gaps, unreadable counts, failed secret re-run --------------------


class GapAdapter(FakeAdapter):
    def __init__(self, *a, gaps=0, gaps_error=None, **kw):
        super().__init__(*a, **kw)
        self._gaps = gaps
        self._gaps_error = gaps_error
        self.gap_calls = []

    def scan_gaps(self, stdout):
        self.gap_calls.append(stdout)
        if self._gaps_error is not None:
            raise self._gaps_error
        return self._gaps


def test_scan_gaps_recorded_on_ok_run(session, store, ctx):
    rev = make_rev(session, store, ctx)
    adapter = GapAdapter(findings=[f(start=1)], gaps=3)
    go(session, store, rev, [adapter])
    tr = tool_runs(session, rev)["fake"]
    assert (tr.status, tr.error, tr.findings_stored) == ("ok", "3 file(s) not fully scanned", 1)
    assert adapter.gap_calls == [b"[]"]


def test_zero_scan_gaps_leave_error_empty(session, store, ctx):
    rev = make_rev(session, store, ctx)
    go(session, store, rev, [GapAdapter(gaps=0)])
    assert tool_runs(session, rev)["fake"].error is None


@pytest.mark.parametrize("bad", [ValueError(SECRET), KeyError("k"), -1, True, "3"])
def test_scan_gaps_failure_or_junk_is_visible(session, store, ctx, bad):
    rev = make_rev(session, store, ctx)
    if isinstance(bad, BaseException):
        adapter = GapAdapter(findings=[f(start=1)], gaps_error=bad)
    else:
        adapter = GapAdapter(findings=[f(start=1)], gaps=bad)
    go(session, store, rev, [adapter])
    tr = tool_runs(session, rev)["fake"]
    assert (tr.status, tr.error, tr.findings_stored) == ("ok", "scan coverage unknown", 1)


def test_scan_gaps_not_consulted_on_failed_run(session, store, ctx):
    rev = make_rev(session, store, ctx)
    adapter = GapAdapter(gaps=3)
    go(session, store, rev, [adapter], run=FakeRun(default=ContainerResult("ok", 2, b"", 1)))
    assert adapter.gap_calls == []
    assert tool_runs(session, rev)["fake"].error == "tool exited with code 2"


def test_scan_gaps_and_unreadable_combined(session, store, ctx):
    rev = make_rev(session, store, ctx)

    class Broken:
        def path_for(self, sid):
            return store.path_for(sid)

        def get(self, sid, path):
            raise PermissionError(path)

    go(session, Broken(), rev, [GapAdapter(findings=[f(start=1)], gaps=2)])
    assert tool_runs(session, rev)["fake"].error == (
        "2 file(s) not fully scanned; 1 finding(s) dropped (file unreadable)"
    )


def test_real_semgrep_errors_surface_as_scan_gaps(session, store, ctx):
    rev = make_rev(session, store, ctx)
    out = json.dumps({
        "results": [], "paths": {"scanned": ["/src/app.py"]},
        "errors": [{"code": 3, "level": "warn", "type": ["PartialParsing"],
                    "message": f"Syntax error: {SECRET}", "path": "/src/app.py"}],
    }).encode()
    run = FakeRun(default=ContainerResult("ok", 0, out, 4))
    go(session, store, rev, [semgrep.ADAPTER], run=run)
    tr = tool_runs(session, rev)["semgrep"]
    assert (tr.status, tr.error) == ("ok", "1 file(s) not fully scanned")
    assert SECRET not in str(columns(tr))


def test_failed_gitleaks_rerun_keeps_stored_secret_lines(session, store, ctx):
    rev = make_rev(session, store, ctx, files={"creds.py": CREDS})
    go(session, store, rev, [leak_adapter(1)])
    run = FakeRun({"img/gitleaks": ContainerResult("timeout", None, b"", 5)})
    sem = FakeAdapter("semgrep", [f("creds.py", 1, tool="semgrep")], image="img/semgrep")
    go(session, store, rev, [leak_adapter(1), sem], run=run)
    assert tool_runs(session, rev)["gitleaks"].status == "timeout"
    assert [r.snippet for r in findings(session, rev, "semgrep")] == [MARK]
    for row in findings(session, rev):
        for value in columns(row):
            assert SECRET not in str(value)


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [
        (["semgrep", "gitleaks", "ruff"], {"semgrep", "gitleaks", "ruff"}),
        (["ruff", "eslint", "Semgrep", ""], {"ruff"}),
        (["eslint"], set()),
        ([], set()),
        (["ruff", "ruff"], {"ruff"}),
    ],
)
def test_expected_tool_names_are_the_known_enabled_tools(enabled, expected):
    from app.review.tools.runner import BUILTIN_ADAPTERS, expected_tool_names

    names = expected_tool_names(Settings(tools_enabled=enabled))
    assert names == expected and names <= set(BUILTIN_ADAPTERS)
