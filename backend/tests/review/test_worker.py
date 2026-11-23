import logging
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base
from app.ingestion.github_source import (
    FetchResult,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
)
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.models import (
    Job,
    Organization,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    RevisionAnalysis,
    Snapshot,
)
from app.review.github_api import ChangedFile, PullsPage, PullSummary
from app.review.jobs import enqueue
from app.worker import _configure_logging, _preflight, run_one, schedule_polls

TOKEN = "ghp_SECRETTOKEN123"
HEAD = "a" * 40
NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
SETTINGS = Settings(github_token=TOKEN)
NL = chr(10)
PATCH = NL.join(["@@ -1,2 +1,3 @@", " a", "+b", "+c", " d", ""])
CONTENT = NL.join(["a", "b", "c", "d", ""]).encode()


class FakeApi:
    def __init__(self, pulls=(), error=None, on_call=None, files=()):
        self.pulls = list(pulls)
        self.error = error
        self.on_call = on_call
        self.files = list(files)

    def list_open_pulls(self, repo, etag):
        if self.on_call:
            self.on_call()
        if self.error:
            raise self.error
        return PullsPage(False, list(self.pulls), "etag1")

    def get_pull(self, repo, number):
        if self.error:
            raise self.error
        return summary(number, HEAD)

    def list_pull_files(self, repo, number, max_files):
        if self.error:
            raise self.error
        return list(self.files), False


def summary(number=1, sha=HEAD, draft=False):
    return PullSummary(
        number, "t", "a", "open", draft, "main", "f", "fork/repo",
        f"https://github.com/o/r/pull/{number}", sha, "b" * 40,
    )


def changed():
    return [ChangedFile("a.py", None, "modified", 1, 0, PATCH)]


def fetcher_ok(repo, ref, token):
    return FetchResult(ref, [RawFile("a.py", CONTENT)], [])


@pytest.fixture
def sf(engine):
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    with engine.begin() as c:
        for t in reversed(Base.metadata.sorted_tables):
            c.execute(t.delete())


@pytest.fixture
def store(tmp_path):
    return LocalSnapshotStore(tmp_path / "snaps")


def run(sf, store, api=None, fetcher=fetcher_ok, **kw):
    api = api or FakeApi()
    seen = []

    def make_api(token):
        seen.append(token)
        return api

    kw.setdefault("now", NOW)
    kw.setdefault("settings", SETTINGS)
    out = run_one(sf, store, make_api, fetcher, **kw)
    return out, seen


def seed_project(s, enabled=True, polled=None, repo="o/r", source="github", name="p"):
    org = s.scalars(sa.select(Organization)).first()
    if org is None:
        org = Organization(name="default")
        s.add(org)
        s.flush()
    p = Project(
        organization_id=org.id, name=name, source_type=source,
        github_repo=repo if source == "github" else None,
        review_enabled=enabled, last_polled_at=polled,
    )
    s.add(p)
    s.flush()
    return p


def seed_revision(s, status="pending"):
    p = seed_project(s)
    pr = PullRequest(
        organization_id=p.organization_id, project_id=p.id, number=7, title="t", author="a",
        state="open", draft=False, base_ref="main", head_ref="f", head_repo="fork/repo",
        html_url="https://github.com/o/r/pull/7", latest_head_sha=HEAD,
    )
    s.add(pr)
    s.flush()
    r = PullRequestRevision(
        organization_id=p.organization_id, pull_request_id=pr.id, head_sha=HEAD,
        base_sha="b" * 40, status=status,
    )
    s.add(r)
    s.flush()
    return r


def only_job(sf):
    with sf() as s:
        return s.scalars(sa.select(Job)).one()


def job_of(sf, kind):
    with sf() as s:
        return s.scalars(sa.select(Job).where(Job.kind == kind)).one()


def past():
    return NOW - timedelta(hours=1)


def queue_poll(sf):
    with sf() as s:
        p = seed_project(s)
        enqueue(s, "poll_project", str(p.id), {"project_id": str(p.id)}, run_after=past())
        pid = p.id
        s.commit()
    return pid


