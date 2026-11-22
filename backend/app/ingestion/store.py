from pathlib import Path, PurePosixPath
from typing import Protocol
from uuid import UUID
import shutil


class SnapshotStore(Protocol):
    def put(self, snapshot_id: UUID, rel_path: str, data: bytes) -> None: ...

    def get(self, snapshot_id: UUID, rel_path: str) -> bytes: ...

    def delete_snapshot(self, snapshot_id: UUID) -> None: ...


class LocalSnapshotStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    def _snapshot_dir(self, snapshot_id: UUID) -> Path:
        return self.root / str(UUID(str(snapshot_id)))

    def _resolve(self, snapshot_id: UUID, rel_path: str) -> Path:
        if not isinstance(rel_path, str) or not rel_path:
            raise ValueError("empty path")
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
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def get(self, snapshot_id: UUID, rel_path: str) -> bytes:
        return self._resolve(snapshot_id, rel_path).read_bytes()

    def delete_snapshot(self, snapshot_id: UUID) -> None:
        base = self._snapshot_dir(snapshot_id)
        if base.is_symlink():
            base.unlink()
            return
        if base.is_dir() and base.resolve().parent == self.root:
            shutil.rmtree(base)
