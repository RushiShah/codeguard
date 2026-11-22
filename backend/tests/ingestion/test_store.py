from uuid import uuid4

import pytest

from app.ingestion.store import LocalSnapshotStore

BAD_PATHS = [
    "../x",
    "/etc/x",
    "a/../../x",
    "a/../x",
    "C:" + chr(92) + "x",
    "C:/x",
    ".." + chr(92) + "x",
    "a" + chr(92) + "b",
    "a\x00b",
    "",
    ".",
    "a/",
]


@pytest.fixture
def store(tmp_path):
    return LocalSnapshotStore(tmp_path / "snaps")


def test_round_trip(store):
    sid = uuid4()
    store.put(sid, "src/app.py", b"print(1)")
    assert store.get(sid, "src/app.py") == b"print(1)"


def test_nested_dirs_created(store, tmp_path):
    sid = uuid4()
    store.put(sid, "a/b/c/d.txt", b"x")
    assert (tmp_path / "snaps" / str(sid) / "a" / "b" / "c" / "d.txt").is_file()


def test_binary_round_trip(store):
    sid = uuid4()
    data = bytes(range(256)) + b"\xff\xfe\x00\r\n"
    store.put(sid, "bin/blob", data)
    assert store.get(sid, "bin/blob") == data


def test_overwrite_allowed(store):
    sid = uuid4()
    store.put(sid, "f", b"one")
    store.put(sid, "f", b"two")
    assert store.get(sid, "f") == b"two"


@pytest.mark.parametrize("bad", BAD_PATHS)
def test_put_rejects_traversal(store, bad, tmp_path):
    with pytest.raises(ValueError):
        store.put(uuid4(), bad, b"x")
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize("bad", BAD_PATHS)
def test_get_rejects_traversal(store, bad):
    with pytest.raises(ValueError):
        store.get(uuid4(), bad)


def test_get_cannot_read_other_snapshot(store):
    a, b = uuid4(), uuid4()
    store.put(a, "secret", b"s")
    with pytest.raises(ValueError):
        store.get(b, f"../{a}/secret")


def test_delete_snapshot_removes_all_files(store, tmp_path):
    sid = uuid4()
    other = uuid4()
    store.put(sid, "a/b.txt", b"1")
    store.put(sid, "c.txt", b"2")
    store.put(other, "keep.txt", b"3")
    store.delete_snapshot(sid)
    assert not (tmp_path / "snaps" / str(sid)).exists()
    assert store.get(other, "keep.txt") == b"3"


def test_delete_unknown_snapshot_is_noop(store):
    store.delete_snapshot(uuid4())
