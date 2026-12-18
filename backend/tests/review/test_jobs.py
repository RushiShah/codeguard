import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Job, Organization
from app.review.jobs import claim_next, complete, enqueue, fail

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def test_enqueue_creates_queued_job(session):
    job = enqueue(session, "poll_project", "p1", {"project_id": "p1"})
    assert job is not None
    assert job.status == "queued" and job.attempts == 0 and job.organization_id is not None


def test_enqueue_dedupes_while_queued_and_running(session):
    assert enqueue(session, "poll_project", "p1", {}) is not None
    assert enqueue(session, "poll_project", "p1", {}) is None
    claim_next(session)
    assert enqueue(session, "poll_project", "p1", {}) is None
    # other kind / key is independent
    assert enqueue(session, "ingest_revision", "p1", {}) is not None
    assert enqueue(session, "poll_project", "p2", {}) is not None


def test_enqueue_allowed_after_done_or_failed(session):
    j = enqueue(session, "poll_project", "p1", {})
    complete(session, j)
    j2 = enqueue(session, "poll_project", "p1", {})
    assert j2 is not None
    j2.max_attempts = 1
    claim_next(session)
    fail(session, j2, "boom")
    assert j2.status == "failed"
    assert enqueue(session, "poll_project", "p1", {}) is not None


def test_enqueue_rejects_huge_payload_before_db(session):
    with pytest.raises(ValueError):
        enqueue(session, "poll_project", "p1", {"x": "a" * 70_000})
    assert session.scalar(sa.select(sa.func.count()).select_from(Job)) == 0


def test_enqueue_bad_kind_is_not_swallowed_as_dedupe(session):
    with pytest.raises(sa.exc.IntegrityError):
        enqueue(session, "bogus", "p1", {})


def test_claim_orders_by_run_after_and_ignores_future(session):
    enqueue(session, "poll_project", "late", {}, run_after=NOW - timedelta(minutes=1))
    enqueue(session, "poll_project", "early", {}, run_after=NOW - timedelta(hours=1))
    enqueue(session, "poll_project", "future", {}, run_after=NOW + timedelta(hours=1))
    a = claim_next(session, now=NOW)
    b = claim_next(session, now=NOW)
    assert (a.dedupe_key, b.dedupe_key) == ("early", "late")
    assert a.status == "running" and a.attempts == 1 and a.locked_at is not None
    assert claim_next(session, now=NOW) is None


def test_stale_lock_is_reclaimed_after_timeout(session):
    enqueue(session, "poll_project", "p1", {}, run_after=NOW - timedelta(hours=1))
    j = claim_next(session, now=NOW, lock_timeout_s=900)
    assert claim_next(session, now=NOW + timedelta(seconds=800), lock_timeout_s=900) is None
    again = claim_next(session, now=NOW + timedelta(seconds=901), lock_timeout_s=900)
    assert again is j and again.attempts == 2 and again.status == "running"


def test_stale_job_with_exhausted_attempts_is_failed_not_reclaimed(session):
    enqueue(session, "poll_project", "p1", {}, run_after=NOW - timedelta(hours=1))
    j = claim_next(session, now=NOW)
    j.attempts = j.max_attempts
    session.flush()
    later = NOW + timedelta(hours=1)
    assert claim_next(session, now=later, lock_timeout_s=900) is None
    assert j.status == "failed" and j.last_error == "lock timeout, attempts exhausted"
    assert j.locked_at is None


def test_stale_exhausted_skipped_to_find_next_job(session):
    enqueue(session, "poll_project", "dead", {}, run_after=NOW - timedelta(hours=2))
    dead = claim_next(session, now=NOW - timedelta(hours=1))
    dead.attempts = dead.max_attempts
    enqueue(session, "poll_project", "ok", {}, run_after=NOW)
    got = claim_next(session, now=NOW + timedelta(hours=1), lock_timeout_s=900)
    assert got.dedupe_key == "ok" and dead.status == "failed"


def test_fail_requeues_until_attempts_cap_then_fails(session):
    enqueue(session, "poll_project", "p1", {}, run_after=NOW - timedelta(hours=1))
    for n in (1, 2):
        j = claim_next(session, now=NOW)
        assert j.attempts == n
        fail(session, j, "err", retry_in_s=0)
        assert j.status == "queued" and j.locked_at is None and j.last_error == "err"
    j = claim_next(session, now=NOW + timedelta(seconds=1))
    assert j.attempts == 3
    fail(session, j, "final")
    assert j.status == "failed" and j.last_error == "final"


