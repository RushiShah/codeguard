"""Analyze one ingested pull request revision: changed symbols, blast radius and risk.

``analyze_revision`` flushes but never commits (the caller owns the transaction). It runs
inside one savepoint that replaces any previous RevisionAnalysis row for the revision, so a
failure leaves the previous row (or no row) untouched and the exception propagates for the
job to retry. Base-file fetch problems are not failures: a per-file GitHub error makes that
file's base unavailable (changed symbols fall back to diff ranges) and a rate limit stops
further base fetching. Both are completeness gaps: they are counted in ``stats`` and passed
to ``assess_risk``, which then never reports ``low``. An authentication error is not per-file and propagates. Every string stored is free of NUL and lone surrogates.
"""
import logging
import time
from dataclasses import asdict

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingestion.errors import IngestError
from app.ingestion.github_source import GitHubAuthError, GitHubRateLimited
from app.ingestion.store import SnapshotStore
from app.models import (
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    RevisionAnalysis,
    SnapshotFile,
)
from app.review.github_api import GitHubApi
from app.review.index.blast import blast_radius
from app.review.index.build import build_index
from app.review.index.changes import FileChange, find_changed_symbols
from app.review.index.extract import extract_file
from app.review.index.languages import language_for
from app.review.index.risk import Gaps, assess_risk
from app.review.index.types import FileIndex, clean_text

log = logging.getLogger(__name__)

MAX_STORED_SYMBOLS = 500
MAX_STORED_IMPACTS = 200


def _clean(value: object) -> object:
    """Recursively make a JSON-ready value storable: no NUL, no lone surrogates."""
    if isinstance(value, str):
        return clean_text(value, len(value))
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def _fetch_base(
    api: GitHubApi,
    repo: str,
    base_sha: str,
    changes: list[FileChange],
    settings: Settings,
) -> tuple[dict[str, FileIndex | None], int, int]:
    """Fetch and parse base versions of changed code files; (base, fetched, skipped)."""
    wanted: list[str] = []
    for ch in sorted(changes, key=lambda c: c.path):
        base_path = ch.previous_path or ch.path
        if ch.status != "added" and language_for(base_path) is not None:
            if base_path not in wanted:
                wanted.append(base_path)

    limit = max(settings.max_base_files, 0)
    todo, skipped = wanted[:limit], max(len(wanted) - limit, 0)
    base: dict[str, FileIndex | None] = {}
    fetched = 0
    for i, path in enumerate(todo):
        try:
            data = api.get_file(repo, path, base_sha, settings.max_index_file_bytes)
        except GitHubRateLimited:
            skipped += len(todo) - i
            break
        except GitHubAuthError:
            # Not per-file: every base would be missing and the verdict silently wrong.
            raise
        except (IngestError, ValueError):
            # Per-file failure (not found, unavailable, unfetchable path): base unavailable.
            base[path] = None
            continue
        if data is None:
            base[path] = None
            continue
        fetched += 1
        try:
            base[path] = extract_file(path, data)
        except Exception:  # mirrors build_index: an extractor crash is an unparsed file
            log.warning("analyze: base extract failed", exc_info=True)
            base[path] = None
    return base, fetched, skipped


def analyze_revision(
    session: Session,
    store: SnapshotStore,
    revision: PullRequestRevision,
    api: GitHubApi,
    settings: Settings,
) -> None:
    # Lock the row so concurrent/duplicate runs serialize.
    session.refresh(revision, with_for_update=True)
    if revision.status != "ready" or revision.snapshot_id is None:
        return
    snapshot_id = revision.snapshot_id
    pr = session.get(PullRequest, revision.pull_request_id)
    project = session.get(Project, pr.project_id)
    repo = project.github_repo

    started = time.monotonic()
    nested = session.begin_nested()
    try:
        files = [
            (path, size, is_binary)
            for path, size, is_binary in session.execute(
                select(SnapshotFile.path, SnapshotFile.size_bytes, SnapshotFile.is_binary)
                .where(SnapshotFile.snapshot_id == snapshot_id)
            )
        ]

        pr_files = session.scalars(
            select(PullRequestFile)
            .where(PullRequestFile.revision_id == revision.id)
            .order_by(PullRequestFile.path)
        ).all()
        changes = [
            FileChange(
                f.path, f.previous_path, f.status, [list(r) for r in (f.changed_ranges or [])]
            )
            for f in pr_files
        ]

        bytes_read = 0

        def read(path: str) -> bytes:
            nonlocal bytes_read
            data = store.get(snapshot_id, path)
            bytes_read += len(data)
            return data

        head_paths = {c.path for c in changes if c.status != "removed"}
        index = build_index(read, files, settings, priority=head_paths)

        base, fetched, skipped = _fetch_base(api, repo, revision.base_sha, changes, settings)
        changed = find_changed_symbols(index.files, base, changes)
        impacts = blast_radius(index, changed)
        parsed_paths = {
            c.path
            for c in changes
            if (fi := index.files.get(c.path)) is not None and not fi.parse_error
        }
        # A deleted file is fully analyzed when its base parsed: its symbols come from base.
        parsed_paths |= {
            c.path
            for c in changes
            if c.status == "removed"
            and (bfi := base.get(c.previous_path or c.path)) is not None
            and not bfi.parse_error
        }
        unavailable = sum(1 for bfi in base.values() if bfi is None or bfi.parse_error)
        truncated = bool(revision.patches_truncated)
        gaps = Gaps(
            base_unavailable=unavailable, base_skipped=skipped, pr_files_truncated=truncated
        )
        risk = assess_risk(impacts, changed, changes, parsed_paths, settings, gaps=gaps)

        stats: dict = asdict(index.stats)
        stats.update(
            base_files_fetched=fetched,
            base_files_skipped=skipped,
            base_files_unavailable=unavailable,
            pr_files_truncated=truncated,
            changed_symbols_total=len(changed),
            impacts_total=len(impacts),
        )
        if len(changed) > MAX_STORED_SYMBOLS:
            stats["changed_symbols_truncated"] = len(changed) - MAX_STORED_SYMBOLS
        if len(impacts) > MAX_STORED_IMPACTS:
            stats["impacts_truncated"] = len(impacts) - MAX_STORED_IMPACTS

        session.execute(
            delete(RevisionAnalysis).where(RevisionAnalysis.revision_id == revision.id)
        )
        session.add(
            RevisionAnalysis(
                organization_id=revision.organization_id,
                revision_id=revision.id,
                status="ready",
                error=None,
                risk_level=risk.level,
                risk_reasons=_clean(list(risk.reasons)),
                changed_symbols=_clean([asdict(c) for c in changed[:MAX_STORED_SYMBOLS]]),
                impacts=_clean([asdict(i) for i in impacts[:MAX_STORED_IMPACTS]]),
                stats=_clean(stats),
            )
        )
        session.flush()
        nested.commit()
        # Counts and ids only: no repository text, no token.
        log.info(
            "analyze: revision %s done duration=%.2fs files_indexed=%d bytes_read=%d "
            "base_files_fetched=%d",
            revision.id, time.monotonic() - started, index.stats.files_indexed, bytes_read,
            fetched,
        )
    except BaseException:
        try:
            nested.rollback()
        except Exception:
            log.warning("analyze cleanup: rollback failed", exc_info=True)
        raise