def queue_ingest(sf, max_attempts=None):
    with sf() as s:
        r = seed_revision(s)
        j = enqueue(s, "ingest_revision", str(r.id), {"revision_id": str(r.id)}, run_after=past())
        if max_attempts:
            j.max_attempts = max_attempts
        rid = r.id
        s.commit()
    return rid


def steal_lease(sf):
    def steal():
        with sf() as s2:
            j = s2.scalars(sa.select(Job)).one()
            j.attempts += 1
            j.locked_at = NOW + timedelta(minutes=5)
            s2.commit()

    return steal


# ---- schedule_polls ----

def test_schedule_polls_selects_only_eligible_and_is_idempotent(session):
    due = seed_project(session, name="due")
    fresh_stale = seed_project(session, name="stale", polled=NOW - timedelta(hours=1))
    seed_project(session, name="fresh", polled=NOW - timedelta(seconds=10))
    seed_project(session, name="off", enabled=False)
    seed_project(session, name="zip", source="zip")
    assert schedule_polls(session, now=NOW) == 2
    keys = set(session.scalars(sa.select(Job.dedupe_key).where(Job.kind == "poll_project")))
    assert keys == {str(due.id), str(fresh_stale.id)}
    assert schedule_polls(session, now=NOW) == 0
    job = session.scalars(sa.select(Job).where(Job.dedupe_key == str(due.id))).one()
    assert job.payload == {"project_id": str(due.id)}


# ---- run_one ----

def test_no_jobs_returns_false(sf, store):
    out, seen = run(sf, store)
    assert out is False and seen == []


def test_poll_job_end_to_end_commits(sf, store):
    pid = queue_poll(sf)
    out, seen = run(sf, store, FakeApi([summary()]))
    assert out is True and seen == [TOKEN]
    with sf() as s:
        job = s.scalars(sa.select(Job).where(Job.kind == "poll_project")).one()
        assert job.status == "done" and job.locked_at is None
        assert s.scalar(sa.select(sa.func.count()).select_from(PullRequestRevision)) == 1
        assert s.get(Project, pid).last_polled_at is not None
        ing = s.scalars(sa.select(Job).where(Job.kind == "ingest_revision")).one()
        assert ing.status == "queued"


def test_ingest_job_end_to_end(sf, store):
    rid = queue_ingest(sf)
    out, _ = run(sf, store, FakeApi(files=changed()))
    assert out is True
    assert job_of(sf, "ingest_revision").status == "done"
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert r.status == "ready" and r.snapshot_id is not None
        assert s.scalar(sa.select(sa.func.count()).select_from(PullRequestFile)) == 1


def test_poll_for_missing_or_disabled_project_completes_quietly(sf, store):
    with sf() as s:
        p = seed_project(s, enabled=False)
        enqueue(s, "poll_project", str(p.id), {"project_id": str(p.id)}, run_after=past())
        enqueue(s, "poll_project", "gone",
                {"project_id": "00000000-0000-0000-0000-000000000001"}, run_after=past())
        s.commit()
    api = FakeApi(error=AssertionError("must not be called"))
    assert run(sf, store, api)[0] is True
    assert run(sf, store, api)[0] is True
    with sf() as s:
        assert {j.status for j in s.scalars(sa.select(Job))} == {"done"}


def test_handler_exception_requeues_with_backoff_and_sanitized_error(sf, store):
    queue_poll(sf)
    err = RuntimeError(f"boom {TOKEN} Traceback (most recent call last)")
    before = datetime.now(timezone.utc)
    assert run(sf, store, FakeApi(error=err))[0] is True
    job = only_job(sf)
    assert job.status == "queued" and job.attempts == 1 and job.locked_at is None
    assert job.last_error == "RuntimeError"
    # attempts=1 -> 60 * 2**1 = 120 s
    assert job.run_after >= before + timedelta(seconds=119)
    assert job.run_after <= datetime.now(timezone.utc) + timedelta(seconds=121)


