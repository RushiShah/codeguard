import hashlib
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ingestion import builder as builder_mod
from app.ingestion.builder import build_snapshot
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.models import Organization, Project, Snapshot, SnapshotFile

UNSAFE = "a/" + ".." + "/b.py"


@pytest.fixture
def store(tmp_path):
    return LocalSnapshotStore(tmp_path / "store")


@pytest.fixture
def project(session):
    org = Organization(name="o")
    session.add(org)
    session.flush()
    p = Project(organization_id=org.id, name="p", source_type="zip", privacy_mode="tools_only")
    session.add(p)
    session.flush()
    return p


def rf(path, data=b"x"):
    return RawFile(path, data)


def stored_paths(session, snap):
    rows = session.scalars(select(SnapshotFile.path).where(SnapshotFile.snapshot_id == snap.id))
    return sorted(rows)


def test_ignored_dirs_are_skipped(session, store, project):
    names = [".git/config", "node_modules/a.js", "vendor/v.go", ".dart_tool/x", "build/o",
             "dist/d.js", "pkg/__pycache__/m.pyc", "src/build/x.py", "keep.py"]
    snap = build_snapshot(session, store, project, "ref", [rf(n) for n in names])
    assert stored_paths(session, snap) == ["keep.py"]
    assert snap.file_count == 1 and snap.total_bytes == 1
    assert snap.stack["skipped_paths"] == []


def test_ignored_match_is_exact_segment(session, store, project):
    names = ["builds.py", "vendors/x.py", "src/build/x.py", "mybuild/y.py"]
    snap = build_snapshot(session, store, project, "ref", [rf(n) for n in names])
    assert stored_paths(session, snap) == ["builds.py", "mybuild/y.py", "vendors/x.py"]


def test_binary_flag_boundary(session, store, project):
    a = b"a" * 8191 + b"\x00"  # NUL at index 8191: inside window
    b = b"a" * 8192 + b"\x00"  # NUL at index 8192: outside
    snap = build_snapshot(session, store, project, "r", [rf("a.bin", a), rf("b.txt", b)])
    flags = {f.path: f.is_binary for f in snap.files}
    assert flags == {"a.bin": True, "b.txt": False}
    assert store.get(snap.id, "a.bin") == a


def test_sha256_and_counts(session, store, project):
    files = [rf("a.txt", b"hello"), rf("d/b.txt", b""), rf("c.bin", b"\x00\x01\x02")]
    snap = build_snapshot(session, store, project, "abc123", files)
    assert snap.status == "ready" and snap.source_ref == "abc123"
    assert snap.file_count == 3 and snap.total_bytes == 8
    by = {f.path: f for f in snap.files}
    assert by["a.txt"].sha256 == hashlib.sha256(b"hello").hexdigest()
    assert by["a.txt"].size_bytes == 5
    assert by["d/b.txt"].sha256 == hashlib.sha256(b"").hexdigest()
    assert store.get(snap.id, "d/b.txt") == b""
    assert store.get(snap.id, "a.txt") == b"hello"


def test_unsafe_path_skipped_others_stored(session, store, project):
    files = [rf("ok.py"), rf(UNSAFE), rf("fine/x.py")]
    snap = build_snapshot(session, store, project, "r", files)
    assert stored_paths(session, snap) == ["fine/x.py", "ok.py"]
    assert snap.file_count == 2
    assert snap.stack["skipped_paths"] == [{"path": UNSAFE, "reason": "unsafe_path"}]


def test_incoming_skipped_merged_in_order(session, store, project):
    incoming = [{"path": "big.bin", "reason": "too_large"}]
    snap = build_snapshot(session, store, project, "r", [rf(UNSAFE), rf("ok.py")], incoming)
    assert snap.stack["skipped_paths"] == [
        {"path": "big.bin", "reason": "too_large"},
        {"path": UNSAFE, "reason": "unsafe_path"},
    ]
    assert incoming == [{"path": "big.bin", "reason": "too_large"}]


