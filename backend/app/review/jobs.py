"""Postgres-backed job queue. Callers own the commit; these functions only flush.

Payloads must hold ids only (never secrets) and are never logged.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Job, Scan
from app.org import get_or_create_default_org

MAX_PAYLOAD_BYTES = 64 * 1024
MAX_ERROR_CHARS = 2000
DEDUPE_INDEX = "uq_jobs_active_kind_dedupe_key"
# Kinds whose stale running jobs are failed ("interrupted") instead of re-claimed: their
# side effects outside the database cannot be rolled back, so they never run twice unasked
# (a post to GitHub; a paid AI call whose usage row a lost lease would roll back).
NO_RECLAIM_KINDS = frozenset({"post_review", "suggest_standards", "scan_report"})
INTERRUPTED = "interrupted"
# Job kinds of a codebase scan: when one ends failed, its scan (payload scan_id) is failed
# too, so a scan is never left queued/running with no job to finish it.
SCAN_KINDS = frozenset({"scan_tools", "scan_report"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_dedupe_violation(exc: IntegrityError) -> bool:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None) == DEDUPE_INDEX


def enqueue(
    session: Session,
    kind: str,
    dedupe_key: str,
    payload: dict,
    *,
    run_after: datetime | None = None,
) -> Job | None:
    """Insert a queued job; return None if an active job with the same (kind, dedupe_key) exists."""
    if len(json.dumps(payload).encode()) > MAX_PAYLOAD_BYTES:
        raise ValueError("job payload exceeds 64 KB")
    org = get_or_create_default_org(session)
    job = Job(
        organization_id=org.id,
        kind=kind,
        dedupe_key=dedupe_key,
        payload=payload,
        status="queued",
        attempts=0,
        run_after=run_after or _utcnow(),
    )
    try:
        with session.begin_nested():
            session.add(job)
    except IntegrityError as exc:
        if _is_dedupe_violation(exc):
            return None
        raise
    return job


def _fail_scan(session: Session, job: Job, error: str, now: datetime) -> None:
    """A stale scan job just failed in ``claim_next``: fail its unfinished scan with the
    same fixed error.

    Lock order here is job, then scan; the worker locks scan, then job. In a narrow
    lease-expiry race the two can deadlock: Postgres aborts one side, and either outcome
    leaves a consistent state (scan failed, or job retried).
    """
    try:
        sid = uuid.UUID(str((job.payload or {}).get("scan_id")))
    except ValueError:
        return
    scan = session.get(Scan, sid, with_for_update=True)
    if scan is not None and scan.status in ("queued", "running"):
        scan.status = "failed"
        scan.error = error[:255]
        scan.finished_at = now
        session.flush()


def claim_next(
    session: Session, *, now: datetime | None = None, lock_timeout_s: int = 900
) -> Job | None:
    now = now or _utcnow()
    stale_before = now - timedelta(seconds=lock_timeout_s)
    while True:
        job = session.scalars(
            select(Job)
            .where(
                or_(
                    and_(Job.status == "queued", Job.run_after <= now),
                    and_(Job.status == "running", Job.locked_at < stale_before),
                )
            )
            .order_by(Job.run_after)
            .with_for_update(skip_locked=True)
            .limit(1)
        ).first()
        if job is None:
            return None
        if job.status == "running" and job.attempts >= job.max_attempts:
            job.status = "failed"
            job.last_error = "lock timeout, attempts exhausted"
            job.locked_at = None
            session.flush()
            if job.kind in SCAN_KINDS:
                _fail_scan(session, job, job.last_error, now)
            continue
        if job.status == "running" and job.kind in NO_RECLAIM_KINDS:
            # The worker died mid-job (killed, crashed, slept past the lease). It may have
            # written to GitHub without recording it; a re-run would post again, unasked.
            job.status = "failed"
            job.last_error = INTERRUPTED
            job.locked_at = None
            session.flush()
            if job.kind in SCAN_KINDS:
                _fail_scan(session, job, INTERRUPTED, now)
            continue
        job.status = "running"
        job.attempts += 1
        job.locked_at = now
        session.flush()
        return job


def complete(session: Session, job: Job) -> None:
    job.status = "done"
    job.locked_at = None
    session.flush()


def fail(session: Session, job: Job, error: str, *, retry_in_s: int | None = None) -> None:
    job.last_error = error[:MAX_ERROR_CHARS]
    job.locked_at = None
    if job.attempts < job.max_attempts:
        job.status = "queued"
        job.run_after = _utcnow() + timedelta(seconds=retry_in_s or 0)
    else:
        job.status = "failed"
    session.flush()