def test_fail_retry_delay_sets_run_after(session):
    enqueue(session, "poll_project", "p1", {}, run_after=NOW - timedelta(hours=1))
    j = claim_next(session, now=NOW)
    before = datetime.now(timezone.utc)
    fail(session, j, "err", retry_in_s=60)
    assert before + timedelta(seconds=59) <= j.run_after <= datetime.now(timezone.utc) + timedelta(seconds=61)


def test_fail_truncates_long_error(session):
    j = enqueue(session, "poll_project", "p1", {})
    claim_next(session)
    fail(session, j, "x" * 5000)
    assert len(j.last_error) == 2000


def test_complete_sets_done_and_clears_lock(session):
    j = enqueue(session, "poll_project", "p1", {})
    claim_next(session)
    complete(session, j)
    assert j.status == "done" and j.locked_at is None


def test_concurrent_sessions_claim_different_jobs(engine):
    org_id = uuid.uuid4()
    n = 6
    with Session(engine) as s:
        s.add(Organization(id=org_id, name=f"conc-{org_id}"))
        s.flush()
        for i in range(n):
            s.add(Job(organization_id=org_id, kind="poll_project", dedupe_key=f"conc-{org_id}-{i}",
                      payload={}, run_after=NOW - timedelta(days=1, minutes=i)))
        s.commit()
    claimed: list[str] = []
    errors: list[BaseException] = []
    start = threading.Barrier(2)
    hold = threading.Barrier(2)

    def worker():
        try:
            with Session(engine) as s:
                start.wait(timeout=10)
                j = claim_next(s, now=NOW)
                claimed.append(j.dedupe_key)
                hold.wait(timeout=10)  # both hold uncommitted row locks at once
                s.commit()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
            start.abort()
            hold.abort()

    try:
        ts = [threading.Thread(target=worker) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        assert not errors, errors
        assert len(claimed) == 2 and len(set(claimed)) == 2
    finally:
        with Session(engine) as s:
            s.execute(sa.delete(Job).where(Job.organization_id == org_id))
            s.execute(sa.delete(Organization).where(Organization.id == org_id))
            s.commit()


def test_stale_running_post_job_is_failed_interrupted_not_reclaimed(session):
    """A worker killed mid-post may have written to GitHub without recording it: a re-run
    would post every inline comment again, so a stale post job is never re-run."""
    enqueue(session, "post_review", "post:pr1", {}, run_after=NOW - timedelta(hours=1))
    j = claim_next(session, now=NOW, lock_timeout_s=900)
    assert j.kind == "post_review" and j.attempts == 1
    assert claim_next(session, now=NOW + timedelta(seconds=901), lock_timeout_s=900) is None
    assert (j.status, j.last_error, j.locked_at, j.attempts) == ("failed", "interrupted", None, 1)
    # The per-pull-request dedupe slot is free again: a new approval can be queued.
    again = enqueue(session, "post_review", "post:pr1", {})
    assert again is not None and again.status == "queued"


def test_stale_post_job_is_skipped_to_find_the_next_job(session):
    enqueue(session, "post_review", "post:pr1", {}, run_after=NOW - timedelta(hours=2))
    dead = claim_next(session, now=NOW - timedelta(hours=1))
    enqueue(session, "poll_project", "ok", {}, run_after=NOW)
    got = claim_next(session, now=NOW + timedelta(hours=1), lock_timeout_s=900)
    assert got.dedupe_key == "ok"
    assert (dead.status, dead.last_error) == ("failed", "interrupted")


def test_fresh_running_post_job_is_left_alone(session):
    enqueue(session, "post_review", "post:pr1", {}, run_after=NOW - timedelta(hours=1))
    j = claim_next(session, now=NOW, lock_timeout_s=900)
    assert claim_next(session, now=NOW + timedelta(seconds=899), lock_timeout_s=900) is None
    assert j.status == "running" and j.last_error is None


@pytest.mark.parametrize("kind", ["poll_project", "ingest_revision", "analyze_revision",
                                  "run_tools", "review_revision"])
def test_stale_running_job_of_other_kinds_is_still_reclaimed(session, kind):
    enqueue(session, kind, "k1", {}, run_after=NOW - timedelta(hours=1))
    j = claim_next(session, now=NOW, lock_timeout_s=900)
    again = claim_next(session, now=NOW + timedelta(seconds=901), lock_timeout_s=900)
    assert again is j and again.attempts == 2 and again.status == "running"
    assert again.last_error is None