@pytest.mark.parametrize(
    "exc,text",
    [(GitHubRateLimited("x " + TOKEN), "github: rate limited"),
     (GitHubUnavailable("x " + TOKEN), "github: unavailable")],
)
def test_github_transient_errors_use_fixed_strings(sf, store, exc, text):
    queue_poll(sf)
    run(sf, store, FakeApi(error=exc))
    job = only_job(sf)
    assert job.status == "queued" and job.last_error == text and TOKEN not in job.last_error


def test_auth_error_fails_immediately(sf, store):
    queue_poll(sf)
    run(sf, store, FakeApi(error=GitHubAuthError("bad " + TOKEN)))
    job = only_job(sf)
    assert job.status == "failed" and job.last_error == "github: authentication failed"
    assert job.attempts == 1


def test_token_not_configured_fails_without_retry(sf, store):
    queue_poll(sf)
    out, seen = run(sf, store, settings=Settings(github_token=None))
    assert out is True and seen == []
    job = only_job(sf)
    assert job.status == "failed" and job.last_error == "github token not configured"


def test_unknown_kind_fails_immediately(sf, store):
    queue_poll(sf)
    from app import worker

    # kind is CHECK-constrained in the DB, so simulate an unknown kind by dropping the handler
    orig = worker._HANDLERS.pop("poll_project")
    try:
        assert run(sf, store)[0] is True
    finally:
        worker._HANDLERS["poll_project"] = orig
    job = only_job(sf)
    assert job.status == "failed" and job.last_error == "unknown job kind"


def test_crash_mid_handler_rolls_back_data_but_records_failure(sf, store):
    rid = queue_ingest(sf)

    def crash(repo, ref, token):
        raise RuntimeError("kaboom")

    run(sf, store, FakeApi(files=changed()), crash)
    with sf() as s:
        assert s.get(PullRequestRevision, rid).status == "pending"
        assert s.scalar(sa.select(sa.func.count()).select_from(PullRequestFile)) == 0
        assert s.scalar(sa.select(sa.func.count()).select_from(Snapshot)) == 0
    job = only_job(sf)
    assert job.status == "queued" and job.last_error == "RuntimeError"


def test_stale_running_job_is_recovered(sf, store):
    with sf() as s:
        p = seed_project(s)
        j = enqueue(s, "poll_project", str(p.id), {"project_id": str(p.id)}, run_after=past())
        j.status = "running"
        j.attempts = 1
        j.locked_at = NOW - timedelta(hours=2)
        s.commit()
    assert run(sf, store, FakeApi([summary()]))[0] is True
    with sf() as s:
        job = s.scalars(sa.select(Job).where(Job.kind == "poll_project")).one()
    assert job.status == "done" and job.attempts == 2


def test_stolen_lease_is_left_alone_on_success(sf, store):
    pid = queue_poll(sf)
    run(sf, store, FakeApi([summary()], on_call=steal_lease(sf)))
    job = only_job(sf)
    assert job.status == "running" and job.attempts == 2
    with sf() as s:
        # our handler's data was discarded with the lost lease
        assert s.scalar(sa.select(sa.func.count()).select_from(PullRequestRevision)) == 0
        assert s.get(Project, pid).last_polled_at is None


def test_stolen_lease_is_left_alone_on_failure(sf, store):
    queue_poll(sf)
    run(sf, store, FakeApi(error=RuntimeError("x"), on_call=steal_lease(sf)))
    job = only_job(sf)
    assert job.status == "running" and job.attempts == 2 and job.last_error is None


def test_exhausted_ingest_job_marks_revision_failed(sf, store):
    rid = queue_ingest(sf, max_attempts=1)
    run(sf, store, FakeApi(error=GitHubRateLimited("x")))
    assert only_job(sf).status == "failed"
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert r.status == "failed" and r.error == "github: rate limited"


def test_exhausted_ingest_job_unexpected_error_category(sf, store):
    rid = queue_ingest(sf, max_attempts=1)
    run(sf, store, FakeApi(error=RuntimeError("x " + TOKEN)))
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert r.status == "failed" and r.error == "ingest: failed"


