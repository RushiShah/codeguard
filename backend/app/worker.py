"""Review worker: schedules project polls and runs queued jobs (``python -m app.worker``).

Job lifecycle (``run_one``): claim in one short committed transaction (so other workers see
the job running), run the handler in a fresh transaction, then complete or record the failure.
A slow worker can lose its lease (``claim_next`` re-claims stale ``running`` jobs), so before
completing or failing we re-lock the row and only act if it is still ``running`` with the
``locked_at``/``attempts`` we claimed it with; otherwise the handler's work is rolled back
and the job is left alone.

Logs are one line per job (kind, id, outcome). Error text stored on a job is a fixed
category string or the exception class name, never exception text, tracebacks or the token.
"""
import logging
import re
import signal
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import get_sessionmaker
from app.ingestion.errors import IngestError
from app.ingestion.github_source import (
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
    fetch_repo,
)
from app.ingestion.store import LocalSnapshotStore, SnapshotStore
from app.models import Job, Project, PullRequest, PullRequestRevision, Scan
from app.review.analyze import analyze_revision
from app.review.github_api import (
    GitHubApi,
    GitHubPermissionDenied,
    GitHubRejected,
)
from app.review.ingest import ingest_revision
from app.review.jobs import SCAN_KINDS, claim_next, complete, enqueue, fail
from app.review.poller import poll_project
from app.review.post.poster import REFUSAL_MESSAGES, PostRefused, post_review
from app.review.reviewer import missing_review_inputs, review_revision
from app.review.tools.runner import run_tools
from app.scan.ai import run_scan_ai
from app.scan.tools_stage import run_scan_tools
from app.standards.suggest import SuggestFailed, suggest_standards

log = logging.getLogger(__name__)

POLL_SLEEP_S = 5
MAX_BACKOFF_S = 900
# A running job whose lease is older than this is re-claimed by claim_next. The run_tools
# job holds its lease (and an idle read transaction) while the containers run: at most
# TOOLS_TOTAL_BUDGET_SECONDS until the last tool starts, plus that tool's
# TOOL_TIMEOUT_SECONDS and the sandbox's bounded teardown (about 100 s); the defaults
# (600 + 180 + 100) stay below this. _preflight refuses to start the worker otherwise.
JOB_LEASE_S = 900
# The sandbox's worst-case teardown after a tool's own timeout (see sandbox._cleanup).
_TEARDOWN_S = 100
# The review job's AI call holds the lease too: at most AI_TIMEOUT_SECONDS per attempt,
# AI_MAX_RETRIES + 1 attempts, plus this margin for the context and the database work.
_AI_MARGIN_S = 60
# The first review job waits this long after ingest (the analysis and tools jobs usually
# finish first); while inputs are missing it re-queues itself every REVIEW_RECHECK_S
# until REVIEW_WAIT_SECONDS after started_at.
REVIEW_FIRST_DELAY_S = 20
REVIEW_RECHECK_S = 30


class _TokenNotConfigured(Exception):
    pass


class _UnknownKind(Exception):
    pass


class _BadPayload(Exception):
    pass


@dataclass(frozen=True)
class _JobFailed:
    """A handler's final, recorded failure: the handler's writes (e.g. an ``llm_usage``
    row) are committed with the job marked ``failed`` with this fixed ``error``, no retry."""

    error: str


@dataclass(frozen=True)
class _Claim:
    id: uuid.UUID
    kind: str
    payload: dict
    locked_at: datetime
    attempts: int


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _preflight(settings: Settings) -> int:
    if not (settings.github_token or "").strip():
        log.error("GITHUB_TOKEN is not set; the review worker cannot start")
        return 2
    worst = settings.tools_total_budget_seconds + settings.tool_timeout_seconds + _TEARDOWN_S
    if settings.tools_enabled and worst >= JOB_LEASE_S:
        log.error(
            "TOOLS_TOTAL_BUDGET_SECONDS + TOOL_TIMEOUT_SECONDS + %d s teardown (%d s) must "
            "stay below the %d s job lease; the review worker cannot start",
            _TEARDOWN_S, worst, JOB_LEASE_S,
        )
        return 2
    ai_worst = settings.ai_timeout_seconds * (settings.ai_max_retries + 1) + _AI_MARGIN_S
    if (settings.ai_provider or "").strip() and ai_worst >= JOB_LEASE_S:
        log.error(
            "AI_TIMEOUT_SECONDS * (AI_MAX_RETRIES + 1) + %d s (%d s) must stay below the "
            "%d s job lease; the review worker cannot start",
            _AI_MARGIN_S, ai_worst, JOB_LEASE_S,
        )
        return 2
    return 0