def test_incoming_skipped_not_duplicated(session, store, project):
    entry = {"path": UNSAFE, "reason": "unsafe_path"}
    snap = build_snapshot(session, store, project, "r", [rf(UNSAFE)], [dict(entry)])
    assert snap.stack["skipped_paths"] == [entry]


def test_empty_file_list(session, store, project):
    snap = build_snapshot(session, store, project, "r", [])
    assert snap.file_count == 0 and snap.total_bytes == 0 and snap.status == "ready"
    assert snap.stack == {
        "ecosystems": [], "frameworks": [], "skipped_paths": [], "skipped_count": 0,
    }


def test_detect_stack_called_with_stored_paths_only(session, store, project, monkeypatch):
    seen = {}

    def fake(paths, read):
        seen["paths"] = list(paths)
        seen["content"] = read("a.py")
        return {"ecosystems": ["python"], "frameworks": []}

    monkeypatch.setattr(builder_mod, "detect_stack", fake)
    snap = build_snapshot(
        session, store, project, "r",
        [rf("a.py", b"print(1)"), rf("node_modules/z.js"), rf(UNSAFE)],
    )
    assert seen["paths"] == ["a.py"]
    assert seen["content"] == b"print(1)"
    assert snap.stack["ecosystems"] == ["python"]
    assert snap.stack["skipped_paths"] == [{"path": UNSAFE, "reason": "unsafe_path"}]


def test_duplicate_paths_rejected_before_any_write(session, store, project, tmp_path):
    with pytest.raises(ValueError, match="duplicate path"):
        build_snapshot(session, store, project, "r", [rf("a.py"), rf("b.py"), rf("a.py")])
    root = tmp_path / "store"
    assert not root.exists() or not any(root.iterdir())
    assert session.scalars(select(Snapshot)).all() == []


def test_two_builds_create_independent_snapshots(session, store, project):
    files = [rf("a.py", b"same")]
    s1 = build_snapshot(session, store, project, "r", files)
    s2 = build_snapshot(session, store, project, "r", files)
    assert s1.id != s2.id
    assert {f.id for f in s1.files}.isdisjoint({f.id for f in s2.files})
    assert store.get(s1.id, "a.py") == store.get(s2.id, "a.py") == b"same"
    assert len(session.scalars(select(Snapshot)).all()) == 2


def test_project_untouched(session, store, project):
    build_snapshot(session, store, project, "r", [rf("a.py")])
    session.refresh(project)
    assert project.privacy_mode == "tools_only" and project.source_type == "zip"


def test_snapshot_id_is_uuid(session, store, project):
    snap = build_snapshot(session, store, project, "r", [])
    assert isinstance(snap.id, UUID)


def _assert_clean_and_usable(session, store, project, tmp_path):
    assert session.scalars(select(Snapshot)).all() == []
    assert session.scalars(select(SnapshotFile)).all() == []
    root = tmp_path / "store"
    assert not root.exists() or not any(root.iterdir())
    ok = build_snapshot(session, store, project, "again", [rf("z.py")])
    assert ok.file_count == 1
    assert len(session.scalars(select(Snapshot)).all()) == 1


def test_store_failure_midway_is_all_or_nothing(session, store, project, tmp_path, monkeypatch):
    real_put = store.put
    calls = {"n": 0}

    def flaky(sid, path, data):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk full")
        real_put(sid, path, data)

    monkeypatch.setattr(store, "put", flaky)
    files = [rf("a.py"), rf("b.py"), rf("c.py"), rf("d.py")]
    with pytest.raises(OSError, match="disk full"):
        build_snapshot(session, store, project, "r", files)
    monkeypatch.setattr(store, "put", real_put)
    _assert_clean_and_usable(session, store, project, tmp_path)


def test_db_failure_is_all_or_nothing(session, store, project, tmp_path, monkeypatch):
    real_flush = Session.flush
    state = {"n": 0}

    def bad_flush(self, *a, **k):
        state["n"] += 1
        if state["n"] >= 2:  # let the Snapshot insert through, fail afterwards
            raise RuntimeError("db boom")
        return real_flush(self, *a, **k)

    monkeypatch.setattr(Session, "flush", bad_flush)
    with pytest.raises(RuntimeError, match="db boom"):
        build_snapshot(session, store, project, "r", [rf("a.py"), rf("b.py")])
    monkeypatch.setattr(Session, "flush", real_flush)
    _assert_clean_and_usable(session, store, project, tmp_path)


