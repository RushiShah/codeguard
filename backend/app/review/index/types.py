"""Shared value types for the code index."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Symbol:
    """A function, method or class definition.

    ``kind`` is function|method|class. Lines are 1-based inclusive.
    ``qualname`` nests with dots (``Class.method``). ``body_hash`` is the
    sha256 hex of the whitespace-collapsed symbol source text.
    """

    name: str
    qualname: str
    kind: str
    path: str
    start_line: int
    end_line: int
    signature: str
    body_hash: str
    is_public: bool


@dataclass(frozen=True)
class Reference:
    """A call, import or extends edge to a target's simple name.

    ``kind`` is call|import|extends. ``caller`` is the enclosing symbol
    qualname, or None at module level.
    """

    name: str
    line: int
    caller: str | None
    kind: str
    path: str


@dataclass
class FileIndex:
    path: str
    language: str
    symbols: list[Symbol]
    references: list[Reference]
    parse_error: bool


def clean_text(value: str, limit: int) -> str:
    """Drop NUL and lone surrogates (unstorable in Postgres), then truncate."""
    kept = "".join(c for c in value if c != "\x00" and not 0xD800 <= ord(c) <= 0xDFFF)
    return kept[:limit]
