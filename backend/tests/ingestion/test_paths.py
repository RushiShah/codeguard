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