def test_unique_violation_rolls_back_cleanly(session, store, project, tmp_path, monkeypatch):
    # Bypass the duplicate pre-check to force a real UNIQUE violation from Postgres.
    monkeypatch.setattr(builder_mod, "_check_duplicates", lambda files: None)
    # put would now report the repeat as a path collision; make it a no-op to reach the DB.
    monkeypatch.setattr(store, "put", lambda *a: None)
    with pytest.raises(IntegrityError):
        build_snapshot(session, store, project, "r", [rf("a.py"), rf("a.py")])
    monkeypatch.undo()
    _assert_clean_and_usable(session, store, project, tmp_path)


def test_case_only_duplicate_rejected_before_write(session, store, project, tmp_path):
    with pytest.raises(ValueError, match="duplicate path"):
        build_snapshot(session, store, project, "r", [rf("A.py"), rf("a.py")])
    root = tmp_path / "store"
    assert not root.exists() or not any(root.iterdir())


def test_nfc_nfd_duplicate_rejected(session, store, project):
    nfc = "caf" + chr(0xE9) + ".py"
    nfd = "cafe" + chr(0x301) + ".py"
    with pytest.raises(ValueError, match="duplicate path"):
        build_snapshot(session, store, project, "r", [rf(nfc), rf(nfd)])


def test_ignore_behavior_pinned(session, store, project):
    names = ["Build/x", "build", "./build/x", "a//build/x", "buildx/y.py", "vendors/x.py"]
    snap = build_snapshot(session, store, project, "r", [rf(n) for n in names])
    assert stored_paths(session, snap) == ["Build/x", "buildx/y.py", "vendors/x.py"]
    assert snap.stack["skipped_paths"] == []


def test_cleanup_delete_failure_does_not_mask_original(
    session, store, project, tmp_path, monkeypatch, caplog
):
    real_put = store.put

    def bad_put(sid, path, data):
        raise OSError("disk full")

    def bad_delete(sid):
        raise RuntimeError("cleanup boom")

    monkeypatch.setattr(store, "put", bad_put)
    monkeypatch.setattr(store, "delete_snapshot", bad_delete)
    with caplog.at_level("WARNING"):
        with pytest.raises(OSError, match="disk full"):
            build_snapshot(session, store, project, "r", [rf("a.py")])
    assert any("cleanup boom" in (r.exc_text or "") for r in caplog.records)
    monkeypatch.undo()
    assert session.scalars(select(Snapshot)).all() == []
    assert build_snapshot(session, store, project, "again", [rf("z.py")]).file_count == 1


def test_cleanup_rollback_failure_does_not_mask_original(
    session, store, project, monkeypatch, caplog
):
    monkeypatch.setattr(builder_mod, "_check_duplicates", lambda files: None)
    # put would now report the repeat as a path collision; make it a no-op to reach the DB.
    monkeypatch.setattr(store, "put", lambda *a: None)
    real_begin = session.begin_nested

    def begin():
        nested = real_begin()

        def bad_rollback():
            raise RuntimeError("rollback boom")

        nested.rollback = bad_rollback
        return nested

    monkeypatch.setattr(session, "begin_nested", begin)
    with caplog.at_level("WARNING"):
        with pytest.raises(IntegrityError):
            build_snapshot(session, store, project, "r", [rf("a.py"), rf("a.py")])
    assert any("rollback boom" in (r.exc_text or "") for r in caplog.records)


def test_builder_stores_detected_stack_for_laravel(session, store, project):
    composer = b'{"require": {"laravel/framework": "^11"}}'
    files = [rf("artisan", b"#!/usr/bin/env php"), rf("composer.json", composer),
             rf("app/Models/User.php", b"<?php")]
    snap = build_snapshot(session, store, project, "r", files)
    assert snap.stack == {
        "ecosystems": ["php"], "frameworks": ["laravel"], "skipped_paths": [], "skipped_count": 0,
    }


