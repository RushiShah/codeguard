import re
from typing import Literal

MAX_PATH_LEN = 1024  # matches SnapshotFile.path String(1024)
MAX_SEGMENT_LEN = 255
_BACKSLASH = chr(92)
_DRIVE = re.compile(r"^[A-Za-z]:")
_FORBIDDEN_CHARS = frozenset(':<>"|?*')  # illegal in Windows file names
_RESERVED = {"CON", "PRN", "AUX", "NUL"}
_RESERVED |= {f"COM{i}" for i in range(0, 10)} | {f"LPT{i}" for i in range(0, 10)}
_RESERVED |= {"CONIN$", "CONOUT$"}
_RESERVED |= {f"{d}{chr(c)}" for d in ("COM", "LPT") for c in (0xB9, 0xB2, 0xB3)}


def _segment_problem(seg: str) -> str | None:
    """Return "unsafe", "unportable" or None for one path segment."""
    if seg in ("", ".", "..") or len(seg) > MAX_SEGMENT_LEN:
        return "unsafe"
    if seg.endswith(".") or seg.endswith(" "):
        return "unportable"
    stem = seg.split(".", 1)[0].rstrip(" ")
    return "unportable" if stem.upper() in _RESERVED else None


def classify_path(name: str) -> tuple[str | None, Literal["ok", "unsafe", "unportable"]]:
    """Classify an untrusted name WITHOUT translating backslashes (they are literal).

    "unsafe": empty, control chars/NUL, absolute, drive letter, empty/./.. segments or
    length overflow -> (None, "unsafe"). "unportable": names that are legal on POSIX but
    not on Windows / case-insensitive hosts (forbidden chars, reserved device names,
    trailing dot/space, a literal backslash) -> (normalized_path, "unportable").
    Unsafe always wins over unportable.
    """
    if not name or any(ord(c) < 0x20 or ord(c) == 0x7F for c in name):
        return None, "unsafe"
    if name.startswith("/") or _DRIVE.match(name):
        return None, "unsafe"
    if name.startswith("./"):
        name = name[2:]
    if len(name) > MAX_PATH_LEN:
        return None, "unsafe"
    problems = {_segment_problem(p) for p in name.split("/")}
    if "unsafe" in problems:
        return None, "unsafe"
    if "unportable" in problems or _BACKSLASH in name or any(c in _FORBIDDEN_CHARS for c in name):
        return name, "unportable"
    return name, "ok"


def safe_path(name: str) -> str | None:
    """Normalize an untrusted name to a POSIX relative path, or None if unsafe.

    Must stay a superset of the rules LocalSnapshotStore enforces, and also
    rejects names that are unsafe on Windows / case-insensitive hosts.
    Backslashes are treated as separators (zip semantics).
    """
    path, status = classify_path(name.replace(_BACKSLASH, "/"))
    return path if status == "ok" else None
