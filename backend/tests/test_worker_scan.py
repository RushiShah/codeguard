import sqlalchemy as sa

from app import worker
from app.config import Settings
from app.models import Job, Scan, ScanFinding
from app.review.jobs import enqueue
from app.review.tools import runner as runner_mod
from app.review.tools.types import ContainerResult
from app.scan.tools_stage import enqueue_scan, run_scan_tools

from .review.test_worker import NOW, SETTINGS, past, sf, store  # noqa: F401  (fixtures)
from .review.tools.test_runner import FakeAdapter, f
from .scan.test_tools_stage import make_scan


def seed(sf, store):
    """A queued scan_tools job on a fresh scan (committed)."""
    from app.models import Organization, Project

    with sf() as s:
        org = Organization(name="o")
        s.add(org)
        s.flush()
        proj = Project(organization_id=org.id, name="p", source_type="zip")
        s.add(proj)
        s.flush()
        scan = make_scan(s, store, (proj, None))
        job = enqueue_scan(s, scan)
        job.run_after = past()
        sid = scan.id
        s.commit()
    return sid


def fake_stage(monkeypatch, findings=()):
    monkeypatch.setitem(runner_mod.BUILTIN_ADAPTERS, "fake", FakeAdapter(findings=findings))

    def stage(session, store, scan, settings):
        run_scan_tools(
            session, store, scan, Settings(tools_enabled=["fake"]),
            run=lambda spec, st: ContainerResult("ok", 0, b"[]", 5),
        )

    monkeypatch.setattr(worker, "run_scan_tools", stage)


def go(sf, store):
    return worker.run_one(sf, store, lambda t: None, None, now=NOW, settings=SETTINGS)


def jobs(sf, kind):
    with sf() as s:
        return s.scalars(sa.select(Job).where(Job.kind == kind)).all()


def test_job_completes_and_enqueues_one_report(sf, store, monkeypatch):
    fake_stage(monkeypatch, [f("app.py", 1)])
    sid = seed(sf, store)
    assert go(sf, store) is True
    [job] = jobs(sf, "scan_tools")
    assert job.status == "done"
    [report] = jobs(sf, "scan_report")
    assert report.dedupe_key == str(sid) and report.payload == {"scan_id": str(sid)}
    with sf() as s:
        assert s.get(Scan, sid).status == "running"
        assert len(s.scalars(sa.select(ScanFinding)).all()) == 1


def test_bad_payload_ends_job(sf, store, monkeypatch):
    fake_stage(monkeypatch)
    with sf() as s:
        j = enqueue(s, "scan_tools", "x", {"scan_id": "not-a-uuid"}, run_after=past())
        s.commit()
    go(sf, store)
    [job] = jobs(sf, "scan_tools")
    assert job.status == "failed" and job.last_error == "bad payload"
    assert jobs(sf, "scan_report") == []


def test_unknown_scan_completes_quietly(sf, store, monkeypatch):
    import uuid

    fake_stage(monkeypatch)
    with sf() as s:
        enqueue(s, "scan_tools", "y", {"scan_id": str(uuid.uuid4())}, run_after=past())
        s.commit()
    go(sf, store)
    [job] = jobs(sf, "scan_tools")
    assert job.status == "done" and jobs(sf, "scan_report") == []


def test_final_failure_marks_scan_failed(sf, store, monkeypatch):
    SECRET = "ghp_LEAKY_exception_text"

    def boom(session, store, scan, settings):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(worker, "run_scan_tools", boom)
    sid = seed(sf, store)
    with sf() as s:
        s.scalars(sa.select(Job)).one().max_attempts = 1
        s.commit()
    go(sf, store)
    [job] = jobs(sf, "scan_tools")
    assert job.status == "failed"
    with sf() as s:
        scan = s.get(Scan, sid)
        assert scan.status == "failed" and scan.finished_at is not None
        assert scan.error == job.last_error == "RuntimeError"
        assert SECRET not in scan.error
    assert jobs(sf, "scan_report") == []


def test_retryable_failure_leaves_scan_alone(sf, store, monkeypatch):
    def boom(session, store, scan, settings):
        raise RuntimeError("x")

    monkeypatch.setattr(worker, "run_scan_tools", boom)
    sid = seed(sf, store)
    go(sf, store)
    [job] = jobs(sf, "scan_tools")
    assert job.status == "queued"
    with sf() as s:
        assert s.get(Scan, sid).status == "queued"


def test_no_lock_and_no_uncommitted_write_while_containers_run(sf, store, monkeypatch):
    monkeypatch.setitem(runner_mod.BUILTIN_ADAPTERS, "fake", FakeAdapter(findings=[f("app.py", 1)]))
    sid = seed(sf, store)
    seen = {}

    def run(spec, settings):
        with sf() as other:
            # Would raise (LockNotAvailable) if the worker held a lock on the scan row.
            row = other.execute(
                sa.text("select status from scans where id = :i for update nowait"), {"i": sid}
            ).one()
            seen["status"] = row[0]
            seen["findings"] = other.scalar(sa.select(sa.func.count(ScanFinding.id)))
            other.rollback()
        return ContainerResult("ok", 0, b"[]", 5)

    def stage(session, store, scan, settings):
        run_scan_tools(session, store, scan, Settings(tools_enabled=["fake"]), run=run)

    monkeypatch.setattr(worker, "run_scan_tools", stage)
    go(sf, store)
    assert seen == {"status": "queued", "findings": 0}  # nothing written before the end
    with sf() as s:
        assert s.get(Scan, sid).status == "running"
        assert s.scalar(sa.select(sa.func.count(ScanFinding.id))) == 1
    assert len(jobs(sf, "scan_report")) == 1