def schedule_polls(session: Session, *, now: datetime | None = None) -> int:
    """Enqueue a poll job per due project (flushes only; the caller commits)."""
    now = now or _utcnow()
    cutoff = now - timedelta(seconds=get_settings().poll_interval_seconds)
    projects = session.scalars(
        select(Project)
        .where(
            Project.source_type == "github",
            Project.review_enabled.is_(True),
            Project.github_repo.is_not(None),
            (Project.last_polled_at.is_(None)) | (Project.last_polled_at < cutoff),
        )
        .order_by(Project.created_at, Project.id)
    ).all()
    count = 0
    for project in projects:
        job = enqueue(
            session, "poll_project", str(project.id), {"project_id": str(project.id)}
        )
        if job is not None:
            count += 1
    return count


# ---- handlers: return the id of a snapshot they created (for commit-failure cleanup) ----

def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _with_api(make_api, token: str, work: Callable[[GitHubApi], None]) -> None:
    api = make_api(token)
    try:
        work(api)
    finally:
        close = getattr(api, "close", None)
        if close:
            close()


def _handle_poll(session, claim, store, make_api, fetcher, token, settings):
    pid = _uuid(claim.payload.get("project_id"))
    project = session.get(Project, pid) if pid else None
    if project is None or not project.review_enabled or not project.github_repo:
        return None  # nothing to do; not an error
    _with_api(make_api, token, lambda api: poll_project(session, project, api))
    return None


def _handle_ingest(session, claim, store, make_api, fetcher, token, settings):
    rid = _uuid(claim.payload.get("revision_id"))
    revision = session.get(PullRequestRevision, rid) if rid else None
    if revision is None:
        return None
    # Lock and reload first: another run may have made it ready since the unlocked get, and
    # then the snapshot on it is not ours to delete.
    session.refresh(revision, with_for_update=True)
    was_ready = revision.status == "ready"
    _with_api(
        make_api,
        token,
        lambda api: ingest_revision(session, store, revision, api, fetcher, token, settings),
    )
    if was_ready:
        return None
    snapshot_id = revision.snapshot_id
    if revision.status == "ready":
        # Same transaction as the ingest result: the jobs are visible only if the ingest
        # commits. A dedupe hit (None) is fine. If any enqueue fails, the caller rolls back
        # and must not be left with an orphaned snapshot directory, so clean it up here.
        try:
            payload = {"revision_id": str(rid)}
            enqueue(session, "analyze_revision", f"analyze:{rid}", payload)
            enqueue(session, "run_tools", f"tools:{rid}", dict(payload))
            now = _utcnow()
            enqueue(
                session, "review_revision", f"review:{rid}:0",
                {**payload, "started_at": now.isoformat(), "n": 0},
                run_after=now + timedelta(seconds=REVIEW_FIRST_DELAY_S),
            )
        except BaseException:
            _delete_snapshot(store, snapshot_id)
            raise
    return snapshot_id


def _handle_analyze(session, claim, store, make_api, fetcher, token, settings):
    rid = _uuid(claim.payload.get("revision_id"))
    revision = session.get(PullRequestRevision, rid) if rid else None
    if revision is None or revision.status != "ready":
        return None  # nothing to analyze; not an error
    pr = session.get(PullRequest, revision.pull_request_id)
    project = session.get(Project, pr.project_id) if pr else None
    if project is None or not project.review_enabled:
        return None  # review turned off since the job was queued; do not spend API quota
    _with_api(
        make_api,
        token,
        lambda api: analyze_revision(session, store, revision, api, settings),
    )
    return None  # creates no snapshot


