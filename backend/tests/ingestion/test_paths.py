import pytest

from app.ingestion.paths import safe_path

BS = chr(92)


@pytest.mark.parametrize(
    "name",
    ["", ".", "..", "../x", "/etc/x", "a/../../x", "a/../x", "C:" + BS + "x", "C:/x",
     ".." + BS + "x", "a\x00b", "a/", "a//b", BS + "x", "a/./b"],
)
def test_unsafe(name):
    assert safe_path(name) is None


@pytest.mark.parametrize(
    "name,expected",
    [("a.py", "a.py"), ("a/b/c.py", "a/b/c.py"), ("a" + BS + "b.py", "a/b.py"),
     ("./a.py", "a.py"), ("..foo/b", "..foo/b")],
)
def test_safe(name, expected):
    assert safe_path(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "q?x", "q*x", "q<x", "q>x", "q|x", 'q"x', "ab:c.py", "a/b:c", "x:", "a:b/c",
        "a\x01b", "a\tb", "a\nb", "a\x1fb", "a\x7fb",
        "a./b", "a/b.", "a /b", "a/b ", "a/b...",
        "CON", "con", "a/PRN.txt", "aux.tar.gz", "NUL", "com1", "COM9.py", "lpt3", "LPT9.c", "src/Nul.txt",
        "a" * 256, "a/" + "b" * 256, "/".join(["abcdefgh"] * 600),
    ],
)
def test_unsafe_extended(name):
    assert safe_path(name) is None


@pytest.mark.parametrize("name", ["console.py", "com10.py", "lpt.py", "aux_x", "a" * 255, "nulled/x"])
def test_safe_lookalikes(name):
    assert safe_path(name) == name


TRICKY = [
    "a.py", "a/b.py", "ab:c.py", "a b", "a ", "a.", "CON", "con.txt", "x" * 300, "..foo", ".hidden",
    "a/./b", "a//b", "a" + chr(92) + "b", "./a", "a/", "\u00e9.py", "a\x00b", "a\x01", "~$x", "dir/.git/config",
    "COM1", "a/nul", "q?x", "q*x", "q<x", "q|x", 'q"x', "../x", "/x",
]


@pytest.mark.parametrize("name", TRICKY)
def test_accepted_by_safe_path_is_accepted_by_store(name, tmp_path):
    from uuid import uuid4

    from app.ingestion.store import LocalSnapshotStore

    norm = safe_path(name)
    if norm is None:
        return
    store = LocalSnapshotStore(tmp_path / "snaps")
    sid = uuid4()
    store.put(sid, norm, b"x")  # must not raise ValueError
    assert store.get(sid, norm) == b"x"


SUP = [chr(0xB9), chr(0xB2), chr(0xB3)]


@pytest.mark.parametrize(
    "name",
    ["COM0", "lpt0", "COM0.txt", "CONIN$", "conout$", "a/CONIN$.log"]
    + [p + s for p in ("COM", "LPT", "com", "lpt") for s in SUP]
    + ["COM" + SUP[0] + ".txt", "a/LPT" + SUP[2]],
)
def test_more_reserved_names(name):
    assert safe_path(name) is None


def test_path_length_limit_matches_db_column():
    from app.ingestion.paths import MAX_PATH_LEN, classify_path

    assert MAX_PATH_LEN == 1024
    seg = "d" * 200
    ok = "/".join([seg] * 5 + ["e" * 19])
    assert len(ok) == 1024 and safe_path(ok) == ok
    too_long = ok + "e"
    assert len(too_long) == 1025
    assert safe_path(too_long) is None
    assert classify_path(too_long) == (None, "unsafe")