def test_retrying_ingest_job_leaves_revision_pending(sf, store):
    rid = queue_ingest(sf)
    run(sf, store, FakeApi(error=GitHubUnavailable("x")))
    with sf() as s:
        assert s.get(PullRequestRevision, rid).status == "pending"


def test_commit_failure_cleans_snapshot_from_store(sf, store):
    rid = queue_ingest(sf)
    armed = {"on": True}

    def boom(session):
        if armed["on"] and any(
            isinstance(o, Job) and o.status == "done" for o in session.identity_map.values()
        ):
            raise RuntimeError("commit exploded")

    event.listen(Session, "before_commit", boom)
    try:
        run(sf, store, FakeApi(files=changed()))
    finally:
        armed["on"] = False
        event.remove(Session, "before_commit", boom)
    assert not store.root.exists() or not any(store.root.iterdir())
    with sf() as s:
        assert s.get(PullRequestRevision, rid).status == "pending"
        assert s.scalar(sa.select(sa.func.count()).select_from(Snapshot)) == 0
    job = only_job(sf)
    assert job.status == "queued" and job.last_error == "RuntimeError"


def test_logs_one_line_without_secrets(sf, store, caplog):
    queue_poll(sf)
    with caplog.at_level(logging.INFO, logger="app.worker"):
        run(sf, store, FakeApi(error=RuntimeError("x " + TOKEN)))
    assert TOKEN not in caplog.text and "Traceback" not in caplog.text
    assert any("poll_project" in r.getMessage() for r in caplog.records)


def test_stolen_lease_only_locked_at_changes(sf, store):
    queue_poll(sf)

    def steal():
        with sf() as s2:
            j = s2.scalars(sa.select(Job)).one()
            j.locked_at = NOW + timedelta(minutes=5)
            s2.commit()

    run(sf, store, FakeApi([summary()], on_call=steal))
    job = only_job(sf)
    assert job.status == "running" and job.attempts == 1 and job.locked_at == NOW + timedelta(minutes=5)


def test_stolen_lease_only_attempts_changes(sf, store):
    queue_poll(sf)

    def steal():
        with sf() as s2:
            j = s2.scalars(sa.select(Job)).one()
            j.attempts += 1
            s2.commit()

    run(sf, store, FakeApi(error=RuntimeError("x"), on_call=steal))
    job = only_job(sf)
    assert job.status == "running" and job.attempts == 2 and job.last_error is None


def test_stolen_lease_on_ingest_failure_does_not_fail_revision(sf, store):
    rid = queue_ingest(sf, max_attempts=1)

    class Api(FakeApi):
        def list_pull_files(self, repo, number, max_files):
            steal_lease(sf)()
            raise GitHubRateLimited("x")

    run(sf, store, Api())
    assert only_job(sf).status == "running"
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert r.status == "pending" and r.error is None


def test_lost_lease_on_already_ready_revision_keeps_its_snapshot(sf, store):
    rid = queue_ingest(sf)
    run(sf, store, FakeApi(files=changed()))
    with sf() as s:
        snap_id = s.get(PullRequestRevision, rid).snapshot_id
        # keep the follow-up analysis job out of the way of this ingest-only scenario
        s.execute(
            sa.update(Job).where(Job.kind == "analyze_revision").values(status="done")
        )
        enqueue(s, "ingest_revision", str(rid), {"revision_id": str(rid)}, run_after=past())
        s.commit()
    with sf() as s:
        s.execute(sa.update(Job).where(Job.status == "done").values(dedupe_key="old"))
        s.commit()
    run(sf, store, FakeApi(files=changed(), on_call=None))
    # now steal during a no-op rerun
    with sf() as s:
        enqueue(s, "ingest_revision", str(rid), {"revision_id": str(rid)}, run_after=past())
        s.commit()

    def steal_any():
        with sf() as s2:
            j = s2.scalars(sa.select(Job).where(Job.status == "running")).one()
            j.attempts += 1
            s2.commit()

    class Api(FakeApi):
        def list_pull_files(self, repo, number, max_files):
            steal_any()
            return [], False

    run(sf, store, Api())
    with sf() as s:
        assert s.get(Snapshot, snap_id) is not None
    assert (store.root / str(snap_id)).exists()


