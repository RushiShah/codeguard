import os
from uuid import uuid4

import pytest

from app.ingestion.store import LocalSnapshotStore


@pytest.fixture
def store(tmp_path):
    return LocalSnapshotStore(tmp_path / "snaps")


def test_path_for_returns_snapshot_dir(store, tmp_path):
    sid = uuid4()
    store.put(sid, "src/app.py", b"x")
    path = store.path_for(sid)
    assert path == (tmp_path / "snaps" / str(sid)).resolve()
    assert path.is_absolute()
    assert (path / "src" / "app.py").read_bytes() == b"x"


def test_path_for_accepts_uuid_string_form(store):
    sid = uuid4()
    store.put(sid, "a.txt", b"x")
    assert store.path_for(str(sid)) == store.path_for(sid)


def test_path_for_unknown_id_raises(store):
    with pytest.raises(FileNotFoundError):
        store.path_for(uuid4())


def test_path_for_rejects_non_uuid(store):
    with pytest.raises(ValueError):
        store.path_for("../etc")


def test_path_for_file_instead_of_dir_raises(store, tmp_path):
    sid = uuid4()
    (tmp_path / "snaps").mkdir()
    (tmp_path / "snaps" / str(sid)).write_bytes(b"not a dir")
    with pytest.raises(FileNotFoundError):
        store.path_for(sid)


def test_path_for_does_not_follow_symlinked_snapshot(store, tmp_path):
    sid = uuid4()
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "snaps").mkdir()
    try:
        os.symlink(outside, tmp_path / "snaps" / str(sid), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this host")
    with pytest.raises(FileNotFoundError):
        store.path_for(sid)
