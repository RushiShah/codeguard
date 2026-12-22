"""Run the deterministic analysis tools for one pull request revision and store findings.

``run_tools_on_snapshot`` shares the same load/run/validate/redact core for a bare
snapshot (whole-codebase scans) and returns the findings without storing anything.

``run_tools`` flushes but never commits (the caller owns the transaction). Everything it
needs from the database is loaded first; the (long) container runs hold no row lock; the
results are then written in one savepoint that replaces this revision's ``ToolRun`` and
``Finding`` rows for the tools that were run, leaving other tools' rows alone. An
unexpected exception propagates after the savepoint is rolled back (job retry).

Tool output is untrusted: findings are kept only for files of the revision's snapshot,
with lines clamped into the file, and every stored string is cleaned and truncated. A file
flagged binary (a NUL byte near the start, which an author controls) is never read: its
findings keep the adapter's snippet and get only a sanity bound on their lines. Findings
dropped because a file could not be read, and files an adapter reports as not fully
scanned (``scan_gaps``), are counted in ``ToolRun.error`` while the status stays ``ok``. Only fixed error strings are stored, never stderr or exception text. Secret
findings keep the adapter's redacted snippet and are never re-sliced from the snapshot;
in every other tool's snippet, each line a secret finding covers (this run's, or any
stored row of a secret tool, even one being re-run) is replaced by a fixed marker line.

Owner standards (Plan 3B): when an adapter declares ``standards_args`` and the project has
active executable rules, the canonical rule files are written once per run into a fresh
directory under ``settings.standards_tmp_dir`` (never inside the snapshot store), mounted
read-only at ``/standards`` for those adapters only, and removed in a ``finally``. If they
cannot be prepared the tool still runs without them and ``ToolRun.error`` says so.
"""

import hashlib
import logging
import shutil
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingestion.collisions import path_key
from app.ingestion.store import SnapshotStore
from app.models import (
    Finding,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    SnapshotFile,
    ToolRun,
)
from app.review.tools import gitleaks, ruff, semgrep
from app.review.tools.normalize import (
    SEVERITIES,
    bounded,
    clamp_lines,
    line_slice,
    norm_severity,
)
from app.review.tools.sandbox import resolve_rules_dir, resolve_standards_tmp_dir, run_container
from app.review.tools.types import ContainerResult, ContainerSpec, ToolAdapter, ToolFinding
from app.standards.service import write_standards_dir

log = logging.getLogger(__name__)

BUILTIN_ADAPTERS: dict[str, ToolAdapter] = {
    a.name: a for a in (semgrep.ADAPTER, gitleaks.ADAPTER, ruff.ADAPTER)
}
# Tools whose findings contain secrets: their snippet is never rebuilt from the snapshot.
SECRET_TOOLS = frozenset({gitleaks.ADAPTER.name})

_TOOL_MAX = 32
_ERROR_MAX = 255
_TITLE_MAX = 512
_RULE_MAX = 255
_PATH_MAX = 1024
_SNIPPET_MAX = 2000
_TEXT_MAX = 4000
_CONFIDENCES = ("high", "medium", "low")
_FILE_CACHE = 64

ERR_TIMEOUT = "tool timed out"
ERR_TOO_LARGE = "tool output too large"
ERR_FAILED = "tool run failed"
ERR_UNPARSEABLE = "unparseable tool output"
ERR_BUDGET = "time budget exhausted"
ERR_NO_SNAPSHOT_DIR = "snapshot directory not available"
ERR_COVERAGE_UNKNOWN = "scan coverage unknown"
# Owner standards could not be prepared (bad standards_tmp_dir, a directory inside the
# snapshot store, a write failure): the tool ran without them.
ERR_STANDARDS_NOT_APPLIED = "standards rules not applied"
# Lines beyond start that a finding on a binary-flagged (unread) file may claim.
_BINARY_MAX_SPAN = 200
# Replaces, in other tools' snippets, every line on which a secret tool found a secret.
SECRET_LINE_MARKER = "***REDACTED (secret detected on this line)***"

SecretLines = dict[str, set[int]]


@dataclass
class _Stored:
    finding: ToolFinding
    in_diff: bool
    fingerprint: str