def test_configure_logging_silences_httpx(caplog):
    root = logging.getLogger()
    saved = (root.level, list(root.handlers))
    for h in list(root.handlers):
        root.removeHandler(h)
    try:
        _configure_logging()
        assert logging.getLogger("httpx").level >= logging.WARNING
        assert logging.getLogger("httpcore").level >= logging.WARNING
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[1]:
            root.addHandler(h)
        root.setLevel(saved[0])
        logging.getLogger("httpx").setLevel(logging.NOTSET)
        logging.getLogger("httpcore").setLevel(logging.NOTSET)


# ---- preflight ----

@pytest.mark.parametrize("token", [None, "", "   "])
def test_preflight_refuses_without_token(token, caplog):
    with caplog.at_level(logging.ERROR, logger="app.worker"):
        assert _preflight(Settings(github_token=token)) == 2
    assert len(caplog.records) == 1 and "GITHUB_TOKEN" in caplog.text


def test_preflight_ok_never_logs_token(caplog):
    with caplog.at_level(logging.DEBUG, logger="app.worker"):
        assert _preflight(Settings(github_token=TOKEN)) == 0
    assert TOKEN not in caplog.text


# ---- poll back-off after failure ----

def set_max_attempts(sf, n):
    with sf() as s:
        s.scalars(sa.select(Job)).one().max_attempts = n
        s.commit()


def polled_at(sf, pid):
    with sf() as s:
        return s.get(Project, pid).last_polled_at


def due_count(sf, when):
    with sf() as s:
        n = schedule_polls(s, now=when)
        s.rollback()
        return n


def test_auth_failure_on_poll_backs_off_for_an_hour(sf, store):
    pid = queue_poll(sf)
    run(sf, store, FakeApi(error=GitHubAuthError("bad")))
    assert only_job(sf).status == "failed"
    assert polled_at(sf, pid) == NOW + timedelta(seconds=3600 - 120)
    assert due_count(sf, NOW + timedelta(seconds=10)) == 0
    assert due_count(sf, NOW + timedelta(seconds=3599)) == 0
    assert due_count(sf, NOW + timedelta(seconds=3601)) == 1


def test_token_not_configured_on_poll_backs_off_for_an_hour(sf, store):
    pid = queue_poll(sf)
    run(sf, store, settings=Settings(github_token=None))
    assert only_job(sf).status == "failed"
    assert polled_at(sf, pid) == NOW + timedelta(seconds=3600 - 120)
    assert due_count(sf, NOW + timedelta(seconds=3599)) == 0


def test_exhausted_poll_failure_waits_one_interval(sf, store):
    pid = queue_poll(sf)
    set_max_attempts(sf, 1)
    run(sf, store, FakeApi(error=GitHubUnavailable("x")))
    assert only_job(sf).status == "failed"
    assert polled_at(sf, pid) == NOW
    assert due_count(sf, NOW + timedelta(seconds=60)) == 0
    assert due_count(sf, NOW + timedelta(seconds=121)) == 1


def test_requeued_poll_failure_leaves_last_polled_at(sf, store):
    pid = queue_poll(sf)
    run(sf, store, FakeApi(error=GitHubUnavailable("x")))
    assert only_job(sf).status == "queued"
    assert polled_at(sf, pid) is None


def test_failed_ingest_does_not_touch_project_last_polled_at(sf, store):
    queue_ingest(sf, max_attempts=1)
    run(sf, store, FakeApi(error=GitHubAuthError("x")))
    with sf() as s:
        assert s.scalars(sa.select(Project)).one().last_polled_at is None


def test_stolen_lease_leaves_last_polled_at(sf, store):
    pid = queue_poll(sf)
    run(sf, store, FakeApi(error=GitHubAuthError("x"), on_call=steal_lease(sf)))
    assert only_job(sf).status == "running"
    assert polled_at(sf, pid) is None


# ---- analyze_revision ----

