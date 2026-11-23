import hashlib
import uuid

from sqlalchemy.orm import Session

from app.analysis.stack import detect_stack
from app.ingestion.store import SnapshotStore
from app.ingestion.types import RawFile
from app.models import Project, Snapshot, SnapshotFile

IGNORED_DIRS = frozenset(
    {".git", "node_modules", "vendor", ".dart_tool", "build", "dist", "__pycache__"}
)
_BINARY_WINDOW = 8192


def _is_ignored(path: str) -> bool:
    return any(seg in IGNORED_DIRS for seg in path.split("/"))


def _check_duplicates(files: list[RawFile]) -> None:
    seen: set[str] = set()
    for f in files:
        if f.path in seen:
            raise ValueError("duplicate path")
        seen.add(f.path)


def build_snapshot(
    session: Session,
    store: SnapshotStore,
    project: Project,
    source_ref: str,
    files: list[RawFile],
    skipped: list[dict] | None = None,
) -> Snapshot:
    """Store files and create an immutable Snapshot row (flushed, not committed).

    The caller owns commit/rollback. On any failure everything written to the store
    is deleted, the builder's savepoint is rolled back and the original exception
    is re-raised.
    """
    _check_duplicates(files)

    snapshot_id = uuid.uuid4()
    skipped_paths: list[dict] = [dict(s) for s in (skipped or [])]
    contents: dict[str, bytes] = {}  # references to the caller's bytes, not copies
    total_bytes = 0

    nested = session.begin_nested()
    try:
        snapshot = Snapshot(
            id=snapshot_id,
            organization_id=project.organization_id,
            project_id=project.id,
            source_ref=source_ref,
            status="ready",
            stack={},
            file_count=0,
            total_bytes=0,
        )
        session.add(snapshot)
        session.flush()

        for f in files:
            if _is_ignored(f.path):
                continue
            try:
                store.put(snapshot_id, f.path, f.data)
            except ValueError:
                entry = {"path": f.path, "reason": "unsafe_path"}
                if entry not in skipped_paths:
                    skipped_paths.append(entry)
                continue
            contents[f.path] = f.data
            total_bytes += len(f.data)
            session.add(
                SnapshotFile(
                    organization_id=project.organization_id,
                    snapshot_id=snapshot_id,
                    path=f.path,
                    size_bytes=len(f.data),
                    sha256=hashlib.sha256(f.data).hexdigest(),
                    is_binary=b"\x00" in f.data[:_BINARY_WINDOW],
                )
            )

        detected = detect_stack(list(contents), contents.__getitem__)
        snapshot.stack = {**detected, "skipped_paths": skipped_paths}
        snapshot.file_count = len(contents)
        snapshot.total_bytes = total_bytes
        session.flush()
        nested.commit()
    except BaseException:
        try:
            store.delete_snapshot(snapshot_id)
        finally:
            nested.rollback()
        raise
    return snapshot
