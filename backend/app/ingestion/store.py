import os
from pathlib import Path, PurePosixPath
from typing import Protocol
from uuid import UUID
import shutil

from app.ingestion.paths import classify_path


class SnapshotStore(Protocol):
    def put(self, snapshot_id: UUID, rel_path: str, data: bytes) -> None: ...

    def get(self, snapshot_id: UUID, rel_path: str) -> bytes: ...

    def delete_snapshot(self, snapshot_id: UUID) -> None: ...


_BS = chr(92)
_EXT = _BS * 2 + "?" + _BS


def _fs(path: Path) -> str | Path:
    """Filesystem form of an absolute, resolved path.

    On Windows this is the extended-length form (long-path prefix; UNC-style prefix for
    network shares) so paths beyond MAX_PATH (260) work; elsewhere the path is unchanged.
    """
    if os.name != "nt":
        return path
    text = str(path)
    if text.startswith(_EXT):
        return text
    if text.startswith(_BS * 2):
        return _EXT + "UNC" + _BS + text[2:]
    return _EXT + text


class LocalSnapshotStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    def _snapshot_dir(self, snapshot_id: UUID) -> Path:
        return self.root / str(UUID(str(snapshot_id)))

    def path_for(self, snapshot_id: UUID) -> Path:
        """Resolved directory of an existing snapshot (for read-only bind mounts).

        Raises ValueError for a non-UUID id and FileNotFoundError when the directory is
        missing, is not a directory, or is a symlink/junction (never followed).
        """
        base = self._snapshot_dir(snapshot_id)
        if base.is_symlink() or base.is_junction() or not base.is_dir():
            raise FileNotFoundError(f"snapshot not found: {snapshot_id}")
        resolved = base.resolve()
        if resolved.parent != self.root:
            raise FileNotFoundError(f"snapshot not found: {snapshot_id}")
        return resolved

    def _resolve(self, snapshot_id: UUID, rel_path: str) -> Path:
        if not isinstance(rel_path, str) or not rel_path:
            raise ValueError("empty path")
        if classify_path(rel_path)[1] != "ok":
            raise ValueError(f"invalid path: {rel_path!r}")
        if "\x00" in rel_path or "\\" in rel_path or ":" in rel_path:
            raise ValueError(f"invalid path: {rel_path!r}")
        p = PurePosixPath(rel_path)
        if p.is_absolute() or rel_path.endswith("/"):
            raise ValueError(f"invalid path: {rel_path!r}")
        if any(part in ("..", ".", "") for part in rel_path.split("/")):
            raise ValueError(f"invalid path: {rel_path!r}")
        base = self._snapshot_dir(snapshot_id).resolve()
        target = (base / p).resolve()
        if base not in target.parents:
            raise ValueError(f"path escapes snapshot: {rel_path!r}")
        return target

    def put(self, snapshot_id: UUID, rel_path: str, data: bytes) -> None:
        target = self._resolve(snapshot_id, rel_path)
        os.makedirs(_fs(target.parent), exist_ok=True)
        # Exclusive create: never truncate or overwrite, even through an alias
        # (Windows 8.3 short names, case-insensitive directories).
        with open(_fs(target), "xb") as fh:
            fh.write(data)

    def get(self, snapshot_id: UUID, rel_path: str) -> bytes:
        with open(_fs(self._resolve(snapshot_id, rel_path)), "rb") as fh:
            return fh.read()

    def delete_snapshot(self, snapshot_id: UUID) -> None:
        base = self._snapshot_dir(snapshot_id)
        if base.is_symlink():
            base.unlink()
            return
        if base.is_dir() and base.resolve().parent == self.root:
            shutil.rmtree(_fs(base.resolve()))
