import re

MAX_PATH_LEN = 4096
MAX_SEGMENT_LEN = 255
_BACKSLASH = chr(92)
_DRIVE = re.compile(r"^[A-Za-z]:")
_FORBIDDEN_CHARS = frozenset(':<>"|?*')  # illegal in Windows file names
_RESERVED = {"CON", "PRN", "AUX", "NUL"}
_RESERVED |= {f"COM{i}" for i in range(0, 10)} | {f"LPT{i}" for i in range(0, 10)}
_RESERVED |= {"CONIN$", "CONOUT$"}
_RESERVED |= {f"{d}{chr(c)}" for d in ("COM", "LPT") for c in (0xB9, 0xB2, 0xB3)}


def _bad_segment(seg: str) -> bool:
    if seg in ("", ".", ".."):
        return True
    if len(seg) > MAX_SEGMENT_LEN:
        return True
    if seg.endswith(".") or seg.endswith(" "):
        return True
    stem = seg.split(".", 1)[0].rstrip(" ")
    return stem.upper() in _RESERVED


def safe_path(name: str) -> str | None:
    """Normalize an untrusted name to a POSIX relative path, or None if unsafe.

    Must stay a superset of the rules LocalSnapshotStore enforces, and also
    rejects names that are unsafe on Windows / case-insensitive hosts.
    """
    if not name or any(c in _FORBIDDEN_CHARS for c in name):
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in name):
        return None
    name = name.replace(_BACKSLASH, "/")
    if name.startswith("/") or _DRIVE.match(name):
        return None
    if name.startswith("./"):
        name = name[2:]
    if len(name) > MAX_PATH_LEN:
        return None
    parts = name.split("/")
    if any(_bad_segment(p) for p in parts):
        return None
    return "/".join(parts)