@dataclass
class _Outcome:
    tool: str
    status: str
    duration_ms: int
    error: str | None = None
    findings: list[_Stored] = field(default_factory=list)
    findings_total: int = 0
    # ok runs only: files the tool did not fully scan (None = unknown) and findings
    # dropped because their snapshot file could not be read.
    scan_gaps: int | None = 0
    unreadable: int = 0
    # Owner standards: rules the tool could not load, and whether they were not applied.
    rule_errors: int = 0
    standards_missing: bool = False


def _unavailable_error(image: str) -> str:
    return bounded(
        f"docker or the tool image is not available: run docker pull {image}", _ERROR_MAX
    )


def _line_count(data: bytes) -> int:
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def _ranges(raw: object) -> list[tuple[int, int]]:
    """Valid inclusive ``[start, end]`` pairs from a JSON ``changed_ranges`` value."""
    out: list[tuple[int, int]] = []
    if not isinstance(raw, list):
        return out
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            continue
        start, end = entry
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (start, end)):
            continue
        if start < 1 or end < start:  # reversed, zero or negative: not a line range
            continue
        out.append((start, end))
    return out


def _redact_lines(snippet: str, start: int, secret_lines: set[int]) -> str:
    """Replace each snippet line that maps (by offset from ``start``) to a secret line."""
    if not snippet or not secret_lines:
        return snippet
    lines = snippet.split("\n")
    return "\n".join(
        SECRET_LINE_MARKER if start + i in secret_lines else line for i, line in enumerate(lines)
    )


def _fingerprint(tool: str, rule_id: str, path: str, start: int, snippet: str) -> str:
    key = f"{tool}|{rule_id}|{path}|{start}|{snippet}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


MISSING = "missing"
BINARY = "binary"
UNREADABLE = "unreadable"


class _Files:
    """Snapshot files for validation, with a small read cache.

    ``get`` returns file bytes, or ``MISSING`` (not a snapshot file), ``BINARY`` (flagged
    binary: never read) or ``UNREADABLE`` (the store could not read it).
    """

    def __init__(
        self, store: SnapshotStore, snapshot_id, text_paths: set[str], binary_paths: set[str]
    ) -> None:
        self._store = store
        self._snapshot_id = snapshot_id
        self._text_paths = text_paths
        self._binary_paths = binary_paths
        self._cache: dict[str, bytes | None] = {}

    def get(self, path: object) -> bytes | str:
        if not isinstance(path, str):
            return MISSING
        if path in self._binary_paths:
            return BINARY
        if path not in self._text_paths:
            return MISSING
        if path in self._cache:
            cached = self._cache[path]
            return UNREADABLE if cached is None else cached
        try:
            data = self._store.get(self._snapshot_id, path)
        except (OSError, ValueError):
            data = None
        if len(self._cache) >= _FILE_CACHE:
            self._cache.clear()
        self._cache[path] = data
        return UNREADABLE if data is None else data


def _is_secret(tool: str, raw: ToolFinding) -> bool:
    return tool in SECRET_TOOLS or raw.tool in SECRET_TOOLS


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate(raw: ToolFinding, files: _Files) -> tuple[bytes | None, int, int] | str:
    """(file data or None for a binary-flagged file, start, end), else why it is dropped:
    ``UNREADABLE`` (counted) or ``MISSING`` (bad path or lines; not counted)."""
    if not isinstance(raw.path, str) or len(raw.path) > _PATH_MAX:
        return MISSING
    data = files.get(raw.path)
    if data == UNREADABLE:
        return UNREADABLE
    if data == MISSING:
        return MISSING
    if data == BINARY:
        start, end = raw.start_line, raw.end_line
        if not (_int(start) and _int(end)) or start < 1 or end < start:
            return MISSING
        return None, start, min(end, start + _BINARY_MAX_SPAN)
    lines = clamp_lines(raw.start_line, raw.end_line, _line_count(data))
    if lines is None:
        return MISSING
    return data, lines[0], lines[1]


