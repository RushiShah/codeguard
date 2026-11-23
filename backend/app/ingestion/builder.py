import hashlib
import logging
import uuid

from sqlalchemy.orm import Session

from app.analysis.stack import detect_stack
from app.ingestion.collisions import path_key
from app.ingestion.store import SnapshotStore
from app.ingestion.types import RawFile
from app.models import Project, Snapshot, SnapshotFile

IGNORED_DIRS = frozenset(
    {".git", "node_modules", "vendor", ".dart_tool", "build", "dist", "__pycache__"}
)
_BINARY_WINDOW = 8192
MAX_SKIPPED_LISTED = 1000  # skipped_paths is capped; skipped_count holds the true total
log = logging.getLogger(__name__)


def _is_ignored(path: str) -> bool:
    return any(seg in IGNORED_DIRS for seg in path.split("/"))


def _check_duplicates(files: list[RawFile]) -> None:
    """Precondition: readers already reject colliding names (NFC + casefold key);
    this cheap re-check is defense in depth and runs before any store write."""
    seen: set[str] = set()
    for f in files:
        key = path_key(f.path)
        if key in seen:
            raise ValueError("duplicate path")
        seen.add(key)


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
            # Deliberately before store path validation: entries under ignored dirs are
            # dropped silently, even when the path is also unsafe.
            if _is_ignored(f.path):
                continue
            try:
                store.put(snapshot_id, f.path, f.data)
            except ValueError:
                entry = {"path": f.path, "reason": "unsafe_path"}
                if entry not in skipped_paths:
                    skipped_paths.append(entry)
                continue
            except FileExistsError:
                # An alias (8.3 short name, case-insensitive dir) of an already stored file.
                skipped_paths.append({"path": f.path, "reason": "path_collision"})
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
        snapshot.stack = {
            **detected,
            "skipped_paths": skipped_paths[:MAX_SKIPPED_LISTED],
            "skipped_count": len(skipped_paths),
        }
        snapshot.file_count = len(contents)
        snapshot.total_bytes = total_bytes
        session.flush()
        nested.commit()
    except BaseException:
        # Cleanup must never mask the original exception.
        try:
            store.delete_snapshot(snapshot_id)
        except Exception:
            log.warning("snapshot cleanup: store delete failed for %s", snapshot_id, exc_info=True)
        try:
            nested.rollback()
        except Exception:
            log.warning("snapshot cleanup: rollback failed for %s", snapshot_id, exc_info=True)
        raise
    return snapshot