LIB_BASE = NL.join(["def helper(x):", "    return x + 1", "", "", "def other():", "    return 2", ""])
LIB_HEAD = NL.join(["def other():", "    return 2", ""])
APP = NL.join(["from lib import other", "", "", "def run_app():", "    return helper(1)", ""])
LIB_PATCH = NL.join([
    "@@ -1,6 +1,2 @@", "-def helper(x):", "-    return x + 1", "-", "-",
    " def other():", "     return 2",
])


class AnalyzeApi(FakeApi):
    def __init__(self, base=None, get_error=None, **kw):
        super().__init__(**kw)
        self.base = dict(base or {})
        self.get_error = get_error
        self.get_calls = []

    def get_file(self, repo, path, ref, max_bytes):
        self.get_calls.append((repo, path, ref))
        if self.get_error is not None:
            raise self.get_error
        data = self.base.get(path)
        return data.encode() if data is not None else None


def lib_changed():
    return [ChangedFile("lib.py", None, "modified", 0, 4, LIB_PATCH)]


def fetcher_lib(repo, ref, token):
    return FetchResult(ref, [RawFile("lib.py", LIB_HEAD.encode()), RawFile("app.py", APP.encode())], [])


def analyses(sf):
    with sf() as s:
        return list(s.scalars(sa.select(RevisionAnalysis)))


def ingest_ready(sf, store):
    """Run an ingest job to success; returns the revision id (analysis job then queued)."""
    rid = queue_ingest(sf)
    run(sf, store, AnalyzeApi(files=lib_changed()), fetcher_lib)
    assert job_of(sf, "ingest_revision").status == "done"
    return rid


def test_successful_ingest_enqueues_one_analyze_job(sf, store):
    rid = ingest_ready(sf, store)
    job = job_of(sf, "analyze_revision")
    assert job.status == "queued"
    assert job.dedupe_key == f"analyze:{rid}"
    assert job.payload == {"revision_id": str(rid)}


def test_reingest_of_ready_revision_does_not_enqueue_analyze(sf, store):
    rid = ingest_ready(sf, store)
    with sf() as s:
        s.execute(sa.update(Job).values(status="done"))
        enqueue(s, "ingest_revision", str(rid), {"revision_id": str(rid)}, run_after=past())
        s.commit()
    run(sf, store, AnalyzeApi(files=lib_changed()), fetcher_lib)
    with sf() as s:
        assert s.scalar(
            sa.select(sa.func.count()).select_from(Job).where(Job.kind == "analyze_revision")
        ) == 1
        assert {j.status for j in s.scalars(sa.select(Job))} == {"done"}


def test_failed_ingest_does_not_enqueue_analyze(sf, store):
    queue_ingest(sf, max_attempts=1)
    run(sf, store, FakeApi(error=GitHubUnavailable("x")))
    with sf() as s:
        assert s.scalars(sa.select(Job.kind)).all() == ["ingest_revision"]


def test_analyze_job_stores_analysis(sf, store):
    rid = ingest_ready(sf, store)
    api = AnalyzeApi(base={"lib.py": LIB_BASE})
    out, seen = run(sf, store, api)
    assert out is True and seen == [TOKEN]
    assert job_of(sf, "analyze_revision").status == "done"
    assert api.get_calls == [("o/r", "lib.py", "b" * 40)]
    [a] = analyses(sf)
    assert a.revision_id == rid and a.status == "ready" and a.risk_level == "high"
    assert any("helper" in r for r in a.risk_reasons)
    with sf() as s:
        assert s.get(PullRequestRevision, rid).status == "ready"


@pytest.mark.parametrize("missing", [True, False])
def test_analyze_job_for_missing_or_unready_revision_is_noop(sf, store, missing):
    with sf() as s:
        if missing:
            rid = "00000000-0000-0000-0000-000000000001"
        else:
            rid = str(seed_revision(s, status="pending").id)
        enqueue(s, "analyze_revision", f"analyze:{rid}", {"revision_id": rid}, run_after=past())
        s.commit()
    api = AnalyzeApi(get_error=AssertionError("must not be called"))
    assert run(sf, store, api)[0] is True
    assert only_job(sf).status == "done"
    assert api.get_calls == [] and analyses(sf) == []


