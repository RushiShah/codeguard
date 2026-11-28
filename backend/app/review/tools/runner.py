"""Run the deterministic analysis tools for one pull request revision and store findings.

``run_tools`` flushes but never commits (the caller owns the transaction). Everything it
needs from the database is loaded first; the (long) container runs hold no row lock; the
results are then written in one savepoint that replaces this revision's ``ToolRun`` and
``Finding`` rows for the tools that were run, leaving other tools' rows alone. An
unexpected exception propagates after the savepoint is rolled back (job retry).

Tool output is untrusted: findings are kept only for non-binary files of the revision's
snapshot, with lines clamped into the file, and every stored string is cleaned and
truncated. Only fixed error strings are stored, never stderr or exception text. Secret
findings keep the adapter's redacted snippet and are never re-sliced from the snapshot.
"""

import hashlib
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingestion.store import SnapshotStore
from app.models import Finding, PullRequestFile, PullRequestRevision, SnapshotFile, ToolRun
from app.review.tools import gitleaks, ruff, semgrep
from app.review.tools.normalize import (
    SEVERITIES,
    bounded,
    clamp_lines,
    line_slice,
    norm_severity,
)
from app.review.tools.sandbox import resolve_rules_dir, run_container
from app.review.tools.types import ContainerResult, ContainerSpec, ToolAdapter, ToolFinding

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
        out.append((start, end))
    return out


def _fingerprint(tool: str, rule_id: str, path: str, start: int, snippet: str) -> str:
    key = f"{tool}|{rule_id}|{path}|{start}|{snippet}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class _Files:
    """Reads snapshot files for validation, with a small cache; None when unusable."""

    def __init__(self, store: SnapshotStore, snapshot_id, text_paths: set[str]) -> None:
        self._store = store
        self._snapshot_id = snapshot_id
        self._text_paths = text_paths
        self._cache: dict[str, bytes | None] = {}

    def get(self, path: object) -> bytes | None:
        if not isinstance(path, str) or path not in self._text_paths:
            return None
        if path in self._cache:
            return self._cache[path]
        try:
            data = self._store.get(self._snapshot_id, path)
        except (OSError, ValueError):
            data = None
        if len(self._cache) >= _FILE_CACHE:
            self._cache.clear()
        self._cache[path] = data
        return data


def _normalize(
    tool: str,
    raw: ToolFinding,
    files: _Files,
    ranges: dict[str, list[tuple[int, int]]],
) -> _Stored | None:
    data = files.get(raw.path)
    if data is None:
        return None
    lines = clamp_lines(raw.start_line, raw.end_line, _line_count(data))
    if lines is None:
        return None
    start, end = lines

    snippet = raw.snippet if isinstance(raw.snippet, str) else ""
    secret = tool in SECRET_TOOLS or raw.tool in SECRET_TOOLS
    if not snippet and not secret:
        snippet = line_slice(data, start, end, _SNIPPET_MAX)
    snippet = bounded(snippet, _SNIPPET_MAX)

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
    cap: int,
) -> tuple[list[_Stored], int]:
    """Validated, deduplicated findings sorted for the cap; (kept, total before cap)."""
    seen: dict[str, _Stored] = {}
    for raw in parsed:
        stored = _normalize(tool, raw, files, ranges)
        if stored is not None and stored.fingerprint not in seen:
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
    return ordered[: max(cap, 0)], len(ordered)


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
    files: _Files,
    ranges: dict[str, list[tuple[int, int]]],
) -> _Outcome:
    tool = bounded(adapter.name, _TOOL_MAX)
    result = run(spec, settings)
    duration = max(int(result.duration_ms or 0), 0)

    def failed(status: str, error: str) -> _Outcome:
        return _Outcome(tool, status, duration, bounded(error, _ERROR_MAX))

    if result.status == "timeout":
        return failed("timeout", ERR_TIMEOUT)
    if result.status == "output_too_large":
        return failed("output_too_large", ERR_TOO_LARGE)
    if result.status == "unavailable":
        return failed("unavailable", _unavailable_error(spec.image))
    if result.status != "ok":
        return failed("failed", ERR_FAILED)
    if result.exit_code not in adapter.ok_exit_codes:
        return failed("failed", f"tool exited with code {result.exit_code}")
    try:
        parsed = adapter.parse(result.stdout)
    except (ValueError, RecursionError):
        return failed("failed", ERR_UNPARSEABLE)
    kept, total = _collect(tool, parsed, files, ranges, settings.max_findings_per_tool)
    return _Outcome(tool, "ok", duration, None, kept, total)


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

    # Load everything first: no lock is held across the container runs.
    snapshot_files = session.execute(
        select(SnapshotFile.path, SnapshotFile.is_binary).where(
            SnapshotFile.snapshot_id == snapshot_id
        )
    ).all()
    all_paths = {path for path, _ in snapshot_files}
    text_paths = {path for path, is_binary in snapshot_files if not is_binary}
    ranges: dict[str, list[tuple[int, int]]] = {}
    for path, changed in session.execute(
        select(PullRequestFile.path, PullRequestFile.changed_ranges).where(
            PullRequestFile.revision_id == revision.id
        )
    ):
        ranges[path] = _ranges(changed)
    files = _Files(store, snapshot_id, text_paths)

    src_dir: Path | None
    try:
        src_dir = store.path_for(snapshot_id)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        src_dir = None
    rules_dir = resolve_rules_dir(settings)

    outcomes: list[_Outcome] = []
    for adapter in selected:
        tool = bounded(adapter.name, _TOOL_MAX)
        if src_dir is None:
            outcome = _Outcome(tool, "unavailable", 0, ERR_NO_SNAPSHOT_DIR)
        elif clock() - started >= settings.tools_total_budget_seconds:
            outcome = _Outcome(tool, "failed", 0, ERR_BUDGET)
        else:
            masks: list[str] = []
            for p in getattr(adapter, "mask_paths", ()):
                if p in all_paths and p not in masks:
                    masks.append(p)
            spec = ContainerSpec(
                image=adapter.image(settings),
                args=adapter.spec_args(settings),
                src_dir=src_dir,
                rules_dir=rules_dir if adapter.uses_rules else None,
                mask_files=masks,
                env=dict(getattr(adapter, "env", {})),
            )
            outcome = _run_one(adapter, settings, spec, run, files, ranges)
        outcomes.append(outcome)
        # Counts and fixed strings only: no repository text, no stderr, no token.
        log.info(
            "tools: revision %s tool=%s status=%s duration_ms=%d findings_total=%d "
            "findings_stored=%d",
            revision.id, outcome.tool, outcome.status, outcome.duration_ms,
            outcome.findings_total, len(outcome.findings),
        )

    if not outcomes:
        return
    names = [o.tool for o in outcomes]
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
