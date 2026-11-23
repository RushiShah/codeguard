"""Ingest one pull request revision: changed files plus a head-commit snapshot.

``ingest_revision`` flushes but never commits (the caller owns the transaction). Everything
runs inside one savepoint, so a failure leaves no PullRequestFile or Snapshot rows and no
store files. Source/GitHub failures (IngestError) mark the revision ``failed`` with a fixed
category message (never exception text, response bodies or the token). Any other exception
propagates after the savepoint rolled back, which also restores the revision's previous
status (the transient ``ingesting`` flip is never persisted on its own).
"""
import logging
from collections.abc import Callable

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingestion.builder import build_snapshot
from app.ingestion.errors import (
    IngestError,
    InvalidArchive,
    UnsafeArchive,
    ZipTooLarge,
    ZipTooManyEntries,
)
from app.ingestion.github_source import (
    FetchResult,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
)
from app.ingestion.store import SnapshotStore
from app.models import (
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    SnapshotFile,
)
from app.review.diff import parse_patch
from app.review.github_api import GitHubApi

log = logging.getLogger(__name__)

_MAX_PATH = 1024
_MAX_STATUS = 16
_NUL = chr(0)
_TRANSIENT = (GitHubRateLimited, GitHubUnavailable)
_CATEGORIES: list[tuple[type[IngestError], str]] = [
    (GitHubAuthError, "github: authentication failed"),
    (GitHubNotFound, "github: not found"),
    (GitHubRateLimited, "github: rate limited"),
    (GitHubUnavailable, "github: unavailable"),
    (UnsafeArchive, "archive: unsafe path"),
    (ZipTooLarge, "archive: too large"),
    (ZipTooManyEntries, "archive: too large"),
    (InvalidArchive, "archive: invalid"),
]


class _Superseded(IngestError):
    """The PR head moved after this revision was queued."""


def _category(exc: IngestError) -> str:
    if isinstance(exc, _Superseded):
        return "superseded: head moved"
    for cls, message in _CATEGORIES:
        if isinstance(exc, cls):
            return message
    return "ingest: failed"


def _line_count(data: bytes) -> int:
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def ingest_revision(
    session: Session,
    store: SnapshotStore,
    revision: PullRequestRevision,
    api: GitHubApi,
    fetcher: Callable[[str, str | None, str], FetchResult],
    token: str,
    settings: Settings,
) -> None:
    pr = session.get(PullRequest, revision.pull_request_id)
    project = session.get(Project, pr.project_id)
    repo = project.github_repo
    snapshot_id = None

    # Lock the row so concurrent/duplicate runs serialize; a ready revision is final.
    session.refresh(revision, with_for_update=True)
    if revision.status == "ready":
        return

    nested = session.begin_nested()
    try:
        revision.status = "ingesting"
        session.flush()
        session.execute(
            delete(PullRequestFile).where(PullRequestFile.revision_id == revision.id)
        )

        changed, list_truncated = api.list_pull_files(repo, pr.number, settings.max_pr_files)
        truncated = bool(list_truncated) or len(changed) > settings.max_pr_files
        changed = changed[: settings.max_pr_files]

        # list_pull_files reflects the PR's current head; the snapshot is pinned to this
        # revision. If the head moved, the two would not match, so give up on this revision.
        if api.get_pull(repo, pr.number).head_sha != revision.head_sha:
            raise _Superseded()

        result = fetcher(repo, revision.head_sha, token)
        snapshot = build_snapshot(
            session, store, project, f"pr:{pr.number}@{revision.head_sha[:12]}",
            result.files, skipped=result.skipped,
        )
        snapshot_id = snapshot.id

        stored = {
            path: (size, is_binary)
            for path, size, is_binary in session.execute(
                select(SnapshotFile.path, SnapshotFile.size_bytes, SnapshotFile.is_binary)
                .where(SnapshotFile.snapshot_id == snapshot_id)
            )
        }

        def whole_file(path: str, status: str) -> list[list[int]]:
            info = stored.get(path)
            if status == "removed" or info is None:
                return []
            size, is_binary = info
            if is_binary or size > settings.max_zip_bytes:
                return []
            count = _line_count(store.get(snapshot_id, path))
            return [list(r) for r in parse_patch(None, count)]

        seen: set[str] = set()
        total = 0
        for cf in changed:
            if (
                len(cf.path) > _MAX_PATH
                or (cf.previous_path and len(cf.previous_path) > _MAX_PATH)
                or _NUL in cf.path
                or (cf.previous_path and _NUL in cf.previous_path)
                or len(cf.status) > _MAX_STATUS
                or _NUL in cf.status
            ):
                truncated = True
                continue
            if cf.path in seen:
                truncated = True
                continue
            seen.add(cf.path)

            patch = cf.patch
            if patch is not None:
                try:
                    too_big = len(patch.encode("utf-8")) > settings.max_patch_bytes
                except UnicodeEncodeError:  # lone surrogate: cannot be stored
                    too_big = True
                if too_big or _NUL in patch:
                    patch = None
                    truncated = True
            available = patch is not None
            if available:
                ranges = [list(r) for r in parse_patch(patch)]
            else:
                ranges = whole_file(cf.path, cf.status)
            session.add(
                PullRequestFile(
                    organization_id=revision.organization_id,
                    revision_id=revision.id,
                    path=cf.path,
                    previous_path=cf.previous_path,
                    status=cf.status,
                    additions=cf.additions,
                    deletions=cf.deletions,
                    patch=patch,
                    patch_available=available,
                    changed_ranges=ranges,
                )
            )
            total += 1

        revision.snapshot_id = snapshot_id
        revision.files_total = total
        revision.patches_truncated = truncated
        revision.status = "ready"
        revision.error = None
        session.flush()
        nested.commit()
    except BaseException as exc:
        # The builder cleans up after its own failures; this covers failures after it.
        if snapshot_id is not None:
            try:
                store.delete_snapshot(snapshot_id)
            except Exception:
                log.warning("ingest cleanup: store delete failed for %s", snapshot_id, exc_info=True)
        try:
            nested.rollback()
        except Exception:
            log.warning("ingest cleanup: rollback failed", exc_info=True)
        # Transient errors propagate (job retry); revision is back at its prior status.
        if not isinstance(exc, IngestError) or isinstance(exc, _TRANSIENT):
            raise
        revision.status = "failed"
        revision.error = _category(exc)
        revision.snapshot_id = None
        session.flush()
