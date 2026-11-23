import re

_DRIVE = re.compile(r"^[A-Za-z]:")


def safe_path(name: str) -> str | None:
    """Normalize an untrusted name to a POSIX relative path, or None if unsafe."""
    if not name or "\x00" in name:
        return None
    name = name.replace("\\", "/")
    if name.startswith("/") or _DRIVE.match(name):
        return None
    if name.startswith("./"):
        name = name[2:]
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return "/".join(parts)
