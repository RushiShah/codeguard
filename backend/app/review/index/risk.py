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


def _finish(level: str, reasons: list[str], has_impacts: bool) -> Risk:
    if len(reasons) > MAX_REASONS:
        extra = len(reasons) - MAX_REASONS
        reasons = reasons[:MAX_REASONS] + [f"... and {extra} more"]
    if has_impacts:
        reasons = reasons + [BEST_EFFORT]
    return Risk(level, reasons)


def assess_risk(
    impacts: list[Impact],
    changed: list[ChangedSymbol],
    changes: list[FileChange],
    parsed_paths: set[str],
    settings: Settings,
) -> Risk:
    has_impacts = bool(impacts)

    high = [i for i in impacts if _high(i, settings)]
    if high:
        return _finish("high", [_describe(i.symbol, i.caller_count) for i in high], has_impacts)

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
        return _finish("medium", medium_reasons, has_impacts)

    code_paths = [c.path for c in changes if language_for(c.path) is not None]
    if code_paths and not any(p in parsed_paths for p in code_paths):
        reasons = [f"code file could not be analyzed ({p})" for p in code_paths]
        return _finish("unknown", reasons, has_impacts)

    if not code_paths:
        reasons = ["no code files changed"]
    elif not any(i.caller_count for i in impacts):
        reasons = ["no callers found for changed symbols"]
    else:
        total = sum(1 for i in impacts if i.caller_count)
        reasons = [f"{total} changed symbols have callers, all below risk thresholds"]
    return _finish("low", reasons, has_impacts)
