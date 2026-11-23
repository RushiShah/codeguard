"""Blast radius: who calls a changed symbol, by simple-name matching."""

from dataclasses import dataclass

from app.review.index.build import CodeIndex, is_test_path
from app.review.index.changes import ChangedSymbol
from app.review.index.types import Reference

MAX_CALLERS = 50

COMMON_NAMES: frozenset[str] = frozenset(
    {
        "get", "set", "add", "all", "find", "new", "run", "main", "init",
        "constructor", "__init__", "__construct", "__call__", "__str__",
        "__repr__", "toString", "build", "render", "handle", "index",
        "create", "update", "delete", "save", "load", "open", "close",
        "start", "stop",
    }
)  # fmt: skip


@dataclass(frozen=True)
class Caller:
    path: str
    line: int
    caller: str | None
    depth: int
    is_test: bool


@dataclass(frozen=True)
class Impact:
    symbol: ChangedSymbol
    callers: list[Caller]
    caller_count: int
    tested: bool
    ambiguous: bool


def _simple(qualname: str) -> str:
    return qualname.rsplit(".", 1)[-1]


def _impact(index: CodeIndex, sym: ChangedSymbol) -> Impact:
    def usable(ref: Reference) -> bool:
        if is_test_path(ref.path):
            return False
        if sym.change != "removed" and (
            ref.path == sym.path and sym.start_line <= ref.line <= sym.end_line
        ):
            return False
        return True

    visited: set[tuple[str, str | None]] = set()
    found: list[Caller] = []

    def collect(name: str, depth: int) -> list[Caller]:
        new: dict[tuple[str, str | None], Caller] = {}
        for ref in index.references_to(name):
            if not usable(ref):
                continue
            key = (ref.path, ref.caller)
            if key in visited:
                continue
            prev = new.get(key)
            if prev is None or ref.line < prev.line:
                new[key] = Caller(ref.path, ref.line, ref.caller, depth, False)
        visited.update(new)
        return list(new.values())

    depth1 = collect(sym.name, 1)
    found.extend(depth1)
    for c in sorted(depth1, key=lambda c: (c.path, c.line)):
        if c.caller is not None:
            found.extend(collect(_simple(c.caller), 2))

    tested = bool(index.test_references_to(sym.name)) or any(
        c.caller is not None and index.test_references_to(_simple(c.caller)) for c in depth1
    )
    same_named = index.symbols_named(sym.name)
    ambiguous = (
        sym.name in COMMON_NAMES
        or len(same_named) >= 2
        or (sym.change == "removed" and len(same_named) >= 1)
    )
    found.sort(key=lambda c: (c.depth, c.path, c.line))
    return Impact(sym, found[:MAX_CALLERS], len(found), tested, ambiguous)


def blast_radius(index: CodeIndex, changed: list[ChangedSymbol]) -> list[Impact]:
    return [_impact(index, s) for s in changed if s.change != "added"]