def _normalize(
    tool: str,
    raw: ToolFinding,
    files: _Files,
    ranges: dict[str, list[tuple[int, int]]],
    secret_lines: SecretLines,
) -> _Stored | str:
    valid = _validate(raw, files)
    if isinstance(valid, str):
        return valid
    data, start, end = valid

    snippet = raw.snippet if isinstance(raw.snippet, str) else ""
    if _is_secret(tool, raw):
        # Keep the adapter's redacted snippet exactly: re-slicing would restore the secret.
        snippet = bounded(snippet, _SNIPPET_MAX)
    else:
        if not snippet and data is not None:
            # Never for a binary-flagged file (data None): it is not read at all.
            snippet = line_slice(data, start, end, _SNIPPET_MAX)
        # Redact before truncating and fingerprinting: a secret line never reaches storage.
        snippet = bounded(_redact_lines(snippet, start, secret_lines.get(raw.path, set())),
                          _SNIPPET_MAX)

    rule_id = bounded(raw.rule_id, _RULE_MAX) or "unknown"
    path = bounded(raw.path, _PATH_MAX)
    confidence = raw.confidence if raw.confidence in _CONFIDENCES else "medium"
    finding = ToolFinding(
        tool=tool,
        rule_id=rule_id,
        severity=norm_severity(raw.severity, "medium"),
        title=bounded(raw.title, _TITLE_MAX) or bounded(rule_id, _TITLE_MAX),
        description=bounded(raw.description, _TEXT_MAX),
        path=path,
        start_line=start,
        end_line=end,
        snippet=snippet,
        why=bounded(raw.why, _TEXT_MAX),
        suggested_fix=bounded(raw.suggested_fix, _TEXT_MAX) or None,
        confidence=confidence,
    )
    in_diff = any(s <= end and start <= e for s, e in ranges.get(path, ()))
    return _Stored(finding, in_diff, _fingerprint(tool, rule_id, path, start, snippet))


def _collect(
    tool: str,
    parsed: list[ToolFinding],
    files: _Files,
    ranges: dict[str, list[tuple[int, int]]],
    secret_lines: SecretLines,
    cap: int,
) -> tuple[list[_Stored], int, int]:
    """Validated, deduplicated findings sorted for the cap; (kept, total before cap,
    findings dropped because their file was unreadable)."""
    seen: dict[str, _Stored] = {}
    unreadable = 0
    for raw in parsed:
        stored = _normalize(tool, raw, files, ranges, secret_lines)
        if stored == UNREADABLE:
            unreadable += 1
        elif isinstance(stored, _Stored) and stored.fingerprint not in seen:
            seen[stored.fingerprint] = stored
    ordered = sorted(
        seen.values(),
        key=lambda s: (
            not s.in_diff,
            SEVERITIES.index(s.finding.severity),
            s.finding.path,
            s.finding.start_line,
            s.finding.end_line,
            s.finding.rule_id,
            s.fingerprint,
        ),
    )
    return ordered[: max(cap, 0)], len(ordered), unreadable


def expected_tool_names(settings: Settings) -> set[str]:
    """The tools whose ``tool_runs`` row a complete scan has: the enabled names that are
    built-in adapters. Unknown names are ignored by ``run_tools`` (see _select_adapters),
    so no row ever appears for them."""
    return {name for name in settings.tools_enabled or [] if name in BUILTIN_ADAPTERS}


def _select_adapters(settings: Settings) -> list[ToolAdapter]:
    adapters: list[ToolAdapter] = []
    for name in settings.tools_enabled:
        adapter = BUILTIN_ADAPTERS.get(name)
        if adapter is None:
            log.warning("tools: unknown tool %r ignored", bounded(name, _TOOL_MAX))
            continue
        adapters.append(adapter)
    return adapters


