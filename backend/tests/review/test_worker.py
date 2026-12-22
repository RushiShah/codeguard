import json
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
    Finding,
    Job,
    Organization,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Review,
    RevisionAnalysis,
    Snapshot,
    SnapshotFile,
    ToolRun,
)
from app.review.github_api import ChangedFile, PullsPage, PullSummary
from app.review.jobs import enqueue
from app.review.tools.types import ContainerResult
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
        # keep the follow-up analysis and tools jobs out of the way of this ingest-only
        # scenario
        s.execute(
            sa.update(Job)
            .where(Job.kind.in_(("analyze_revision", "run_tools")))
            .values(status="done")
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


@pytest.mark.parametrize(
    ("budget", "timeout"), [(700, 100), (600, 200), (1000, 180)],
)
def test_preflight_refuses_tool_times_beyond_job_lease(budget, timeout, caplog):
    settings = Settings(
        github_token=TOKEN, tools_total_budget_seconds=budget, tool_timeout_seconds=timeout,
    )
    with caplog.at_level(logging.ERROR, logger="app.worker"):
        assert _preflight(settings) == 2
    assert len(caplog.records) == 1
    assert "TOOLS_TOTAL_BUDGET_SECONDS" in caplog.text and "900" in caplog.text
    assert TOKEN not in caplog.text


def test_preflight_allows_tool_times_just_inside_lease():
    assert _preflight(Settings(
        github_token=TOKEN, tools_total_budget_seconds=699, tool_timeout_seconds=100,
    )) == 0


def test_preflight_ignores_tool_times_when_tools_disabled():
    assert _preflight(Settings(
        github_token=TOKEN, tools_enabled=[], tools_total_budget_seconds=5000,
    )) == 0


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


def set_status(sf, kind, status):
    with sf() as s:
        s.execute(sa.update(Job).where(Job.kind == kind).values(status=status))
        s.commit()


FOLLOW_UPS = ("analyze_revision", "run_tools", "review_revision")


def ingest_ready(sf, store, keep=("analyze_revision",)):
    """Run an ingest job to success; returns the revision id. Of the three follow-up jobs
    (analyze_revision, run_tools, review_revision) only those in ``keep`` stay queued, the
    others are marked done so the next ``run`` claims a known job."""
    rid = queue_ingest(sf)
    run(sf, store, AnalyzeApi(files=lib_changed()), fetcher_lib)
    assert job_of(sf, "ingest_revision").status == "done"
    for kind in FOLLOW_UPS:
        if kind not in keep:
            set_status(sf, kind, "done")
    return rid


def kind_counts(sf):
    with sf() as s:
        return dict(s.execute(sa.select(Job.kind, sa.func.count()).group_by(Job.kind)).all())


CLOCK = datetime(2030, 1, 1, 0, 0, 7, tzinfo=timezone.utc)


@pytest.fixture
def clock(monkeypatch):
    """The worker's own clock (used for the review job's started_at, run_after and wait)."""
    from app import worker

    now = {"t": CLOCK}
    monkeypatch.setattr(worker, "_utcnow", lambda: now["t"])
    return now


def test_successful_ingest_enqueues_one_analyze_tools_and_review_job(sf, store, clock):
    rid = ingest_ready(sf, store, keep=FOLLOW_UPS)
    assert kind_counts(sf) == {
        "ingest_revision": 1, "analyze_revision": 1, "run_tools": 1, "review_revision": 1,
    }
    job = job_of(sf, "analyze_revision")
    assert job.status == "queued"
    assert job.dedupe_key == f"analyze:{rid}"
    assert job.payload == {"revision_id": str(rid)}
    job = job_of(sf, "run_tools")
    assert job.status == "queued"
    assert job.dedupe_key == f"tools:{rid}"
    assert job.payload == {"revision_id": str(rid)}
    job = job_of(sf, "review_revision")
    assert job.status == "queued"
    assert job.dedupe_key == f"review:{rid}:0"
    assert job.payload == {"revision_id": str(rid), "started_at": CLOCK.isoformat(), "n": 0}
    assert job.run_after == CLOCK + timedelta(seconds=20)


def test_reingest_of_ready_revision_does_not_enqueue_follow_up_jobs(sf, store):
    rid = ingest_ready(sf, store)
    with sf() as s:
        s.execute(sa.update(Job).values(status="done"))
        enqueue(s, "ingest_revision", str(rid), {"revision_id": str(rid)}, run_after=past())
        s.commit()
    run(sf, store, AnalyzeApi(files=lib_changed()), fetcher_lib)
    assert kind_counts(sf) == {
        "ingest_revision": 2, "analyze_revision": 1, "run_tools": 1, "review_revision": 1,
    }
    with sf() as s:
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


def test_tools_enqueue_failure_rolls_back_ingest_and_cleans_snapshot(sf, store, monkeypatch):
    rid = queue_ingest(sf)
    from app import worker

    real = worker.enqueue

    def boom_on_tools(session, kind, *a, **k):
        if kind == "run_tools":
            raise RuntimeError("enqueue exploded")
        return real(session, kind, *a, **k)

    monkeypatch.setattr(worker, "enqueue", boom_on_tools)
    run(sf, store, AnalyzeApi(files=lib_changed()), fetcher_lib)
    assert not store.root.exists() or not any(store.root.iterdir())
    with sf() as s:
        assert s.get(PullRequestRevision, rid).status == "pending"
        assert s.scalar(sa.select(sa.func.count()).select_from(Snapshot)) == 0
    job = only_job(sf)  # the analyze job was rolled back with the ingest
    assert job.status == "queued" and job.last_error == "RuntimeError"


def test_review_enqueue_failure_rolls_back_ingest_and_cleans_snapshot(sf, store, monkeypatch):
    rid = queue_ingest(sf)
    from app import worker

    real = worker.enqueue
    kinds = []

    def boom_on_review(session, kind, *a, **k):
        kinds.append(kind)
        if kind == "review_revision":
            raise RuntimeError("enqueue exploded")
        return real(session, kind, *a, **k)

    monkeypatch.setattr(worker, "enqueue", boom_on_review)
    run(sf, store, AnalyzeApi(files=lib_changed()), fetcher_lib)
    assert kinds == ["analyze_revision", "run_tools", "review_revision"]
    assert not store.root.exists() or not any(store.root.iterdir())
    with sf() as s:
        assert s.get(PullRequestRevision, rid).status == "pending"
        assert s.scalar(sa.select(sa.func.count()).select_from(Snapshot)) == 0
    job = only_job(sf)  # the analyze and tools jobs were rolled back with the ingest
    assert job.status == "queued" and job.last_error == "RuntimeError"


# ---- run_tools ----

RUFF_APP = json.dumps([{
    "cell": None, "code": "F821", "filename": "/src/app.py", "fix": None,
    "location": {"column": 12, "row": 5}, "end_location": {"column": 18, "row": 5},
    "message": "Undefined name `helper`", "noqa_row": 5,
    "url": "https://docs.astral.sh/ruff/rules/undefined-name",
}]).encode()
RUFF_A = json.dumps([{
    "cell": None, "code": "F821", "filename": "/src/a.py", "fix": None,
    "location": {"column": 1, "row": 2}, "end_location": {"column": 2, "row": 2},
    "message": "Undefined name `b`", "noqa_row": 2,
    "url": "https://docs.astral.sh/ruff/rules/undefined-name",
}]).encode()


class ToolsRun:
    """Fake container runner keyed by image; records the images it was asked for."""

    def __init__(self, results=None, error=None):
        self.results = dict(results or {})
        self.error = error
        self.images = []

    def __call__(self, spec, settings):
        self.images.append(spec.image)
        if self.error is not None:
            raise self.error
        return self.results.get(spec.image, ContainerResult("unavailable", None, b"", 1))


def use_tools_run(monkeypatch, fake):
    from app import worker
    from app.review.tools.runner import run_tools as real_run_tools

    calls = []

    def wrapper(session, store, revision, settings):
        calls.append(revision.id)
        real_run_tools(session, store, revision, settings, run=fake)

    monkeypatch.setattr(worker, "run_tools", wrapper)
    return calls


def tools_ready(sf, store):
    """Ingest to ready with only the run_tools follow-up job left queued."""
    return ingest_ready(sf, store, keep=("run_tools",))


def tool_rows(sf, rid):
    with sf() as s:
        runs = {
            r.tool: (r.status, r.error, r.findings_total, r.findings_stored)
            for r in s.scalars(sa.select(ToolRun).where(ToolRun.revision_id == rid))
        }
        found = [
            (f.tool, f.rule_id, f.path, f.start_line, f.in_diff)
            for f in s.scalars(
                sa.select(Finding).where(Finding.revision_id == rid).order_by(Finding.path)
            )
        ]
    return runs, found


def test_tools_job_stores_findings_and_failures_without_failing(sf, store, monkeypatch):
    rid = tools_ready(sf, store)
    s = Settings()
    fake = ToolsRun({
        s.ruff_image: ContainerResult("ok", 1, RUFF_APP, 30),
        s.semgrep_image: ContainerResult("timeout", None, b"", 9),
    })
    use_tools_run(monkeypatch, fake)
    api = FakeApi(error=AssertionError("the tools job must not call GitHub"))
    out, seen = run(sf, store, api)
    assert out is True and seen == []  # no GitHub API client is created
    job = job_of(sf, "run_tools")
    assert job.status == "done" and job.attempts == 1 and job.last_error is None
    assert fake.images == [s.semgrep_image, s.gitleaks_image, s.ruff_image]
    runs, found = tool_rows(sf, rid)
    assert runs == {
        "semgrep": ("timeout", "tool timed out", 0, 0),
        "gitleaks": (
            "unavailable",
            f"docker or the tool image is not available: run docker pull {s.gitleaks_image}",
            0, 0,
        ),
        "ruff": ("ok", None, 1, 1),
    }
    assert found == [("ruff", "ruff:F821", "app.py", 5, False)]


def test_tools_finding_on_changed_lines_is_in_diff(sf, store, monkeypatch):
    rid = queue_ingest(sf)
    run(sf, store, FakeApi(files=changed()))  # a.py lines 2-3 added
    set_status(sf, "analyze_revision", "done")
    result = ContainerResult("ok", 1, RUFF_A, 3)
    use_tools_run(monkeypatch, ToolsRun({Settings().ruff_image: result}))
    run(sf, store)
    assert job_of(sf, "run_tools").status == "done"
    assert tool_rows(sf, rid)[1] == [("ruff", "ruff:F821", "a.py", 2, True)]


def test_tools_docker_unavailable_finishes_job_done(sf, store, monkeypatch):
    rid = tools_ready(sf, store)
    use_tools_run(monkeypatch, ToolsRun())  # every tool: docker unavailable
    run(sf, store)
    job = job_of(sf, "run_tools")
    assert job.status == "done" and job.attempts == 1 and job.last_error is None
    runs, found = tool_rows(sf, rid)
    assert found == [] and set(runs) == {"semgrep", "gitleaks", "ruff"}
    assert {r[0] for r in runs.values()} == {"unavailable"}
    assert all(
        r[1].startswith("docker or the tool image is not available: run docker pull ")
        for r in runs.values()
    )


def test_tools_unexpected_error_retries_without_rows(sf, store, monkeypatch):
    rid = tools_ready(sf, store)
    use_tools_run(monkeypatch, ToolsRun(error=RuntimeError("daemon exploded " + TOKEN)))
    run(sf, store)
    job = job_of(sf, "run_tools")
    assert job.status == "queued" and job.attempts == 1 and job.last_error == "RuntimeError"
    assert tool_rows(sf, rid) == ({}, [])
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert r.status == "ready" and r.error is None and r.snapshot_id is not None


def test_exhausted_tools_job_fails_without_touching_revision(sf, store, monkeypatch):
    rid = tools_ready(sf, store)
    with sf() as s:
        s.scalars(sa.select(Job).where(Job.kind == "run_tools")).one().max_attempts = 1
        s.commit()
    use_tools_run(monkeypatch, ToolsRun(error=RuntimeError("x")))
    run(sf, store)
    assert job_of(sf, "run_tools").status == "failed"
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert (r.status, r.error) == ("ready", None) and r.snapshot_id is not None


@pytest.mark.parametrize("case", ["missing", "pending", "disabled", "bad-id"])
def test_tools_job_noop(sf, store, monkeypatch, case):
    fake = ToolsRun()
    calls = use_tools_run(monkeypatch, fake)
    if case == "disabled":
        rid = tools_ready(sf, store)
        with sf() as s:
            rev = s.get(PullRequestRevision, rid)
            pr = s.get(PullRequest, rev.pull_request_id)
            s.get(Project, pr.project_id).review_enabled = False
            s.commit()
    else:
        with sf() as s:
            if case == "missing":
                rid = "00000000-0000-0000-0000-000000000001"
            elif case == "bad-id":
                rid = "not-a-uuid"
            else:
                rid = str(seed_revision(s, status="pending").id)
            enqueue(s, "run_tools", f"tools:{rid}", {"revision_id": rid}, run_after=past())
            s.commit()
    assert run(sf, store)[0] is True
    assert job_of(sf, "run_tools").status == "done"
    assert calls == [] and fake.images == []
    with sf() as s:
        assert s.scalar(sa.select(sa.func.count()).select_from(ToolRun)) == 0


def test_tools_worst_case_duration_fits_in_job_lease():
    """The tools job keeps its lease while the containers run. The last tool starts before
    the budget is used up and may then take its own timeout plus the sandbox's bounded
    teardown (about 100 s). That must end before claim_next treats the job as stale."""
    from app import worker

    s = Settings()
    teardown = 100
    assert s.tools_total_budget_seconds + s.tool_timeout_seconds + teardown < worker.JOB_LEASE_S


def test_run_one_claims_with_the_job_lease(sf, store, monkeypatch):
    from app import worker

    seen = []
    real = worker.claim_next

    def spy(session, **kw):
        seen.append(kw.get("lock_timeout_s"))
        return real(session, **kw)

    monkeypatch.setattr(worker, "claim_next", spy)
    run(sf, store)
    assert seen == [worker.JOB_LEASE_S]


# ---- review_revision ----

ALL_TOOLS = ("semgrep", "gitleaks", "ruff")
AFTER_START = CLOCK + timedelta(seconds=25)  # the first review job is due at CLOCK + 20 s


def use_review(monkeypatch, real=False):
    """Record the worker's review calls; ``real`` runs the real review_revision (no
    provider: callers pass settings with a blank AI_PROVIDER)."""
    from app import worker
    from app.review.reviewer import ReviewOutcome
    from app.review.reviewer import review_revision as real_review

    calls = []

    def recorder(session, store, revision, settings, **kw):
        calls.append(revision.id)
        if real:
            return real_review(session, store, revision, settings, **kw)
        return ReviewOutcome("done")

    monkeypatch.setattr(worker, "review_revision", recorder)
    return calls


def review_ready(sf, store):
    """Ingest to ready with only the first review_revision job left queued."""
    return ingest_ready(sf, store, keep=("review_revision",))


def add_inputs(sf, rid, analysis=True, tools=ALL_TOOLS):
    with sf() as s:
        rev = s.get(PullRequestRevision, rid)
        if analysis:
            s.add(RevisionAnalysis(
                organization_id=rev.organization_id, revision_id=rid, status="ready",
                error=None, risk_level="low", risk_reasons=[], changed_symbols=[],
                impacts=[], stats={},
            ))
        for tool in tools:
            s.add(ToolRun(
                organization_id=rev.organization_id, revision_id=rid, tool=tool, status="ok",
                version=None, duration_ms=1, findings_total=0, findings_stored=0, error=None,
            ))
        s.commit()


def review_jobs(sf):
    with sf() as s:
        return list(s.scalars(
            sa.select(Job).where(Job.kind == "review_revision").order_by(Job.run_after)
        ))


def run_review(sf, store, clock, at, **kw):
    clock["t"] = at
    api = FakeApi(error=AssertionError("the review job must not call GitHub"))
    out, seen = run(sf, store, api, now=at, **kw)
    assert out is True and seen == []  # no GitHub API client is created
    return out


def test_review_job_runs_when_inputs_are_complete(sf, store, monkeypatch, clock):
    rid = review_ready(sf, store)
    add_inputs(sf, rid)
    calls = use_review(monkeypatch)
    run_review(sf, store, clock, AFTER_START)
    assert calls == [rid]
    [job] = review_jobs(sf)
    assert job.status == "done" and job.attempts == 1 and job.last_error is None


@pytest.mark.parametrize(
    ("analysis", "tools", "enabled"),
    [
        (False, ALL_TOOLS, list(ALL_TOOLS)),  # analysis missing
        (True, ("semgrep", "ruff"), list(ALL_TOOLS)),  # one tool run missing
        (True, (), list(ALL_TOOLS)),  # no tool runs yet
        # as many rows as enabled tools, but not the enabled names: ruff is still missing
        (True, ("semgrep", "gitleaks"), ["semgrep", "ruff"]),
    ],
)
def test_review_job_waits_for_missing_inputs(
    sf, store, monkeypatch, clock, analysis, tools, enabled
):
    rid = review_ready(sf, store)
    add_inputs(sf, rid, analysis=analysis, tools=tools)
    calls = use_review(monkeypatch)
    run_review(sf, store, clock, AFTER_START,
               settings=Settings(github_token=TOKEN, tools_enabled=enabled))
    assert calls == []
    first, successor = review_jobs(sf)
    assert first.status == "done" and first.dedupe_key == f"review:{rid}:0"
    assert successor.status == "queued" and successor.attempts == 0
    assert successor.dedupe_key == f"review:{rid}:1"
    assert successor.payload == {
        "revision_id": str(rid), "started_at": CLOCK.isoformat(), "n": 1,
    }
    assert successor.run_after == AFTER_START + timedelta(seconds=30)
    with sf() as s:
        assert s.scalar(sa.select(sa.func.count()).select_from(Review)) == 0


def test_review_successor_increments_again_then_runs_once_inputs_arrive(
    sf, store, monkeypatch, clock
):
    rid = review_ready(sf, store)
    calls = use_review(monkeypatch)
    run_review(sf, store, clock, AFTER_START)
    at = AFTER_START + timedelta(seconds=30)
    run_review(sf, store, clock, at)
    assert calls == []
    jobs = review_jobs(sf)
    assert [j.dedupe_key for j in jobs] == [f"review:{rid}:{n}" for n in range(3)]
    assert [j.status for j in jobs] == ["done", "done", "queued"]
    assert jobs[2].payload == {"revision_id": str(rid), "started_at": CLOCK.isoformat(), "n": 2}
    assert jobs[2].run_after == at + timedelta(seconds=30)

    add_inputs(sf, rid)
    run_review(sf, store, clock, at + timedelta(seconds=30))
    assert calls == [rid]
    assert [j.status for j in review_jobs(sf)] == ["done", "done", "done"]


def test_review_runs_with_incomplete_inputs_once_the_wait_is_over(
    sf, store, monkeypatch, clock
):
    rid = review_ready(sf, store)
    add_inputs(sf, rid, analysis=False, tools=("ruff",))
    calls = use_review(monkeypatch, real=True)
    cfg = Settings(github_token=TOKEN, ai_provider="", review_wait_seconds=600)
    # One second before the deadline it still waits.
    run_review(sf, store, clock, CLOCK + timedelta(seconds=599), settings=cfg)
    assert calls == []
    with sf() as s:
        s.execute(sa.update(Job).where(Job.kind == "review_revision", Job.status == "queued")
                  .values(run_after=past()))
        s.commit()
    run_review(sf, store, clock, CLOCK + timedelta(seconds=600), settings=cfg)
    assert calls == [rid]
    assert [j.status for j in review_jobs(sf)] == ["done", "done"]
    with sf() as s:
        [review] = s.scalars(sa.select(Review)).all()
        assert review.revision_id == rid
        assert review.inputs_incomplete is True and review.ai_status == "disabled"


def test_review_does_not_wait_for_tools_when_tools_are_disabled(sf, store, monkeypatch, clock):
    rid = review_ready(sf, store)
    add_inputs(sf, rid, tools=())
    calls = use_review(monkeypatch)
    run_review(sf, store, clock, AFTER_START,
               settings=Settings(github_token=TOKEN, tools_enabled=[]))
    assert calls == [rid] and len(review_jobs(sf)) == 1


def replace_review_job(sf, rid, payload):
    with sf() as s:
        s.execute(sa.update(Job).where(Job.kind == "review_revision").values(status="done"))
        enqueue(s, "review_revision", f"review:{rid}:x", payload, run_after=past())
        s.commit()


@pytest.mark.parametrize(
    "started_at",
    ["missing", None, "", "not a date", 12345, ["2030-01-01"],
     (CLOCK + timedelta(hours=1)).isoformat()],  # in the future: not trusted, run now
)
def test_review_with_bad_started_at_runs_now(sf, store, monkeypatch, clock, started_at):
    rid = review_ready(sf, store)  # no inputs at all
    payload = {"revision_id": str(rid), "n": 0}
    if started_at != "missing":
        payload["started_at"] = started_at
    replace_review_job(sf, rid, payload)
    calls = use_review(monkeypatch)
    run_review(sf, store, clock, AFTER_START)
    assert calls == [rid]
    assert {j.status for j in review_jobs(sf)} == {"done"}


def test_review_naive_started_at_is_utc(sf, store, monkeypatch, clock):
    rid = review_ready(sf, store)
    naive = CLOCK.replace(tzinfo=None).isoformat()
    replace_review_job(sf, rid, {"revision_id": str(rid), "started_at": naive, "n": 4})
    calls = use_review(monkeypatch)
    run_review(sf, store, clock, AFTER_START)
    assert calls == []
    successor = review_jobs(sf)[-1]
    assert successor.dedupe_key == f"review:{rid}:5"
    assert successor.payload == {"revision_id": str(rid), "started_at": naive, "n": 5}


@pytest.mark.parametrize("n", ["x", None, "3", -1, True, 2.5, "missing"])
def test_review_bad_n_runs_now(sf, store, monkeypatch, clock, n):
    # A bad n is treated as an expired wait: resetting it could re-use the job's own key.
    rid = review_ready(sf, store)  # no inputs at all
    with sf() as s:
        s.execute(sa.update(Job).where(Job.kind == "review_revision").values(status="done"))
        payload = {"revision_id": str(rid), "started_at": CLOCK.isoformat()}
        if n != "missing":
            payload["n"] = n
        enqueue(s, "review_revision", f"review:{rid}:1", payload, run_after=past())
        s.commit()
    calls = use_review(monkeypatch)
    run_review(sf, store, clock, AFTER_START)
    assert calls == [rid]
    jobs = review_jobs(sf)
    assert {j.status for j in jobs} == {"done"} and len(jobs) == 2  # no successor


@pytest.mark.parametrize(
    ("tools", "enabled", "waits", "incomplete"),
    [
        # an unknown name never gets a tool run: it is not waited for nor missing
        (ALL_TOOLS, [*ALL_TOOLS, "eslint"], False, False),
        (ALL_TOOLS, ["eslint"], False, False),
        # a known, enabled tool without a run is waited for
        (("semgrep",), ["semgrep", "ruff", "eslint"], True, True),
        ((), [], False, False),
    ],
)
def test_worker_wait_and_reviewer_agree_on_missing_inputs(
    sf, store, monkeypatch, clock, tools, enabled, waits, incomplete
):
    rid = review_ready(sf, store)
    add_inputs(sf, rid, tools=tools)
    calls = use_review(monkeypatch, real=True)
    cfg = Settings(github_token=TOKEN, ai_provider="", tools_enabled=enabled)
    run_review(sf, store, clock, AFTER_START, settings=cfg)
    assert (calls == []) is waits
    if waits:  # once the wait is over the reviewer records the same gap
        with sf() as s:
            s.execute(sa.update(Job).where(Job.status == "queued").values(run_after=past()))
            s.commit()
        run_review(sf, store, clock, CLOCK + timedelta(seconds=900), settings=cfg)
        assert calls == [rid]
    with sf() as s:
        [review] = s.scalars(sa.select(Review)).all()
        assert review.inputs_incomplete is incomplete


def test_review_successor_dedupe_hit_is_fine(sf, store, monkeypatch, clock):
    rid = review_ready(sf, store)
    with sf() as s:
        enqueue(s, "review_revision", f"review:{rid}:1", {"revision_id": str(rid)},
                run_after=CLOCK + timedelta(hours=1))
        s.commit()
    calls = use_review(monkeypatch)
    run_review(sf, store, clock, AFTER_START)
    assert calls == []
    jobs = review_jobs(sf)
    assert [(j.dedupe_key, j.status) for j in jobs] == [
        (f"review:{rid}:0", "done"), (f"review:{rid}:1", "queued"),
    ]
    assert jobs[1].payload == {"revision_id": str(rid)}  # the existing job, untouched


@pytest.mark.parametrize("case", ["missing", "pending", "disabled", "bad-id", "no-id"])
def test_review_job_noop(sf, store, monkeypatch, clock, case):
    calls = use_review(monkeypatch)
    if case == "disabled":
        rid = review_ready(sf, store)
        with sf() as s:
            rev = s.get(PullRequestRevision, rid)
            pr = s.get(PullRequest, rev.pull_request_id)
            s.get(Project, pr.project_id).review_enabled = False
            s.commit()
    else:
        with sf() as s:
            if case == "missing":
                rid = "00000000-0000-0000-0000-000000000001"
            elif case in ("bad-id", "no-id"):
                rid = "not-a-uuid"
            else:
                rid = str(seed_revision(s, status="pending").id)
            payload = {"started_at": CLOCK.isoformat(), "n": 0}
            if case != "no-id":
                payload["revision_id"] = rid
            enqueue(s, "review_revision", f"review:{rid}:0", payload, run_after=past())
            s.commit()
    run_review(sf, store, clock, AFTER_START)
    assert calls == []
    [job] = review_jobs(sf)  # finished, and no successor queued
    assert job.status == "done" and job.last_error is None


def test_review_unexpected_error_retries(sf, store, monkeypatch, clock):
    rid = review_ready(sf, store)
    add_inputs(sf, rid)
    from app import worker

    def boom(*a, **k):
        raise RuntimeError("provider exploded " + TOKEN)

    monkeypatch.setattr(worker, "review_revision", boom)
    run_review(sf, store, clock, AFTER_START)
    [job] = review_jobs(sf)
    assert job.status == "queued" and job.attempts == 1 and job.last_error == "RuntimeError"
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        assert (r.status, r.error) == ("ready", None)


def test_review_handler_is_registered():
    from app import worker

    assert worker._HANDLERS["review_revision"] is worker._handle_review


def test_conftest_stub_replaces_the_review_by_default():
    from app import worker
    from app.review import reviewer

    assert worker.review_revision is not reviewer.review_revision


# ---- preflight: AI call within the job lease ----

def ai_settings(**kw):
    kw.setdefault("github_token", TOKEN)
    kw.setdefault("ai_provider", "anthropic")
    return Settings(**kw)


@pytest.mark.parametrize(
    ("timeout", "retries"), [(420, 1), (300, 2), (840, 0), (1000, 1)],
)
def test_preflight_refuses_ai_times_beyond_job_lease(timeout, retries, caplog):
    settings = ai_settings(ai_timeout_seconds=timeout, ai_max_retries=retries)
    with caplog.at_level(logging.ERROR, logger="app.worker"):
        assert _preflight(settings) == 2
    assert len(caplog.records) == 1
    assert "AI_TIMEOUT_SECONDS" in caplog.text and "AI_MAX_RETRIES" in caplog.text
    assert "900" in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize(("timeout", "retries"), [(300, 1), (419, 1), (839, 0)])
def test_preflight_allows_ai_times_inside_job_lease(timeout, retries):
    assert _preflight(ai_settings(ai_timeout_seconds=timeout, ai_max_retries=retries)) == 0


def test_preflight_default_ai_times_fit_in_job_lease():
    fields = Settings.model_fields
    timeout = fields["ai_timeout_seconds"].default
    retries = fields["ai_max_retries"].default
    assert (timeout, retries) == (300, 1)
    assert timeout * (retries + 1) + 60 == 660 < 900
    assert _preflight(ai_settings(ai_timeout_seconds=timeout, ai_max_retries=retries)) == 0


@pytest.mark.parametrize("provider", ["", "   "])
def test_preflight_ignores_ai_times_when_ai_disabled(provider):
    assert _preflight(ai_settings(ai_provider=provider, ai_timeout_seconds=5000)) == 0


# ---- post_review ----

PHASH = "c" * 64


def queue_post(sf, payload=None, rid=None):
    """A ready revision and a post_review job for it; returns the revision id."""
    with sf() as s:
        if rid is None:
            r = seed_revision(s, status="ready")
            rid = r.id
            pr_id = r.pull_request_id
        else:
            pr_id = s.get(PullRequestRevision, rid).pull_request_id
        if payload is None:
            payload = {"revision_id": str(rid), "preview_hash": PHASH, "inline_ids": []}
        enqueue(s, "post_review", f"post:{pr_id}", payload, run_after=past())
        s.commit()
    return rid


def use_post(monkeypatch, result=None, error=None):
    """Replace the worker's post_review; records (revision id, api, hash, inline ids)."""
    from app import worker
    from app.review.post.poster import PostResult

    calls = []

    def fake(session, revision, api, settings, *, approved_hash, inline_ids):
        calls.append((revision.id, api, approved_hash, inline_ids))
        if error is not None:
            raise error
        return result or PostResult("created", 0, 0, 0)

    monkeypatch.setattr(worker, "post_review", fake)
    return calls


class ClosingApi(FakeApi):
    closed = 0

    def close(self):
        self.closed += 1


def post_job(sf):
    return job_of(sf, "post_review")


def revision_state(sf, rid):
    with sf() as s:
        r = s.get(PullRequestRevision, rid)
        return r.status, r.error, r.snapshot_id


def test_post_handler_is_registered():
    from app import worker

    assert worker._HANDLERS["post_review"] is worker._handle_post


def test_conftest_stub_replaces_post_review_by_default():
    from app import worker
    from app.review.post import poster

    assert worker.post_review is not poster.post_review


def test_conftest_post_stub_writes_nothing(sf, store):
    queue_post(sf)
    api = ClosingApi(error=AssertionError("the stub must not call GitHub"))
    run(sf, store, api)
    job = post_job(sf)
    assert (job.status, job.attempts, job.last_error) == ("done", 1, None)


def test_post_job_calls_post_review_with_the_payload(sf, store, monkeypatch):
    import uuid as _uuid

    ids = [str(_uuid.uuid4()), str(_uuid.uuid4())]
    with sf() as s:
        r = seed_revision(s, status="ready")
        rid = r.id
        s.commit()
    queue_post(sf, {"revision_id": str(rid), "preview_hash": PHASH, "inline_ids": ids}, rid)
    calls = use_post(monkeypatch)
    api = ClosingApi()
    out, seen = run(sf, store, api)
    assert out is True and seen == [TOKEN]
    [(got_rid, got_api, got_hash, got_ids)] = calls
    assert got_rid == rid and got_api is api and got_hash == PHASH
    assert sorted(map(str, got_ids)) == sorted(ids)
    assert all(isinstance(i, _uuid.UUID) for i in got_ids)
    assert api.closed == 1
    job = post_job(sf)
    assert (job.status, job.attempts, job.last_error) == ("done", 1, None)
    assert revision_state(sf, rid) == ("ready", None, None)


def _refusals():
    from app.review.post.poster import REFUSAL_MESSAGES

    return sorted(REFUSAL_MESSAGES)


@pytest.mark.parametrize("slug", _refusals())
def test_post_refusal_fails_without_retry_with_fixed_message(sf, store, monkeypatch, slug):
    from app.review.post.poster import REFUSAL_MESSAGES, PostRefused

    rid = queue_post(sf)
    use_post(monkeypatch, error=PostRefused(slug))
    run(sf, store, ClosingApi())
    job = post_job(sf)
    assert (job.status, job.attempts) == ("failed", 1)
    assert job.last_error == REFUSAL_MESSAGES[slug]
    assert job.locked_at is None
    assert revision_state(sf, rid) == ("ready", None, None)


def _final_post_errors():
    from sqlalchemy.exc import NoResultFound, OperationalError

    from app.review.github_api import GitHubPermissionDenied, GitHubRejected

    return [
        (GitHubPermissionDenied("denied " + TOKEN), "github: write permission missing"),
        (GitHubAuthError("bad " + TOKEN), "github: authentication failed"),
        (GitHubRejected("422 " + TOKEN), "github: rejected"),
        (ValueError("body too long " + TOKEN), "github: rejected"),
        (GitHubNotFound("gone " + TOKEN), "github: not found"),
        (LookupError("no review " + TOKEN), "not found"),
        (NoResultFound("no row " + TOKEN), "not found"),
        (RuntimeError("boom " + TOKEN), "internal error"),
        (OperationalError("UPDATE x", {}, Exception("db gone " + TOKEN)), "internal error"),
        (TypeError("x " + TOKEN), "internal error"),
    ]


@pytest.mark.parametrize(("exc", "text"), _final_post_errors())
def test_post_permanent_errors_fail_without_retry(sf, store, monkeypatch, exc, text):
    rid = queue_post(sf)
    use_post(monkeypatch, error=exc)
    run(sf, store, ClosingApi())
    job = post_job(sf)
    assert (job.status, job.attempts, job.last_error) == ("failed", 1, text)
    assert job.max_attempts == 3  # left alone
    assert revision_state(sf, rid) == ("ready", None, None)


@pytest.mark.parametrize(
    ("exc", "text"),
    [(GitHubRateLimited("x " + TOKEN), "github: rate limited"),
     (GitHubUnavailable("x " + TOKEN), "github: unavailable")],
)
def test_post_transient_errors_retry_with_backoff(sf, store, monkeypatch, exc, text):
    rid = queue_post(sf)
    use_post(monkeypatch, error=exc)
    before = datetime.now(timezone.utc)
    run(sf, store, ClosingApi())
    job = post_job(sf)
    assert (job.status, job.attempts, job.last_error) == ("queued", 1, text)
    assert job.run_after >= before + timedelta(seconds=119)
    assert TOKEN not in job.last_error
    assert revision_state(sf, rid) == ("ready", None, None)


def test_post_transient_errors_fail_once_attempts_are_exhausted(sf, store, monkeypatch):
    rid = queue_post(sf)
    with sf() as s:
        s.scalars(sa.select(Job)).one().max_attempts = 1
        s.commit()
    use_post(monkeypatch, error=GitHubRateLimited("x"))
    run(sf, store, ClosingApi())
    job = post_job(sf)
    assert (job.status, job.attempts, job.last_error) == ("failed", 1, "github: rate limited")
    assert revision_state(sf, rid) == ("ready", None, None)


def test_post_job_for_missing_revision_fails_not_found(sf, store, monkeypatch):
    import uuid as _uuid

    with sf() as s:
        seed_project(s)
        enqueue(s, "post_review", "post:x", {
            "revision_id": str(_uuid.uuid4()), "preview_hash": PHASH, "inline_ids": [],
        }, run_after=past())
        s.commit()
    calls = use_post(monkeypatch)
    out, seen = run(sf, store, ClosingApi())
    assert out is True and calls == [] and seen == []
    job = post_job(sf)
    assert (job.status, job.attempts, job.last_error) == ("failed", 1, "not found")


def _bad_payloads():
    import uuid as _uuid

    rid = "REV"
    ok = str(_uuid.uuid4())
    return [
        {"preview_hash": PHASH, "inline_ids": []},
        {"revision_id": None, "preview_hash": PHASH, "inline_ids": []},
        {"revision_id": 5, "preview_hash": PHASH, "inline_ids": []},
        {"revision_id": "not-a-uuid", "preview_hash": PHASH, "inline_ids": []},
        {"revision_id": rid, "inline_ids": []},
        {"revision_id": rid, "preview_hash": 5, "inline_ids": []},
        {"revision_id": rid, "preview_hash": "c" * 63, "inline_ids": []},
        {"revision_id": rid, "preview_hash": "g" * 64, "inline_ids": []},
        {"revision_id": rid, "preview_hash": PHASH},
        {"revision_id": rid, "preview_hash": PHASH, "inline_ids": None},
        {"revision_id": rid, "preview_hash": PHASH, "inline_ids": ok},
        {"revision_id": rid, "preview_hash": PHASH, "inline_ids": [ok, "nope"]},
        {"revision_id": rid, "preview_hash": PHASH, "inline_ids": [ok, 7]},
        {"revision_id": rid, "preview_hash": PHASH,
         "inline_ids": [str(_uuid.uuid4()) for _ in range(101)]},
    ]


@pytest.mark.parametrize("payload", _bad_payloads())
def test_post_bad_payload_fails_without_retry(sf, store, monkeypatch, payload):
    with sf() as s:
        r = seed_revision(s, status="ready")
        rid = r.id
        s.commit()
    payload = {k: (str(rid) if v == "REV" else v) for k, v in payload.items()}
    queue_post(sf, payload, rid)
    calls = use_post(monkeypatch)
    out, seen = run(sf, store, ClosingApi())
    assert out is True and calls == [] and seen == []
    job = post_job(sf)
    assert (job.status, job.attempts, job.last_error) == ("failed", 1, "bad payload")
    assert revision_state(sf, rid) == ("ready", None, None)


def test_post_payload_with_100_ids_is_accepted(sf, store, monkeypatch):
    import uuid as _uuid

    with sf() as s:
        r = seed_revision(s, status="ready")
        rid = r.id
        s.commit()
    ids = [str(_uuid.uuid4()) for _ in range(100)]
    queue_post(sf, {"revision_id": str(rid), "preview_hash": PHASH, "inline_ids": ids}, rid)
    calls = use_post(monkeypatch)
    run(sf, store, ClosingApi())
    assert len(calls) == 1 and len(calls[0][3]) == 100
    assert post_job(sf).status == "done"


def test_post_classification_does_not_change_other_kinds():
    from sqlalchemy.exc import NoResultFound, OperationalError

    from app.review.github_api import GitHubRejected
    from app.worker import _classify

    assert _classify(ValueError("x"))[0] == "ValueError"
    assert _classify(LookupError("x"))[0] == "LookupError"
    assert _classify(NoResultFound("x"))[0] == "NoResultFound"
    assert _classify(GitHubNotFound("x"))[2] is False
    assert _classify(GitHubRejected("x"))[:1] == ("ingest: failed",)
    assert _classify(RuntimeError("x")) == ("RuntimeError", "ingest: failed", False)
    db = OperationalError("UPDATE x", {}, Exception("gone"))
    assert _classify(db) == ("OperationalError", "ingest: failed", False)
    for kind in ("poll_project", "ingest_revision", "analyze_revision", "run_tools",
                 "review_revision"):
        assert _classify(RuntimeError("x"), kind) == ("RuntimeError", "ingest: failed", False)
        assert _classify(db, kind)[2] is False
        assert _classify(ValueError("x"), kind)[0] == "ValueError"
    # post_review: the retry classes stay retryable; everything else is final.
    assert _classify(GitHubRateLimited("x"), "post_review") == (
        "github: rate limited", "github: rate limited", False)
    assert _classify(GitHubUnavailable("x"), "post_review")[2] is False
    assert _classify(GitHubAuthError("x"), "post_review")[0] == (
        "github: authentication failed")
    assert _classify(RuntimeError("x"), "post_review")[:1] == ("internal error",)
    assert _classify(db, "post_review")[2] is True


def test_worker_announces_enabled_github_posting(caplog):
    from app.worker import _announce

    with caplog.at_level(logging.INFO, logger="app.worker"):
        _announce(Settings(github_token=TOKEN, github_write_enabled=True))
    assert [r.getMessage() for r in caplog.records] == ["GitHub posting is ENABLED"]
    assert TOKEN not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.worker"):
        _announce(Settings(github_token=TOKEN, github_write_enabled=False))
    assert caplog.records == []


def test_post_commit_failure_after_handler_is_final(sf, store, monkeypatch):
    """A database error at the job's commit (after GitHub writes) must not retry: a retry
    would post the inline comments again with no human action."""
    from sqlalchemy.exc import OperationalError

    from app import worker

    rid = queue_post(sf)
    use_post(monkeypatch)

    def broken_complete(session, job):
        raise OperationalError("UPDATE jobs", {}, Exception("db gone " + TOKEN))

    monkeypatch.setattr(worker, "complete", broken_complete)
    run(sf, store, ClosingApi())
    job = post_job(sf)
    assert (job.status, job.attempts, job.last_error) == ("failed", 1, "internal error")
    assert revision_state(sf, rid) == ("ready", None, None)


# ---- stale running jobs found with an otherwise empty queue (run_one commits marks) ----

def stale_running(sf, kind, key, payload=None, attempts=1, max_attempts=3):
    with sf() as s:
        seed_project(s, name=f"p-{key}", enabled=False)
        job = enqueue(s, kind, key, payload or {}, run_after=past())
        job.status = "running"
        job.attempts = attempts
        job.max_attempts = max_attempts
        job.locked_at = NOW - timedelta(hours=1)
        s.commit()
        return job.id


def job_row(sf, jid):
    with sf() as s:
        return s.get(Job, jid)


def test_stale_post_job_with_empty_queue_is_marked_interrupted_and_persists(sf, store):
    jid = stale_running(sf, "post_review", "post:pr-x")
    out, seen = run(sf, store, ClosingApi(error=AssertionError("must not run")))
    assert out is False and seen == []
    job = job_row(sf, jid)
    assert (job.status, job.last_error, job.locked_at, job.attempts) == (
        "failed", "interrupted", None, 1)
    # The per-pull-request slot is free: a new approval can be queued.
    with sf() as s:
        assert enqueue(s, "post_review", "post:pr-x", {}) is not None
        s.commit()
    # A second pass leaves the failed job alone.
    assert run(sf, store)[0] is True  # the new job runs (conftest stub)
    assert job_row(sf, jid).status == "failed"


def test_stale_exhausted_job_with_empty_queue_persists_its_failure(sf, store):
    jid = stale_running(sf, "poll_project", "exhausted", attempts=3, max_attempts=3)
    out, _ = run(sf, store)
    assert out is False
    job = job_row(sf, jid)
    assert (job.status, job.last_error, job.locked_at) == (
        "failed", "lock timeout, attempts exhausted", None)


def test_stale_job_with_attempts_left_is_still_reclaimed_and_run(sf, store):
    with sf() as s:
        p = seed_project(s, enabled=False)
        job = enqueue(s, "poll_project", str(p.id), {"project_id": str(p.id)},
                      run_after=past())
        job.status, job.attempts, job.locked_at = "running", 1, NOW - timedelta(hours=1)
        s.commit()
        jid = job.id
    out, _ = run(sf, store, FakeApi(error=AssertionError("disabled project: no call")))
    assert out is True
    job = job_row(sf, jid)
    assert (job.status, job.attempts, job.last_error) == ("done", 2, None)


# ---- suggest_standards ----

SUGGEST_PY = "".join(f"def f_{i}(a: int) -> int:\n    return a + {i}\n" for i in range(20))


def queue_suggest(sf, store, privacy="full_ai", with_snapshot=True):
    """A project with a ready snapshot (one python file) and a queued suggest job."""
    with sf() as s:
        p = seed_project(s)
        p.privacy_mode = privacy
        if with_snapshot:
            snap = Snapshot(
                organization_id=p.organization_id, project_id=p.id, source_ref="x",
                status="ready", stack={"ecosystems": ["python"], "frameworks": []},
            )
            s.add(snap)
            s.flush()
            data = SUGGEST_PY.encode()
            s.add(SnapshotFile(organization_id=p.organization_id, snapshot_id=snap.id,
                               path="app/main.py", size_bytes=len(data), sha256="0" * 64,
                               is_binary=False))
            store.put(snap.id, "app/main.py", data)
        enqueue(s, "suggest_standards", f"suggest:{p.id}", {"project_id": str(p.id)},
                run_after=past())
        s.commit()
        return p.id


def use_fake_provider(monkeypatch, response=None, error=None):
    from app.review.ai import provider
    from app.review.ai.types import LLMResponse
    from tests.review.ai.conftest import FakeProvider

    if response is None and error is None:
        response = LLMResponse(
            data={"rules": [{
                "key": "type-hints", "title": "Use type hints", "severity": "low",
                "guidance": "Annotate parameters and return values.",
                "why_from_code": "app/main.py annotates every function",
            }]},
            model="fake-model", input_tokens=10, output_tokens=5,
        )
    fake = FakeProvider(response, error)
    monkeypatch.setattr(provider, "get_provider", fake.factory)
    return fake


def suggest_rows(sf, pid):
    from app.models import StandardRule

    with sf() as s:
        return s.scalars(sa.select(StandardRule).where(StandardRule.project_id == pid)).all()


def usage(sf):
    from app.models import LlmUsage

    with sf() as s:
        return s.scalars(sa.select(LlmUsage)).all()


def test_suggest_handler_is_registered():
    from app import worker

    assert worker._HANDLERS["suggest_standards"] is worker._handle_suggest


def test_suggest_job_stores_suggested_rules(sf, store, monkeypatch):
    pid = queue_suggest(sf, store)
    fake = use_fake_provider(monkeypatch)
    out, seen = run(sf, store)
    assert out is True and seen == []  # no GitHub API is built
    job = job_of(sf, "suggest_standards")
    assert (job.status, job.last_error) == ("done", None)
    (rule,) = suggest_rows(sf, pid)
    assert (rule.key, rule.status, rule.origin, rule.enabled, rule.kind) == (
        "type-hints", "suggested", "suggested", False, "guidance")
    (u,) = usage(sf)
    assert (u.status, u.input_tokens, u.output_tokens, u.revision_id) == ("ok", 10, 5, None)
    assert len(fake.requests) == 1 and "app/main.py" in fake.requests[0].user


def test_suggest_job_provider_failure_is_final_and_recorded(sf, store, monkeypatch):
    from app.review.ai.types import LLMUnavailable

    pid = queue_suggest(sf, store)
    fake = use_fake_provider(monkeypatch, error=LLMUnavailable())
    run(sf, store)
    job = job_of(sf, "suggest_standards")
    assert (job.status, job.last_error, job.attempts, job.locked_at) == (
        "failed", "ai: unavailable", 1, None)
    assert suggest_rows(sf, pid) == []
    (u,) = usage(sf)
    assert (u.status, u.input_tokens, u.output_tokens) == ("error", 0, 0)
    # No retry storm: nothing is left to claim.
    assert run(sf, store)[0] is False and len(fake.requests) == 1


def test_suggest_job_tools_only_refused_without_provider(sf, store):
    # The conftest guard is active: constructing a provider would raise AssertionError and
    # the job's error would then be "AssertionError", not "privacy mode".
    pid = queue_suggest(sf, store, privacy="tools_only")
    run(sf, store)
    job = job_of(sf, "suggest_standards")
    assert (job.status, job.last_error) == ("failed", "privacy mode")
    assert suggest_rows(sf, pid) == [] and usage(sf) == []


def test_suggest_job_no_snapshot_and_missing_project(sf, store):
    queue_suggest(sf, store, with_snapshot=False)
    run(sf, store)
    assert job_of(sf, "suggest_standards").last_error == "no snapshot"
    with sf() as s:
        s.execute(sa.delete(Job))
        enqueue(s, "suggest_standards", "suggest:gone",
                {"project_id": "00000000-0000-0000-0000-000000000000"}, run_after=past())
        s.commit()
    run(sf, store)
    job = job_of(sf, "suggest_standards")
    assert (job.status, job.last_error) == ("done", None)


def test_suggest_job_budget_exceeded(sf, store, monkeypatch):
    from app.models import LlmUsage

    pid = queue_suggest(sf, store)
    with sf() as s:
        org = s.scalars(sa.select(Organization)).first()
        s.add(LlmUsage(organization_id=org.id, provider="x", model="m",
                       input_tokens=SETTINGS.ai_monthly_token_cap, output_tokens=0,
                       status="ok", created_at=datetime.now(timezone.utc)))
        s.commit()
    fake = use_fake_provider(monkeypatch)
    run(sf, store)
    job = job_of(sf, "suggest_standards")
    assert (job.status, job.last_error) == ("failed", "budget exceeded")
    assert fake.factory_calls == 0 and suggest_rows(sf, pid) == []


@pytest.mark.parametrize("error", [
    RuntimeError("db down"), ValueError("x"), LookupError("x"), GitHubUnavailable(),
    GitHubRateLimited(),
])
def test_suggest_job_unexpected_error_is_final(sf, store, monkeypatch, error):
    # The error may come after the paid AI call; a retry would make that call again.
    from app import worker

    calls = []

    def boom(*a, **kw):
        calls.append(1)
        raise error

    queue_suggest(sf, store)
    monkeypatch.setattr(worker, "suggest_standards", boom)
    run(sf, store)
    job = job_of(sf, "suggest_standards")
    assert (job.status, job.last_error, job.attempts) == ("failed", "internal error", 1)
    assert run(sf, store)[0] is False and len(calls) == 1


def test_suggest_job_without_token_fails_with_the_shared_message(sf, store, monkeypatch):
    fake = use_fake_provider(monkeypatch)
    queue_suggest(sf, store)
    run(sf, store, settings=Settings(github_token=None))
    job = job_of(sf, "suggest_standards")
    assert (job.status, job.last_error) == ("failed", "github token not configured")
    assert fake.factory_calls == 0


def test_suggest_job_is_not_reclaimed_after_a_lost_lease(sf, store, monkeypatch):
    # A worker died mid-call: re-running would repeat the AI spend whose usage row was
    # rolled back with the dead worker's transaction.
    queue_suggest(sf, store)
    with sf() as s:
        job = s.scalars(sa.select(Job)).one()
        job.status, job.attempts, job.locked_at = "running", 1, NOW - timedelta(hours=1)
        s.commit()
    fake = use_fake_provider(monkeypatch)
    out, _ = run(sf, store)
    assert out is False and fake.factory_calls == 0
    job = job_of(sf, "suggest_standards")
    assert (job.status, job.last_error) == ("failed", "interrupted")


def test_suggest_job_lease_lost_discards_work(sf, store, monkeypatch):
    from app import worker
    from app.standards.suggest import suggest_standards as real

    pid = queue_suggest(sf, store)
    use_fake_provider(monkeypatch)
    steal = steal_lease(sf)

    def stealing(session, store_, project, settings):
        out = real(session, store_, project, settings)
        steal()
        return out

    monkeypatch.setattr(worker, "suggest_standards", stealing)
    run(sf, store)
    assert suggest_rows(sf, pid) == [] and usage(sf) == []
