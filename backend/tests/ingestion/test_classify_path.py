import pytest

from app.ingestion.paths import classify_path, safe_path

BS = chr(92)


@pytest.mark.parametrize(
    "name",
    ["", ".", "..", "../x", "/etc/x", "a/../x", "C:/x", "C:" + BS + "x", "a" + chr(0) + "b", "a/", "a//b",
     "a/./b", "x" * 300, "a/" + "y" * 256, "a/aux/../x"],
)
def test_unsafe(name):
    path, status = classify_path(name)
    assert status == "unsafe" and path is None


@pytest.mark.parametrize(
    "name",
    ["aux.py", "a/CON", "x/a:b", "x/trailing.", "x/trailing ", "a" + BS + "b", "q?x", "a/b|c", "COM1.txt", "a/lpt3"],
)
def test_unportable(name):
    path, status = classify_path(name)
    assert status == "unportable" and path == name


def test_ok_and_dot_slash_prefix():
    assert classify_path("a/b.py") == ("a/b.py", "ok")
    assert classify_path("./a.py") == ("a.py", "ok")


def test_backslash_is_literal_not_separator():
    assert classify_path("a" + BS + ".." + BS + "b")[1] == "unportable"


def test_safe_path_matches_classification_except_backslash_translation():
    assert safe_path("a" + BS + "b") == "a/b"
    assert safe_path("aux.py") is None
    assert safe_path("a/b") == "a/b"
