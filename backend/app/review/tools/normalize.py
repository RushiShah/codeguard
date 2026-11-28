"""Pure helpers that turn untrusted tool output into safe, snapshot-relative data."""

from collections.abc import Iterable

from app.review.index.types import clean_text

SEVERITIES = ("critical", "high", "medium", "low", "info")

_MAX_PATH = 1024
_BS = chr(92)
_REDACTED = "***REDACTED***"


def rel_path(raw: object) -> str | None:
    """Map a tool-reported path to a snapshot-relative POSIX path, or None if unsafe."""
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    path = raw.replace(_BS, "/")
    if path == "/src" or path.startswith("/src/"):
        path = path[len("/src") :]
    elif path.startswith("/"):
        return None
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        return None
    parts: list[str] = []
    for seg in path.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            return None
        parts.append(seg)
    if not parts:
        return None
    result = "/".join(parts)
    return result if len(result) <= _MAX_PATH else None


def clamp_lines(start: object, end: object, line_count: object) -> tuple[int, int] | None:
    """Clamp a 1-based inclusive line range into a file of ``line_count`` lines."""
    for v in (start, end, line_count):
        if isinstance(v, bool) or not isinstance(v, int):
            return None
    if start < 1 or start > line_count:  # type: ignore[operator]
        return None
    return (start, min(max(end, start), line_count))  # type: ignore[type-var,arg-type]


def bounded(value: object, limit: int) -> str:
    """``clean_text(str(value), limit)``; None becomes an empty string."""
    if value is None:
        return ""
    return clean_text(str(value), limit)


def redact(text: str, secrets: Iterable[str]) -> str:
    """Replace every non-empty secret (longest first) with a redaction marker."""
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, _REDACTED)
    return text


def line_slice(data: bytes, start: int, end: int, max_chars: int = 2000) -> str:
    """Lines ``start..end`` (1-based, inclusive) of ``data``, decoded, cleaned, truncated."""
    if start < 1 or end < start:
        return ""
    pos = 0
    for _ in range(start - 1):
        i = data.find(b"\n", pos)
        if i < 0:
            return ""
        pos = i + 1
    if pos >= len(data) and start > 1:
        return ""
    stop = len(data)
    cur = pos
    for _ in range(end - start + 1):
        i = data.find(b"\n", cur)
        if i < 0:
            stop = len(data)
            break
        stop = i
        cur = i + 1
    chunk = data[pos : min(stop, pos + max(max_chars, 0) * 4 + 4)]
    text = chunk.decode("utf-8", errors="replace").replace("\r\n", "\n").rstrip("\r")
    return clean_text(text, max_chars)


def norm_severity(value: object, default: str) -> str:
    """Lower-case a severity; fall back to ``default`` (which must be valid) if unknown."""
    if default not in SEVERITIES:
        raise ValueError(f"invalid default severity: {default!r}")
    if isinstance(value, str):
        v = value.strip().lower()
        if v in SEVERITIES:
            return v
    return default
