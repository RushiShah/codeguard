"""Rule-based regression risk from blast-radius impacts. Pure logic, no I/O."""

from dataclasses import dataclass

from app.config import Settings
from app.review.index.blast import Impact
from app.review.index.changes import ChangedSymbol, FileChange
from app.review.index.languages import language_for

MAX_REASONS = 20
BEST_EFFORT = "call graph is name-matched and best-effort"

_KIND_WORDS = {
    "removed": "removed",
    "signature_changed": "signature-changed",
    "modified": "modified",
    "added": "added",
}


@dataclass(frozen=True)
class Risk:
    level: str
    reasons: list[str]


@dataclass(frozen=True)
class Gaps:
    """Parts of an analysis that could not be checked (counted by the caller).

    Unanalyzed changed code files and renamed code files are derived by ``assess_risk``
    from ``changes`` and ``parsed_paths``.
    """

    base_unavailable: int = 0  # base wanted but not fetchable or not parseable
    base_skipped: int = 0  # base not fetched: max_base_files or rate limit
    pr_files_truncated: bool = False  # revision.patches_truncated


def _n(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def _is_code(path: str | None) -> bool:
    return bool(path) and language_for(path) is not None


def _gap_reasons(
    gaps: Gaps, changes: list[FileChange], parsed_paths: set[str], with_unanalyzed: bool
) -> list[str]:
    out: list[str] = []
    if gaps.base_unavailable:
        files = _n(gaps.base_unavailable, "changed code file", "changed code files")
        out.append(f"base version unavailable for {files}: deleted code can't be detected")
    if gaps.base_skipped:
        files = _n(gaps.base_skipped, "file", "files")
        out.append(f"base check skipped for {files} (limit or rate limit)")
    if with_unanalyzed:
        missing = sum(1 for c in changes if _is_code(c.path) and c.path not in parsed_paths)
        if missing:
            files = _n(missing, "changed code file was", "changed code files were")
            out.append(f"{files} not analyzed (size, limit or parse error)")
    if gaps.pr_files_truncated:
        out.append(
            "PR file list or a patch was truncated: some changes may not have been analyzed"
        )
    renamed = sum(
        1 for c in changes
        if c.status == "renamed" and (_is_code(c.path) or _is_code(c.previous_path))
    )
    if renamed:
        files = _n(renamed, "renamed code file", "renamed code files")
        out.append(f"{files}: importers of the old path are not checked")
    return out


def _is_migration(path: str) -> bool:
    p = path.replace("\\", "/").lower()
    return (
        "/migrations/" in p
        or p.startswith("migrations/")
        or "alembic/versions/" in p
        or "database/migrations/" in p
        or p.endswith(".sql")
    )


def _describe(sym: ChangedSymbol, n: int, extra: str = "") -> str:
    vis = "public " if sym.is_public else ""
    word = _KIND_WORDS.get(sym.change, sym.change)
    callers = f"{n} caller" + ("" if n == 1 else "s")
    tail = f" ({extra})" if extra else ""
    return f"{word} {vis}symbol {sym.qualname} ({sym.path}) has {callers}{tail}"


def _high(imp: Impact, s: Settings) -> bool:
    if imp.ambiguous:
        return False
    sym = imp.symbol
    return (
        sym.change in ("removed", "signature_changed")
        and sym.is_public
        and imp.caller_count >= 1
    ) or imp.caller_count >= s.risk_high_callers


def _medium(imp: Impact, s: Settings) -> bool:
    sym, n = imp.symbol, imp.caller_count
    return (
        (n >= s.risk_medium_callers and not imp.tested)
        or (sym.change == "signature_changed" and sym.is_public)
        or (sym.change == "removed" and n >= 1)
        or (imp.ambiguous and n >= s.risk_medium_callers)
    )


def _finish(level: str, reasons: list[str], has_impacts: bool, gap_reasons: list[str]) -> Risk:
    if len(reasons) > MAX_REASONS:
        extra = len(reasons) - MAX_REASONS
        reasons = reasons[:MAX_REASONS] + [f"... and {extra} more"]
    # Gap reasons go after the cap so a partial analysis always says so.
    reasons = reasons + gap_reasons
    if has_impacts:
        reasons = reasons + [BEST_EFFORT]
    return Risk(level, reasons)


def assess_risk(
    impacts: list[Impact],
    changed: list[ChangedSymbol],
    changes: list[FileChange],
    parsed_paths: set[str],
    settings: Settings,
    gaps: Gaps | None = None,
) -> Risk:
    """Rule-based level. Any completeness gap turns a would-be ``low`` into ``unknown``;
    ``medium`` and ``high`` are positive evidence and keep their level, with the gap
    reasons appended."""
    has_impacts = bool(impacts)
    gaps = gaps or Gaps()
    gap_reasons = _gap_reasons(gaps, changes, parsed_paths, with_unanalyzed=True)

    high = [i for i in impacts if _high(i, settings)]
    if high:
        reasons = [_describe(i.symbol, i.caller_count) for i in high]
        return _finish("high", reasons, has_impacts, gap_reasons)

    medium_reasons = []
    for i in impacts:
        if _medium(i, settings):
            note = "ambiguous name" if i.ambiguous else ("untested" if not i.tested else "")
            medium_reasons.append(_describe(i.symbol, i.caller_count, note))
    seen: set[str] = set()
    for ch in changes:
        for p in (ch.path, ch.previous_path):
            if p and p not in seen and _is_migration(p):
                seen.add(p)
                medium_reasons.append(f"migration file changed ({p})")
    if medium_reasons:
        return _finish("medium", medium_reasons, has_impacts, gap_reasons)

    code_paths = [c.path for c in changes if _is_code(c.path)]
    if code_paths and not any(p in parsed_paths for p in code_paths):
        reasons = [f"code file could not be analyzed ({p})" for p in code_paths]
        # The per-file lines already name every unanalyzed file.
        others = _gap_reasons(gaps, changes, parsed_paths, with_unanalyzed=False)
        return _finish("unknown", reasons, has_impacts, others)

    existing = [c for c in changed if c.change != "added"]
    if not code_paths:
        if gaps.pr_files_truncated:
            reasons = ["no code files among the changes that were analyzed"]
        else:
            reasons = ["no code files changed"]
    elif not changed:
        reasons = [
            "no changed functions or classes detected "
            "(top-level code, constants and imports are not tracked)"
        ]
    elif not existing:
        reasons = [
            "only new functions or classes detected "
            "(top-level code, constants and imports are not tracked)"
        ]
    elif not any(i.caller_count for i in impacts):
        reasons = ["no callers found for changed symbols"]
    else:
        total = sum(1 for i in impacts if i.caller_count)
        if total == 1:
            reasons = ["1 changed symbol has callers, below risk thresholds"]
        else:
            reasons = [f"{total} changed symbols have callers, all below risk thresholds"]
    return _finish("unknown" if gap_reasons else "low", reasons, has_impacts, gap_reasons)