def _run_one(
    adapter: ToolAdapter,
    settings: Settings,
    spec: ContainerSpec,
    run: Callable[[ContainerSpec, Settings], ContainerResult],
) -> tuple[_Outcome, list[ToolFinding] | None]:
    """Run one tool; (outcome without findings, parsed findings or None on failure)."""
    tool = bounded(adapter.name, _TOOL_MAX)
    try:
        result = run(spec, settings)
    except ValueError as exc:
        # Sandbox input checks (mount source, mask path, env). Type name only: the
        # message can carry paths.
        log.warning("tools: %s could not start (%s)", tool, type(exc).__name__)
        return _Outcome(tool, "failed", 0, ERR_FAILED), None
    duration = max(int(result.duration_ms or 0), 0)

    def failed(status: str, error: str) -> tuple[_Outcome, None]:
        return _Outcome(tool, status, duration, bounded(error, _ERROR_MAX)), None

    if result.status == "timeout":
        return failed("timeout", ERR_TIMEOUT)
    if result.status == "output_too_large":
        return failed("output_too_large", ERR_TOO_LARGE)
    if result.status == "unavailable":
        return failed("unavailable", _unavailable_error(spec.image))
    if result.status != "ok":
        return failed("failed", ERR_FAILED)
    if result.exit_code not in adapter.ok_exit_codes:
        accepts = getattr(adapter, "accepts_exit", None)
        try:
            accepted = accepts is not None and accepts(result.exit_code, result.stdout) is True
        except Exception:
            accepted = False
        if not accepted:
            return failed("failed", f"tool exited with code {result.exit_code}")
    try:
        parsed = list(adapter.parse(result.stdout))
    except Exception as exc:  # hostile output can break a parser in any way
        log.warning("tools: %s output unparseable (%s)", tool, type(exc).__name__)
        return failed("failed", ERR_UNPARSEABLE)
    outcome = _Outcome(tool, "ok", duration)
    rule_hook = getattr(adapter, "standards_rule_errors", None)
    if rule_hook is not None:
        try:
            errors = rule_hook(result.stdout)
        except Exception:
            errors = 0
        outcome.rule_errors = errors if _int(errors) and errors > 0 else 0
    hook = getattr(adapter, "scan_gaps", None)
    if hook is not None:
        try:
            gaps = hook(result.stdout)
        except Exception as exc:  # the findings stand; only coverage is unknown
            log.warning("tools: %s scan coverage unreadable (%s)", tool, type(exc).__name__)
            gaps = None
        outcome.scan_gaps = gaps if _int(gaps) and gaps >= 0 else None
    return outcome, parsed


def _ok_error(outcome: _Outcome) -> str | None:
    """Fixed-string coverage notes for an ok run (counts only), or None."""
    parts: list[str] = []
    if outcome.standards_missing:
        parts.append(ERR_STANDARDS_NOT_APPLIED)
    if outcome.rule_errors:
        parts.append(f"{outcome.rule_errors} standards rule(s) failed to load")
    if outcome.scan_gaps is None:
        parts.append(ERR_COVERAGE_UNKNOWN)
    elif outcome.scan_gaps:
        parts.append(f"{outcome.scan_gaps} file(s) not fully scanned")
    if outcome.unreadable:
        parts.append(f"{outcome.unreadable} finding(s) dropped (file unreadable)")
    return bounded("; ".join(parts), _ERROR_MAX) or None


def _host_has_file(src_dir: Path, rel: str) -> bool:
    """Whether the host filesystem resolves ``src_dir/rel`` to a regular file (so does a
    bind mount of it); case-insensitive on Windows/macOS hosts, exact on Linux."""
    try:
        target = src_dir / rel
        root = src_dir.resolve()
        return target.is_file() and root in target.resolve().parents
    except (OSError, ValueError):
        return False


def _add_lines(lines: SecretLines, path: str, start: int, end: int) -> None:
    lines.setdefault(path, set()).update(range(start, end + 1))


@dataclass(frozen=True)
class SnapshotFinding:
    finding: ToolFinding  # validated, bounded, snippet already redacted
    fingerprint: str


@dataclass(frozen=True)
class SnapshotToolResult:
    tool: str
    status: str  # ok|unavailable|timeout|failed|output_too_large
    duration_ms: int
    error: str | None  # fixed strings only (same notes as ToolRun.error)
    findings_total: int  # after dedupe, before the cap
    findings: list[SnapshotFinding]
    scan_gaps: int | None  # files not fully scanned (None: unknown, or the run did not finish)