def test_analyze_job_is_noop_when_review_disabled(sf, store):
    rid = ingest_ready(sf, store)
    with sf() as s:
        rev = s.get(PullRequestRevision, rid)
        pr = s.get(PullRequest, rev.pull_request_id)
        s.get(Project, pr.project_id).review_enabled = False
        s.commit()
    api = AnalyzeApi(get_error=AssertionError("must not be called"))
    assert run(sf, store, api)[0] is True
    assert job_of(sf, "analyze_revision").status == "done"
    assert api.get_calls == [] and analyses(sf) == []


def test_exhausted_analyze_job_fails_without_touching_revision(sf, store):
    rid = ingest_ready(sf, store)
    with sf() as s:
        before = s.get(PullRequestRevision, rid)
        snap, status, error = before.snapshot_id, before.status, before.error
        s.scalars(sa.select(Job).where(Job.kind == "analyze_revision")).one().max_attempts = 1
        s.commit()
    run(sf, store, AnalyzeApi(base={"lib.py": LIB_BASE}, get_error=RuntimeError("x " + TOKEN)))
    job = job_of(sf, "analyze_revision")
    assert job.status == "failed" and job.last_error == "RuntimeError"
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert (r.status, r.snapshot_id, r.error) == (status, snap, error) == ("ready", snap, None)
        assert s.get(Snapshot, snap) is not None
    assert analyses(sf) == []


def test_retrying_analyze_job_is_requeued(sf, store):
    rid = ingest_ready(sf, store)
    run(sf, store, AnalyzeApi(get_error=RuntimeError("x")))
    job = job_of(sf, "analyze_revision")
    assert job.status == "queued" and job.attempts == 1 and job.last_error == "RuntimeError"
    with sf() as s:
        assert s.get(PullRequestRevision, rid).status == "ready"


def test_analyze_auth_error_fails_immediately(sf, store, monkeypatch):
    rid = ingest_ready(sf, store)
    from app import worker

    def boom(*a, **k):
        raise GitHubAuthError("bad " + TOKEN)

    monkeypatch.setattr(worker, "analyze_revision", boom)
    run(sf, store, AnalyzeApi())
    job = job_of(sf, "analyze_revision")
    assert job.status == "failed" and job.attempts == 1
    assert job.last_error == "github: authentication failed"
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert r.status == "ready" and r.error is None and r.snapshot_id is not None


def test_analyze_enqueue_failure_rolls_back_ingest_and_cleans_snapshot(sf, store, monkeypatch):
    rid = queue_ingest(sf)
    from app import worker

    def boom(*a, **k):
        raise RuntimeError("enqueue exploded")

    monkeypatch.setattr(worker, "enqueue", boom)
    run(sf, store, AnalyzeApi(files=lib_changed()), fetcher_lib)
    assert not store.root.exists() or not any(store.root.iterdir())
    with sf() as s:
        assert s.get(PullRequestRevision, rid).status == "pending"
        assert s.scalar(sa.select(sa.func.count()).select_from(Snapshot)) == 0
    job = only_job(sf)
    assert job.status == "queued" and job.last_error == "RuntimeError"


def test_analyze_auth_error_from_get_file_fails_job_without_row(sf, store):
    rid = ingest_ready(sf, store)
    run(sf, store, AnalyzeApi(base={"lib.py": LIB_BASE}, get_error=GitHubAuthError("bad " + TOKEN)))
    job = job_of(sf, "analyze_revision")
    assert job.status == "failed" and job.attempts == 1
    assert job.last_error == "github: authentication failed"
    assert analyses(sf) == []
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert r.status == "ready" and r.error is None and r.snapshot_id is not None


def test_analyze_not_found_base_still_completes(sf, store):
    ingest_ready(sf, store)
    run(sf, store, AnalyzeApi(get_error=GitHubNotFound("gone")))
    assert job_of(sf, "analyze_revision").status == "done"
    [a] = analyses(sf)
    assert a.status == "ready" and a.stats["base_files_fetched"] == 0
