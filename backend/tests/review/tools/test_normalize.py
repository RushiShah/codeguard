import pytest

from app.review.tools.normalize import (
    SEVERITIES,
    bounded,
    clamp_lines,
    line_slice,
    norm_severity,
    redact,
    rel_path,
)

BS = chr(92)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("/src/app/a.py", "app/a.py"),
        ("./a.py", "a.py"),
        ("a.py", "a.py"),
        ("app" + BS + "a.py", "app/a.py"),
        ("/src" + BS + "app" + BS + "a.py", "app/a.py"),
        ("./app//./a.py", "app/a.py"),
        ("/src/./a.py", "a.py"),
    ],
)
def test_rel_path_accepts(raw, expected):
    assert rel_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "/etc/passwd",
        "/srcx/a.py",
        "/src",
        "/src/",
        "/src/../etc",
        "a/../b",
        "..",
        "a/./../b",
        "C:/x",
        "C:" + BS + "x",
        "",
        "   ",
        "a\x00b",
        "a/" * 1000,
        None,
        b"a.py",
        5,
    ],
)
def test_rel_path_rejects(raw):
    assert rel_path(raw) is None


def test_rel_path_length_boundary():
    assert rel_path("a" * 1024) == "a" * 1024
    assert rel_path("a" * 1025) is None


@pytest.mark.parametrize(
    "args,expected",
    [
        ((0, 3, 10), None),
        ((11, 12, 10), None),
        ((3, 99, 10), (3, 10)),
        ((5, 2, 10), (5, 5)),
        ((1, 1, 0), None),
        ((None, 3, 10), None),
        ((True, 3, 10), None),
        (("2", 3, 10), None),
        ((2, None, 10), None),
        ((1, 1, 10), (1, 1)),
    ],
)
def test_clamp_lines(args, expected):
    assert clamp_lines(*args) == expected


def test_bounded():
    assert bounded(None, 5) == ""
    assert bounded(12345678, 5) == "12345"
    assert bounded("a\x00b", 10) == "ab"


def test_redact():
    assert redact("key=abcd", ["abcd"]) == "key=***REDACTED***"
    assert redact("key=abcd", ["", "abcd"]) == "key=***REDACTED***"
    assert redact("key=abcd", [""]) == "key=abcd"
    assert redact("key=abcd", []) == "key=abcd"


def test_redact_longest_first():
    assert redact("tok=abcdef", ["abc", "abcdef"]) == "tok=***REDACTED***"


def test_line_slice_basic_and_crlf():
    data = b"one\r\ntwo\r\nthree\nfour"
    assert line_slice(data, 2, 3) == "two\nthree"
    assert line_slice(data, 1, 1) == "one"
    assert line_slice(data, 4, 9) == "four"


def test_line_slice_out_of_range():
    assert line_slice(b"a\nb", 5, 6) == ""
    assert line_slice(b"a\nb", 0, 1) == ""
    assert line_slice(b"", 1, 1) == ""
    assert line_slice(b"a\nb", 2, 1) == ""


def test_line_slice_invalid_bytes_and_clean():
    out = line_slice(b"ok\xff\xfe\x00x\n", 1, 1)
    assert "\x00" not in out
    assert "ok" in out
    out.encode("utf-8")


def test_line_slice_truncates():
    assert line_slice(b"a" * 5000, 1, 1, max_chars=10) == "a" * 10


def test_line_slice_huge_file_is_fast():
    data = b"x\n" * 2_000_000
    assert line_slice(data, 3, 4) == "x\nx"


def test_severities_and_norm():
    assert SEVERITIES == ("critical", "high", "medium", "low", "info")
    assert norm_severity("WARNING", "low") == "low"
    assert norm_severity(" HIGH ", "low") == "high"
    assert norm_severity(None, "info") == "info"
    with pytest.raises(ValueError):
        norm_severity("high", "bogus")