def _run_snapshot_core(
    session: Session,
    store: SnapshotStore,
    snapshot_id: uuid.UUID,
    selected: list[ToolAdapter],
    names: list[str],
    settings: Settings,
    run: Callable[[ContainerSpec, Settings], ContainerResult],
    started: float,
    clock: Callable[[], float],
    get_project: Callable[[], Project | None],
) -> tuple[list[tuple[_Outcome, list[ToolFinding] | None]], _Files]:
    """Load the snapshot's file list, prepare the sandbox inputs and run every tool.

    Shared by pull request revisions and whole-codebase scans. Holds no row lock across
    the container runs; the standards directory is always removed."""
    # Load everything first: no lock is held across the container runs.
    snapshot_files = session.execute(
        select(SnapshotFile.path, SnapshotFile.is_binary).where(
            SnapshotFile.snapshot_id == snapshot_id
        )
    ).all()
    # Mask paths match stored names by NFC + casefold: on a case-insensitive host
    # filesystem (Docker Desktop bind mounts) a tool opening ".gitleaksignore" gets a
    # stored ".GitLeaksIgnore", so every matching stored name is masked, plus the
    # declared name itself when the host resolves it (see the mask loop below).
    paths_by_key: dict[str, list[str]] = {}
    for path in sorted(path for path, _ in snapshot_files):
        paths_by_key.setdefault(path_key(path), []).append(path)
    text_paths = {path for path, is_binary in snapshot_files if not is_binary}
    binary_paths = {path for path, is_binary in snapshot_files if is_binary}
    files = _Files(store, snapshot_id, text_paths, binary_paths)

    src_dir: Path | None
    try:
        src_dir = store.path_for(snapshot_id)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        src_dir = None
    rules_dir = resolve_rules_dir(settings)

    # Owner standards: written once per run, after the data load and before the first
    # container, and always removed afterwards.
    standards_dir: Path | None = None
    standards_missing = False
    if src_dir is not None and settings.standards_enabled and any(
        _standards_args(a) for a in selected
    ):
        try:
            standards_dir = _write_standards(
                session, store, get_project(), snapshot_id, settings
            )
        except (OSError, ValueError) as exc:
            # Type name only: the message can carry paths.
            log.warning("tools: standards rules not prepared (%s)", type(exc).__name__)
            standards_missing = True
    try:
        runs = _run_all(
            selected, names, settings, src_dir, rules_dir, paths_by_key, standards_dir,
            standards_missing, started, clock, run,
        )
    finally:
        if standards_dir is not None:
            _remove_standards(standards_dir)
    return runs, files


