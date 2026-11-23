import unicodedata

from app.ingestion.errors import UnsafeArchive

_NAME_REPR_MAX = 200


def show(name: str) -> str:
    """Repr-escaped, truncated name that is safe to put in an error message."""
    r = repr(name)
    return r if len(r) <= _NAME_REPR_MAX else r[:_NAME_REPR_MAX] + "..."


def path_key(path: str) -> str:
    """Collision key shared by readers and the snapshot builder (NFC + casefold)."""
    return unicodedata.normalize("NFC", path).casefold()


class PathRegistry:
    """Detects duplicate and colliding archive paths (NFC + casefold key).

    Files and directories (explicit or implied by a file's parents) are tracked
    separately; a file that shares a key with any directory is a clash.
    """

    def __init__(self) -> None:
        self._files: set[str] = set()
        self._dirs: set[str] = set()

    def add(self, path: str, is_dir: bool) -> None:
        key = path_key(path)
        parts = key.split("/")
        self._dirs.update("/".join(parts[:i]) for i in range(1, len(parts) if not is_dir else len(parts) + 1))
        if not is_dir:
            if key in self._files:
                raise UnsafeArchive(f"duplicate entry path: {show(path)}")
            self._files.add(key)

    def check(self) -> None:
        clash = self._files & self._dirs
        if clash:
            raise UnsafeArchive(f"file/directory path clash: {show(sorted(clash)[0])}")
