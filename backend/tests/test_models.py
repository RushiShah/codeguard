import pytest
from sqlalchemy.exc import IntegrityError

from app.models import Organization, Project, Snapshot, SnapshotFile


def _project(session, **kw):
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    p = Project(organization_id=org.id, name="p", source_type="github", github_repo="a/b", **kw)
    session.add(p)
    session.flush()
    return org, p


def test_snapshot_files_belong_to_snapshot(session):
    org, p = _project(session)
    snap = Snapshot(
        organization_id=org.id, project_id=p.id, source_ref="main", status="ready",
        stack={"languages": ["python"]}, file_count=2, total_bytes=30,
    )
    session.add(snap)
    session.flush()
    for i in range(2):
        session.add(SnapshotFile(
            organization_id=org.id, snapshot_id=snap.id, path=f"f{i}.py",
            size_bytes=15, sha256="0" * 64, is_binary=False,
        ))
    session.flush()
    session.expire_all()
    snap = session.get(Snapshot, snap.id)
    assert len(snap.files) == 2
    assert snap.files[0].snapshot is snap
    assert snap.project.id == p.id
    assert snap.project.privacy_mode == "full_ai"
    assert snap.id and snap.created_at


def test_privacy_mode_rejects_unknown_value(session):
    with pytest.raises(IntegrityError):
        _project(session, privacy_mode="bogus")


def _snap(session, org, p, **kw):
    vals = dict(organization_id=org.id, project_id=p.id, source_ref="main", status="ready",
                stack={}, file_count=0, total_bytes=0)
    vals.update(kw)
    s = Snapshot(**vals)
    session.add(s)
    session.flush()
    return s


def test_duplicate_path_in_snapshot_rejected(session):
    org, p = _project(session)
    snap = _snap(session, org, p)
    for _ in range(2):
        session.add(SnapshotFile(organization_id=org.id, snapshot_id=snap.id, path="a.py",
                                 size_bytes=1, sha256="0" * 64, is_binary=False))
    with pytest.raises(IntegrityError):
        session.flush()


def test_source_type_rejects_unknown_value(session):
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    session.add(Project(organization_id=org.id, name="p", source_type="svn"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_snapshot_status_rejects_unknown_value(session):
    org, p = _project(session)
    with pytest.raises(IntegrityError):
        _snap(session, org, p, status="pending")