def run_tools(
    session: Session,
    store: SnapshotStore,
    revision: PullRequestRevision,
    settings: Settings,
    *,
    adapters: Sequence[ToolAdapter] | None = None,
    run: Callable[[ContainerSpec, Settings], ContainerResult] = run_container,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    if revision.status != "ready" or revision.snapshot_id is None:
        return
    snapshot_id = revision.snapshot_id
    selected = list(_select_adapters(settings) if adapters is None else adapters)
    started = clock()
    names = [bounded(a.name, _TOOL_MAX) for a in selected]

    ranges: dict[str, list[tuple[int, int]]] = {}
    for path, changed in session.execute(
        select(PullRequestFile.path, PullRequestFile.changed_ranges).where(
            PullRequestFile.revision_id == revision.id
        )
    ):
        ranges[path] = _ranges(changed)

    # Lines holding a secret: every stored secret-tool row of this revision (loaded before
    # the delete, even for a secret tool being re-run, so a re-run that fails keeps the
    # redaction), plus (below) this run's secret findings. Other tools' snippets never
    # show those lines.
    secret_lines: SecretLines = {}
    for path, start, end in session.execute(
        select(Finding.path, Finding.start_line, Finding.end_line).where(
            Finding.revision_id == revision.id, Finding.tool.in_(sorted(SECRET_TOOLS))
        )
    ):
        _add_lines(secret_lines, path, start, max(end, start))

    def revision_project() -> Project | None:
        pr = session.get(PullRequest, revision.pull_request_id)
        project = session.get(Project, pr.project_id) if pr is not None else None
        if project is None or project.organization_id != revision.organization_id:
            return None
        return project

    runs, files = _run_snapshot_core(
        session, store, snapshot_id, selected, names, settings, run, started, clock,
        revision_project,
    )
    _store(session, revision, names, runs, files, ranges, secret_lines, settings)


def run_tools_on_snapshot(
    session: Session,
    store: SnapshotStore,
    snapshot_id: uuid.UUID,
    project: Project,
    settings: Settings,
    *,
    max_findings_per_tool: int | None = None,
    adapters: Sequence[ToolAdapter] | None = None,
    run: Callable[[ContainerSpec, Settings], ContainerResult] = run_container,
    clock: Callable[[], float] = time.monotonic,
) -> list[SnapshotToolResult]:
    """Run the tools on a bare snapshot and return validated findings; stores nothing.

    No changed ranges (every finding has ``in_diff`` False, so the cap keeps the highest
    severity first, then path order). Secret lines come only from this run's secret-tool
    findings. The caller owns persistence and the transaction, and guarantees the
    precondition that ``project`` owns ``snapshot_id`` (it is not re-checked here)."""
    selected = list(_select_adapters(settings) if adapters is None else adapters)
    started = clock()
    names = [bounded(a.name, _TOOL_MAX) for a in selected]
    cap = max_findings_per_tool or settings.max_findings_per_tool
    runs, files = _run_snapshot_core(
        session, store, snapshot_id, selected, names, settings, run, started, clock,
        lambda: project,
    )
    outcomes = _settle(runs, files, {}, {}, cap, lambda o: log.info(
        "tools: snapshot %s tool=%s status=%s duration_ms=%d findings_total=%d "
        "findings_kept=%d",
        snapshot_id, o.tool, o.status, o.duration_ms, o.findings_total, len(o.findings),
    ))
    return [
        SnapshotToolResult(
            tool=o.tool,
            status=o.status,
            duration_ms=o.duration_ms,
            error=o.error,
            findings_total=o.findings_total,
            findings=[SnapshotFinding(s.finding, s.fingerprint) for s in o.findings],
            scan_gaps=o.scan_gaps if o.status == "ok" else None,
        )
        for o in outcomes
    ]


def _standards_args(adapter: ToolAdapter) -> tuple[str, ...]:
    args = getattr(adapter, "standards_args", None) or ()
    return tuple(a for a in args if isinstance(a, str))


def _with_standards(args: list[str], extra: tuple[str, ...]) -> list[str]:
    """``extra`` inserted immediately before the final ``/src`` argument (else appended)."""
    if args and args[-1] == "/src":
        return [*args[:-1], *extra, "/src"]
    return [*args, *extra]


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _overlaps(a: Path, b: Path) -> bool:
    """Same directory, or one inside the other (either way)."""
    return _inside(a, b) or _inside(b, a)


def _write_standards(
    session: Session,
    store: SnapshotStore,
    project: Project | None,
    snapshot_id: uuid.UUID,
    settings: Settings,
) -> Path | None:
    """This run's standards directory, or None when there is nothing to apply. ValueError
    for an unusable ``standards_tmp_dir``: one inside the snapshot store, or overlapping the
    bundled rules directory (the same, a parent or a child of it).

    The ecosystem filter uses ``snapshot_id`` (the snapshot being scanned)."""
    parent = resolve_standards_tmp_dir(settings).resolve()
    store_root = getattr(store, "root", None)
    if isinstance(store_root, Path) and _inside(parent, store_root.resolve()):
        raise ValueError("standards_tmp_dir overlaps the snapshot store")
    if _overlaps(parent, resolve_rules_dir(settings).resolve()):
        raise ValueError("standards_tmp_dir overlaps the rules directory")
    if project is None:
        return None
    return write_standards_dir(
        session, project, parent, settings=settings, snapshot_id=snapshot_id
    )


def _remove_standards(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except OSError as exc:
        log.warning("tools: standards cleanup failed (%s)", type(exc).__name__)


def _run_all(
    selected: list[ToolAdapter],
    names: list[str],
    settings: Settings,
    src_dir: Path | None,
    rules_dir: Path,
    paths_by_key: dict[str, list[str]],
    standards_dir: Path | None,
    standards_missing: bool,
    started: float,
    clock: Callable[[], float],
    run: Callable[[ContainerSpec, Settings], ContainerResult],
) -> list[tuple[_Outcome, list[ToolFinding] | None]]:
    runs: list[tuple[_Outcome, list[ToolFinding] | None]] = []
    for adapter, tool in zip(selected, names):
        if src_dir is None:
            runs.append((_Outcome(tool, "unavailable", 0, ERR_NO_SNAPSHOT_DIR), None))
            continue
        if clock() - started >= settings.tools_total_budget_seconds:
            runs.append((_Outcome(tool, "failed", 0, ERR_BUDGET), None))
            continue
        masks: list[str] = []
        for p in getattr(adapter, "mask_paths", None) or ():
            if not isinstance(p, str):
                continue
            variants = paths_by_key.get(path_key(p), ())
            for stored in variants:
                if stored not in masks:
                    masks.append(stored)
            # Verified live (Docker Desktop, Windows): a mount over the stored name
            # ".GitLeaksIgnore" does NOT hide it from a lookup of "/src/.gitleaksignore",
            # which still reads the real file. So when the host resolves the declared name
            # to a file (case-insensitive filesystem), the declared name is masked too,
            # whether or not a stored name matches by path_key: the host's case rules can
            # differ from casefold (e.g. dotless i). Never for a name the host does not
            # resolve (a mount over a missing target fails the run).
            if p not in masks and _host_has_file(src_dir, p):
                masks.append(p)
        args = adapter.spec_args(settings)
        extra = _standards_args(adapter)
        mount = standards_dir if extra and standards_dir is not None else None
        if mount is not None:
            args = _with_standards(args, extra)
        spec = ContainerSpec(
            image=adapter.image(settings),
            args=args,
            src_dir=src_dir,
            rules_dir=rules_dir if adapter.uses_rules else None,
            mask_files=masks,
            env=dict(getattr(adapter, "env", None) or {}),
            standards_dir=mount,
        )
        outcome, parsed = _run_one(adapter, settings, spec, run)
        if extra and standards_missing:
            outcome.standards_missing = True
        runs.append((outcome, parsed))
    return runs


def _settle(
    runs: list[tuple[_Outcome, list[ToolFinding] | None]],
    files: _Files,
    ranges: dict[str, list[tuple[int, int]]],
    secret_lines: SecretLines,
    cap: int,
    on_outcome: Callable[[_Outcome], None],
) -> list[_Outcome]:
    """Validate, redact, dedupe and cap every run's findings (no database access)."""
    # Every validated secret finding counts, including ones the cap or dedupe drops later.
    for outcome, parsed in runs:
        for raw in parsed or ():
            if _is_secret(outcome.tool, raw):
                valid = _validate(raw, files)
                if not isinstance(valid, str):
                    _add_lines(secret_lines, raw.path, valid[1], valid[2])

    outcomes: list[_Outcome] = []
    for outcome, parsed in runs:
        if parsed is not None:
            outcome.findings, outcome.findings_total, outcome.unreadable = _collect(
                outcome.tool, parsed, files, ranges, secret_lines, cap,
            )
            outcome.error = _ok_error(outcome)
        outcomes.append(outcome)
        on_outcome(outcome)
    return outcomes


def _store(
    session: Session,
    revision: PullRequestRevision,
    names: list[str],
    runs: list[tuple[_Outcome, list[ToolFinding] | None]],
    files: _Files,
    ranges: dict[str, list[tuple[int, int]]],
    secret_lines: SecretLines,
    settings: Settings,
) -> None:
    outcomes = _settle(
        runs, files, ranges, secret_lines, settings.max_findings_per_tool,
        # Counts and fixed strings only: no repository text, no stderr, no token.
        lambda outcome: log.info(
            "tools: revision %s tool=%s status=%s duration_ms=%d findings_total=%d "
            "findings_stored=%d",
            revision.id, outcome.tool, outcome.status, outcome.duration_ms,
            outcome.findings_total, len(outcome.findings),
        ),
    )
    if not outcomes:
        return
    nested = session.begin_nested()
    try:
        session.execute(
            delete(Finding).where(Finding.revision_id == revision.id, Finding.tool.in_(names))
        )
        session.execute(
            delete(ToolRun).where(ToolRun.revision_id == revision.id, ToolRun.tool.in_(names))
        )
        for o in outcomes:
            session.add(
                ToolRun(
                    organization_id=revision.organization_id,
                    revision_id=revision.id,
                    tool=o.tool,
                    status=o.status,
                    version=None,
                    duration_ms=o.duration_ms,
                    findings_total=o.findings_total,
                    findings_stored=len(o.findings),
                    error=o.error,
                )
            )
            for s in o.findings:
                fd = s.finding
                session.add(
                    Finding(
                        organization_id=revision.organization_id,
                        revision_id=revision.id,
                        tool=o.tool,
                        rule_id=fd.rule_id,
                        severity=fd.severity,
                        confidence=fd.confidence,
                        source="tool_confirmed",
                        title=fd.title,
                        description=fd.description,
                        path=fd.path,
                        start_line=fd.start_line,
                        end_line=fd.end_line,
                        snippet=fd.snippet,
                        why=fd.why,
                        suggested_fix=fd.suggested_fix,
                        in_diff=s.in_diff,
                        fingerprint=s.fingerprint,
                    )
                )
        session.flush()
        nested.commit()
    except BaseException:
        try:
            nested.rollback()
        except Exception:
            log.warning("tools cleanup: rollback failed", exc_info=True)
        raise