def test_file_exists_error_skips_file_as_path_collision(session, store, project, monkeypatch):
    real_put = store.put

    def put(sid, path, data):
        if path == "b.txt":
            raise FileExistsError(path)
        real_put(sid, path, data)

    monkeypatch.setattr(store, "put", put)
    incoming = [{"path": "big.bin", "reason": "too_large"}]
    snap = build_snapshot(
        session, store, project, "r", [rf("a.txt", b"aa"), rf("b.txt", b"bbb"), rf("c.txt")],
        incoming,
    )
    assert stored_paths(session, snap) == ["a.txt", "c.txt"]
    assert snap.file_count == 2 and snap.total_bytes == 3
    assert snap.stack["skipped_paths"] == [
        {"path": "big.bin", "reason": "too_large"},
        {"path": "b.txt", "reason": "path_collision"},
    ]
    assert snap.stack["skipped_count"] == 2


def test_other_oserror_still_fails_whole_snapshot(session, store, project, monkeypatch, tmp_path):
    real_put = store.put

    def put(sid, path, data):
        if path == "b.txt":
            raise PermissionError(path)
        real_put(sid, path, data)

    monkeypatch.setattr(store, "put", put)
    with pytest.raises(PermissionError):
        build_snapshot(session, store, project, "r", [rf("a.txt"), rf("b.txt")])
    assert session.scalars(select(Snapshot)).all() == []
    root = tmp_path / "store"
    assert not root.exists() or not any(root.iterdir())


def _short_names_available(tmp_path) -> bool:
    import ctypes
    import os

    if os.name != "nt":
        return False
    probe = tmp_path / "shortnameprobefile.txt"
    probe.write_bytes(b"x")
    buf = ctypes.create_unicode_buffer(512)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(probe), buf, 512)
    return bool(n) and buf.value.lower() != str(probe).lower()


def test_windows_8_3_alias_is_skipped_not_overwritten(session, store, project, tmp_path):
    if not _short_names_available(tmp_path):
        pytest.skip("volume does not generate 8.3 short names")
    files = [
        rf("longfilename.txt", b"original"), rf("LONGFI~1.TXT", b"alias"),
        rf("longdirectoryname/a.txt", b"dir-original"), rf("LONGDI~1/a.txt", b"dir-alias"),
    ]
    snap = build_snapshot(session, store, project, "r", files)
    assert store.get(snap.id, "longfilename.txt") == b"original"
    assert store.get(snap.id, "longdirectoryname/a.txt") == b"dir-original"
    reasons = {(e["path"], e["reason"]) for e in snap.stack["skipped_paths"]}
    assert ("LONGFI~1.TXT", "path_collision") in reasons
    assert ("LONGDI~1/a.txt", "path_collision") in reasons
    assert stored_paths(session, snap) == ["longdirectoryname/a.txt", "longfilename.txt"]
    assert snap.file_count == 2


@pytest.mark.parametrize("n,listed", [(1000, 1000), (1001, 1000)])
def test_skipped_paths_capped_at_1000(session, store, project, n, listed):
    incoming = [{"path": f"f{i}.bin", "reason": "too_large"} for i in range(n)]
    snap = build_snapshot(session, store, project, "r", [rf("a.py")], incoming)
    assert len(snap.stack["skipped_paths"]) == listed
    assert snap.stack["skipped_paths"][0] == {"path": "f0.bin", "reason": "too_large"}
    assert snap.stack["skipped_count"] == n


def test_skipped_count_counts_builder_skips_beyond_cap(session, store, project):
    incoming = [{"path": f"f{i}.bin", "reason": "too_large"} for i in range(1000)]
    snap = build_snapshot(session, store, project, "r", [rf(UNSAFE), rf("a.py")], incoming)
    assert len(snap.stack["skipped_paths"]) == 1000
    assert snap.stack["skipped_count"] == 1001
