"""Detect which symbols a pull request added, modified, removed or re-signed."""

from collections import defaultdict
from dataclasses import dataclass

from app.review.index.types import FileIndex, Symbol


@dataclass
class FileChange:
    path: str
    previous_path: str | None
    status: str
    changed_ranges: list[list[int]]


@dataclass(frozen=True)
class ChangedSymbol:
    qualname: str
    name: str
    kind: str
    path: str
    change: str
    is_public: bool
    start_line: int
    end_line: int


def _changed(s: Symbol, path: str, change: str) -> ChangedSymbol:
    return ChangedSymbol(
        s.qualname, s.name, s.kind, path, change, s.is_public, s.start_line, s.end_line
    )


def _keyed(symbols: list[Symbol]) -> dict[tuple[str, int], Symbol]:
    """Key by (qualname, occurrence index) so duplicate qualnames both survive."""
    seen: dict[str, int] = defaultdict(int)
    out: dict[tuple[str, int], Symbol] = {}
    for s in symbols:
        out[(s.qualname, seen[s.qualname])] = s
        seen[s.qualname] += 1
    return out


def _overlaps(s: Symbol, ranges: list[list[int]]) -> bool:
    return any(r[0] <= s.end_line and s.start_line <= r[1] for r in ranges)


def find_changed_symbols(
    head: dict[str, FileIndex],
    base: dict[str, FileIndex | None],
    changes: list[FileChange],
) -> list[ChangedSymbol]:
    out: list[ChangedSymbol] = []
    for ch in changes:
        base_path = ch.previous_path or ch.path
        base_fi = base.get(base_path)
        if ch.status == "removed":
            if base_fi is not None:
                out.extend(_changed(s, base_path, "removed") for s in base_fi.symbols)
            continue
        head_fi = head.get(ch.path)
        if head_fi is None:
            continue
        if ch.status == "added":
            out.extend(_changed(s, ch.path, "added") for s in head_fi.symbols)
            continue
        # A file that failed to parse has a partial symbol list; comparing it
        # would invent added/removed symbols, so use the overlap fallback.
        if base_fi is None or base_fi.parse_error or head_fi.parse_error:
            out.extend(
                _changed(s, ch.path, "modified")
                for s in head_fi.symbols
                if _overlaps(s, ch.changed_ranges)
            )
            continue
        head_map = _keyed(head_fi.symbols)
        base_map = _keyed(base_fi.symbols)
        for key, s in head_map.items():
            old = base_map.get(key)
            if old is None:
                out.append(_changed(s, ch.path, "added"))
            elif old.signature != s.signature:
                out.append(_changed(s, ch.path, "signature_changed"))
            elif old.body_hash != s.body_hash:
                out.append(_changed(s, ch.path, "modified"))
        for key, s in base_map.items():
            if key not in head_map:
                out.append(_changed(s, base_path, "removed"))
    out.sort(key=lambda c: (c.path, c.start_line, c.qualname))
    return out