def _handle_tools(session, claim, store, make_api, fetcher, token, settings):
    """Run the deterministic tools on a ready revision. Uses no GitHub API and no token.

    A tool that is unavailable, fails or times out is recorded in tool_runs and the job
    still completes; only unexpected errors (database, ...) fail or retry the job.
    The handler's read transaction stays open (no row locks) while the containers run:
    run_tools loads its rows on this session first and never commits (see JOB_LEASE_S).
    """
    rid = _uuid(claim.payload.get("revision_id"))
    revision = session.get(PullRequestRevision, rid) if rid else None
    if revision is None or revision.status != "ready":
        return None  # nothing to scan; not an error
    pr = session.get(PullRequest, revision.pull_request_id)
    project = session.get(Project, pr.project_id) if pr else None
    if project is None or not project.review_enabled:
        return None  # review turned off since the job was queued
    run_tools(session, store, revision, settings)
    return None  # creates no snapshot


def _started_at(value: object, now: datetime) -> datetime | None:
    """The review's wait start from the payload; None (do not wait) when it is missing,
    unparseable or in the future. A naive time is taken as UTC."""
    if not isinstance(value, str):
        return None
    try:
        started = datetime.fromisoformat(value)
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return started if started <= now else None


def _wait_count(value: object) -> int | None:
    """The payload's re-check count; None (do not wait) unless a non-negative int."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _handle_review(session, claim, store, make_api, fetcher, token, settings):
    """Store the revision's review once its analysis and tool runs are in, or once
    REVIEW_WAIT_SECONDS have passed since ``started_at`` (the review then records
    ``inputs_incomplete``). Until then it re-queues itself as ``review:<rid>:<n+1>`` and
    finishes without reviewing. Uses no GitHub API and no token. The AI call (if any) is
    made by review_revision, which never retries it and records failures by category."""
    rid = _uuid(claim.payload.get("revision_id"))
    revision = session.get(PullRequestRevision, rid) if rid else None
    if revision is None or revision.status != "ready":
        return None  # nothing to review; not an error
    pr = session.get(PullRequest, revision.pull_request_id)
    project = session.get(Project, pr.project_id) if pr else None
    if project is None or not project.review_enabled:
        return None  # review turned off since the job was queued; send nothing
    now = _utcnow()
    # A bad started_at or n is treated as an expired wait: review now. (Resetting n could
    # re-use this job's own dedupe key.)
    started = _started_at(claim.payload.get("started_at"), now)
    n = _wait_count(claim.payload.get("n"))
    if (
        started is not None
        and n is not None
        and now < started + timedelta(seconds=settings.review_wait_seconds)
        and missing_review_inputs(session, revision, settings)
    ):
        # Same transaction as this job's completion. A dedupe hit (None) is fine.
        enqueue(
            session, "review_revision", f"review:{rid}:{n + 1}",
            {"revision_id": str(rid), "started_at": claim.payload["started_at"], "n": n + 1},
            run_after=now + timedelta(seconds=REVIEW_RECHECK_S),
        )
        return None
    review_revision(session, store, revision, settings)
    return None  # creates no snapshot


MAX_POST_IDS = 100
_HASH_RE = re.compile(r"[0-9a-fA-F]{64}")


def _strict_uuid(value: object) -> uuid.UUID:
    if not isinstance(value, str):
        raise _BadPayload()
    try:
        return uuid.UUID(value)
    except ValueError:
        raise _BadPayload() from None


def _post_payload(payload: dict) -> tuple[uuid.UUID, str, list[uuid.UUID]]:
    """(revision id, approved preview hash, inline finding ids); _BadPayload otherwise."""
    rid = _strict_uuid(payload.get("revision_id"))
    approved = payload.get("preview_hash")
    if not isinstance(approved, str) or not _HASH_RE.fullmatch(approved):
        raise _BadPayload()
    ids = payload.get("inline_ids")
    if not isinstance(ids, list) or len(ids) > MAX_POST_IDS:
        raise _BadPayload()
    return rid, approved, [_strict_uuid(i) for i in ids]


def _handle_post(session, claim, store, make_api, fetcher, token, settings):
    """Post the approved preview of a revision to its pull request (post_review). Every
    refusal and every GitHub error propagates and is classified by _classify_post; the
    revision is never changed. post_review is looked up at call time (tests replace it)."""
    rid, approved, ids = _post_payload(claim.payload)
    revision = session.get(PullRequestRevision, rid)
    if revision is None:
        raise LookupError("revision")
    _with_api(
        make_api,
        token,
        lambda api: post_review(
            session, revision, api, settings, approved_hash=approved, inline_ids=ids
        ),
    )
    return None  # creates no snapshot


def _handle_suggest(session, claim, store, make_api, fetcher, token, settings):
    """Draft suggested guidance standards for a project (suggest_standards). Uses no GitHub
    API and never uses the token (like every job, it still only runs when GITHUB_TOKEN is
    set: _run_handler checks it first). Not re-claimed after a lost lease (NO_RECLAIM_KINDS):
    a re-run would repeat the AI call. Every gate (privacy, enabled, snapshot, budget) is re-checked by
    suggest_standards; its fixed failures, provider failures included, end the job as
    ``failed`` with that fixed string and no retry (the usage row of a failed call is kept).
    Unexpected errors (database, ...) propagate and are final too (_classify_suggest):
    a retry could repeat the paid AI call. suggest_standards is looked up at call time
    (tests replace it)."""
    pid = _uuid(claim.payload.get("project_id"))
    project = session.get(Project, pid) if pid else None
    if project is None:
        return None  # deleted since it was queued; nothing to do
    try:
        suggest_standards(session, store, project, settings)
    except SuggestFailed as exc:
        return _JobFailed(exc.error)
    return None  # creates no snapshot


def _handle_scan_tools(session, claim, store, make_api, fetcher, token, settings):
    """Run the tools stage of a codebase scan, then queue its report job in the same
    transaction. A missing scan, or one that is no longer queued/running or whose project,
    snapshot and organization do not match, is skipped (run_scan_tools). Re-running is safe
    (it replaces the scan's rows), so a lost lease may re-claim it. Uses no GitHub API.
    run_scan_tools is looked up at call time (tests replace it)."""
    sid = _strict_uuid(claim.payload.get("scan_id"))
    # Like _handle_tools: the read transaction stays open with no row lock while the
    # containers run; run_scan_tools locks the scan only for its final short write.
    scan = session.get(Scan, sid)
    if scan is None:
        return None
    run_scan_tools(session, store, scan, settings)
    if scan.status == "running":
        enqueue(session, "scan_report", str(scan.id), {"scan_id": str(scan.id)})
    return None  # creates no snapshot


def _handle_scan_report(session, claim, store, make_api, fetcher, token, settings):
    """Hotspots, the bounded AI pass and the end of a codebase scan (run_scan_ai). A
    missing scan, or one that is not ``running``, is skipped. Uses no GitHub API. Not
    re-claimed after a lost lease (NO_RECLAIM_KINDS): a re-run would repeat the paid AI
    call. Every failure is final and fails the scan (_classify_scan_report,
    _record_failure). The scan row is not locked while the provider runs: run_scan_ai
    locks it only for its final short write. run_scan_ai is looked up at call time (tests
    replace it)."""
    sid = _strict_uuid(claim.payload.get("scan_id"))
    scan = session.get(Scan, sid)
    if scan is None or scan.status != "running":
        return None
    run_scan_ai(session, store, scan, settings)
    return None  # creates no snapshot


_HANDLERS = {
    "poll_project": _handle_poll,
    "ingest_revision": _handle_ingest,
    "analyze_revision": _handle_analyze,
    "run_tools": _handle_tools,
    "review_revision": _handle_review,
    "post_review": _handle_post,
    "suggest_standards": _handle_suggest,
    "scan_tools": _handle_scan_tools,
    "scan_report": _handle_scan_report,
}


# ---- failure classification ----

def _classify_post(exc: Exception) -> tuple[str, str, bool] | None:
    """The post_review job's own classification (None: fall back to _classify). Only rate
    limits and outages retry; every other failure, unexpected ones included, is final."""
    if isinstance(exc, PostRefused):
        return REFUSAL_MESSAGES[exc.category], "", True
    if isinstance(exc, _BadPayload):
        return "bad payload", "", True
    if isinstance(exc, GitHubPermissionDenied):
        return "github: write permission missing", "", True
    if isinstance(exc, (GitHubRejected, ValueError)):
        return "github: rejected", "", True
    if isinstance(exc, GitHubNotFound):
        return "github: not found", "", True
    if isinstance(exc, (LookupError, NoResultFound)):
        return "not found", "", True
    if isinstance(exc, (GitHubAuthError, GitHubRateLimited, GitHubUnavailable,
                        _TokenNotConfigured, _UnknownKind)):
        return None  # the shared classification (rate limits and outages retry)
    # Anything else is final: it may come after GitHub writes (e.g. a database error at
    # the commit), and a retry would post the inline comments again unasked. Rate limits
    # and outages that propagate come from the head check or the summary step, before any
    # inline write (post_review records inline errors itself).
    return "internal error", "", True


def _classify_suggest(exc: Exception) -> tuple[str, str, bool] | None:
    """The suggest_standards job's own classification (None: fall back to _classify).
    Every failure except a missing token is final: the error may come after the paid AI
    call (e.g. a database error at the commit), and a retry would make it again."""
    if isinstance(exc, _TokenNotConfigured):
        return None  # the shared classification (already final)
    return "internal error", "", True


def _classify_scan(exc: Exception) -> tuple[str, str, bool] | None:
    """The scan_tools job's own classification (None: fall back to _classify). A bad
    payload can never succeed, so it is final; other errors retry (re-running is safe)."""
    if isinstance(exc, _BadPayload):
        return "bad payload", "", True
    return None


def _classify_scan_report(exc: Exception) -> tuple[str, str, bool] | None:
    """The scan_report job's own classification (None: fall back to _classify). Every
    failure except a missing token is final: it may come after the paid AI call (e.g. a
    database error at the commit), and a retry would make it again."""
    if isinstance(exc, _BadPayload):
        return "bad payload", "", True
    if isinstance(exc, _TokenNotConfigured):
        return None  # the shared classification (already final)
    return "internal error", "", True


def _classify(exc: Exception, kind: str | None = None) -> tuple[str, str, bool]:
    """Return (job error, revision error, final) using fixed strings only."""
    if kind == "post_review":
        post = _classify_post(exc)
        if post is not None:
            return post
    if kind == "suggest_standards":
        own = _classify_suggest(exc)
        if own is not None:
            return own
    if kind == "scan_tools":
        own = _classify_scan(exc)
        if own is not None:
            return own
    if kind == "scan_report":
        own = _classify_scan_report(exc)
        if own is not None:
            return own
    if isinstance(exc, GitHubAuthError):
        return "github: authentication failed", "github: authentication failed", True
    if isinstance(exc, _TokenNotConfigured):
        return "github token not configured", "ingest: failed", True
    if isinstance(exc, _UnknownKind):
        return "unknown job kind", "ingest: failed", True
    if isinstance(exc, GitHubRateLimited):
        return "github: rate limited", "github: rate limited", False
    if isinstance(exc, GitHubUnavailable):
        return "github: unavailable", "github: unavailable", False
    if isinstance(exc, GitHubNotFound):
        return "github: not found", "github: not found", False
    if isinstance(exc, IngestError):
        return "ingest: failed", "ingest: failed", False
    return type(exc).__name__, "ingest: failed", False


def _lock_lease(session: Session, claim: _Claim) -> Job | None:
    job = session.get(Job, claim.id, with_for_update=True, populate_existing=True)
    if (
        job is None
        or job.status != "running"
        or job.locked_at != claim.locked_at
        or job.attempts != claim.attempts
    ):
        return None
    return job


def _delete_snapshot(store: SnapshotStore, snapshot_id: uuid.UUID | None) -> None:
    if snapshot_id is None:
        return
    try:
        store.delete_snapshot(snapshot_id)
    except Exception:
        log.warning("cleanup failed for snapshot %s", snapshot_id)


POLL_AUTH_BACKOFF_S = 3600


def _back_off_poll(session: Session, claim: _Claim, exc: Exception, now: datetime) -> None:
    """After a final poll failure, push the project's next poll out so the scheduler does
    not re-enqueue it every loop: one poll interval normally, an hour for auth/token errors."""
    pid = _uuid(claim.payload.get("project_id"))
    project = session.get(Project, pid, with_for_update=True) if pid else None
    if project is None:
        return
    interval = get_settings().poll_interval_seconds
    if isinstance(exc, (GitHubAuthError, _TokenNotConfigured)):
        project.last_polled_at = now + timedelta(seconds=POLL_AUTH_BACKOFF_S - interval)
    else:
        project.last_polled_at = now


def _record_failure(
    session_factory, claim: _Claim, exc: Exception, now: datetime | None = None
) -> str:
    job_error, revision_error, final = _classify(exc, claim.kind)
    with session_factory() as session:
        try:
            job = _lock_lease(session, claim)
            if job is None:
                session.rollback()
                return "lease lost"
            fail(
                session, job, job_error,
                retry_in_s=min(60 * 2**job.attempts, MAX_BACKOFF_S),
            )
            if final:  # non-retryable: override fail()'s requeue, leave max_attempts alone
                job.status = "failed"
                job.locked_at = None
                session.flush()
            if job.status == "failed" and claim.kind == "ingest_revision":
                rid = _uuid(claim.payload.get("revision_id"))
                revision = (
                    session.get(PullRequestRevision, rid, with_for_update=True) if rid else None
                )
                if revision is not None and revision.status != "ready":
                    revision.status = "failed"
                    revision.error = revision_error
                    revision.snapshot_id = None
            if job.status == "failed" and claim.kind in SCAN_KINDS:
                sid = _uuid(claim.payload.get("scan_id"))
                scan = session.get(Scan, sid, with_for_update=True) if sid else None
                if scan is not None and scan.status in ("queued", "running"):
                    scan.status = "failed"
                    scan.error = job_error[:255]
                    scan.finished_at = now or _utcnow()
            if job.status == "failed" and claim.kind == "poll_project":
                _back_off_poll(session, claim, exc, now or _utcnow())
            session.commit()
            return f"{job.status} ({job_error})"
        except BaseException:
            session.rollback()
            raise


def run_one(
    session_factory: sessionmaker[Session],
    store: SnapshotStore,
    make_api: Callable[[str], GitHubApi],
    fetcher,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> bool:
    settings = settings or get_settings()
    with session_factory() as session:
        job = claim_next(session, now=now, lock_timeout_s=JOB_LEASE_S)
        if job is None:
            # Commit, not roll back: claim_next may have failed stale jobs on its way
            # ("interrupted", "lock timeout, attempts exhausted"); those marks must stick.
            session.commit()
            return False
        claim = _Claim(job.id, job.kind, dict(job.payload or {}), job.locked_at, job.attempts)
        session.commit()  # make the claim visible to other workers

    try:
        outcome = _run_handler(session_factory, store, make_api, fetcher, claim, settings)
    except Exception as exc:
        outcome = _record_failure(session_factory, claim, exc, now)
    log.info("job kind=%s id=%s outcome=%s", claim.kind, claim.id, outcome)
    return True


def _run_handler(session_factory, store, make_api, fetcher, claim: _Claim, settings) -> str:
    handler = _HANDLERS.get(claim.kind)
    if handler is None:
        raise _UnknownKind()
    token = (settings.github_token or "").strip()
    if not token:
        raise _TokenNotConfigured()
    snapshot_id = None
    with session_factory() as session:
        try:
            result = handler(session, claim, store, make_api, fetcher, token, settings)
            failed = result if isinstance(result, _JobFailed) else None
            snapshot_id = None if failed is not None else result
            job = _lock_lease(session, claim)
            if job is None:
                session.rollback()
                _delete_snapshot(store, snapshot_id)
                return "lease lost, work discarded"
            if failed is not None:
                job.status = "failed"
                job.last_error = failed.error
                job.locked_at = None
                session.flush()
                session.commit()
                return f"failed ({failed.error})"
            complete(session, job)
            session.commit()
        except BaseException:
            session.rollback()
            _delete_snapshot(store, snapshot_id)
            raise
    return "done"


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs request URLs at INFO; the codeload redirect URL carries a temporary token.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _announce(settings: Settings) -> None:
    """One start-up line when posting to GitHub is switched on (no secrets)."""
    if settings.github_write_enabled:
        log.info("GitHub posting is ENABLED")


def main() -> int:
    _configure_logging()
    settings = get_settings()
    code = _preflight(settings)
    if code:
        return code

    store = LocalSnapshotStore(Path(settings.snapshot_dir))
    factory = get_sessionmaker()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    log.info("review worker started")
    _announce(settings)
    while not stop.is_set():
        try:
            with factory() as session:
                scheduled = schedule_polls(session)
                session.commit()
            if scheduled:
                log.info("scheduled %d poll job(s)", scheduled)
            while not stop.is_set() and run_one(factory, store, GitHubApi, fetch_repo, settings=settings):
                pass
        except Exception as exc:
            log.error("worker loop error: %s", type(exc).__name__)
        stop.wait(POLL_SLEEP_S)
    log.info("review worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
