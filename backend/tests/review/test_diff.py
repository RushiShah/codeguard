import time

from app.review.diff import parse_patch

NNL = chr(92) + " No newline at end of file"


def test_single_hunk_one_added():
    p = "@@ -1,3 +1,4 @@\n a\n b\n+c\n d"
    assert parse_patch(p) == [(3, 3)]


def test_two_hunks():
    p = "@@ -1,2 +1,3 @@\n a\n+b\n c\n@@ -10,2 +11,3 @@\n x\n+y\n z"
    assert parse_patch(p) == [(2, 2), (12, 12)]


def test_pure_deletion_no_range():
    assert parse_patch("@@ -3,2 +2,0 @@\n-a\n-b") == []


def test_no_newline_marker_ignored():
    p = "@@ -1,1 +1,2 @@\n a\n+b\n" + NNL + "\n"
    assert parse_patch(p) == [(2, 2)]


def test_header_without_counts():
    assert parse_patch("@@ -5 +5 @@\n-old\n+new") == [(5, 5)]


def test_adjacent_merge():
    assert parse_patch("@@ -1,2 +1,4 @@\n a\n b\n+c\n+d") == [(3, 4)]


def test_minus_does_not_advance_context_does():
    p = "@@ -1,4 +1,3 @@\n a\n-b\n c\n+d"
    assert parse_patch(p) == [(3, 3)]


def test_modified_lines_merge_across_hunks_adjacent():
    p = "@@ -1,1 +1,2 @@\n a\n+b\n@@ -2,1 +3,2 @@\n c\n+d"
    assert parse_patch(p) == [(2, 2), (4, 4)]
    p2 = "@@ -1,1 +1,1 @@\n+a\n@@ -2,1 +2,1 @@\n+b"
    assert parse_patch(p2) == [(1, 2)]


def test_crlf():
    p = "@@ -1,2 +1,3 @@\r\n a\r\n+b\r\n c\r\n"
    assert parse_patch(p) == [(2, 2)]


def test_malformed_header_ignored():
    assert parse_patch("@@ garbage @@\n+a\n@@ -1 +x @@\n+b") == []


def test_garbage_lines_tolerated():
    p = "@@ -1,2 +1,3 @@\n a\n\x0c\n+b\n???\n c"
    assert parse_patch(p) == [(2, 2)]


def test_file_headers_do_not_crash():
    p = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n+b"
    assert parse_patch(p) == [(1, 1)]


def test_empty_string():
    assert parse_patch("") == []


def test_none_with_line_count():
    assert parse_patch(None, line_count=10) == [(1, 10)]


def test_none_without_line_count():
    assert parse_patch(None) == []
    assert parse_patch(None, line_count=0) == []


def test_performance_large_patch():
    p = "\n".join("@@ -%d,1 +%d,2 @@\n a\n+b" % (i * 3 + 1, i * 3 + 1) for i in range(100_000))
    t = time.perf_counter()
    r = parse_patch(p)
    assert time.perf_counter() - t < 2
    assert len(r) == 100_000


def test_oversized_header_integers_are_malformed():
    big = "9" * 5000
    assert parse_patch("@@ -1 +" + big + " @@\n+a") == []
    assert parse_patch("@@ -1," + big + " +1 @@\n+a") == []


def test_plus_minus_prefixed_content_counted():
    p = "@@ -1,2 +1,2 @@\n-" + "-- old\n+" + "++ new\n ctx"
    assert parse_patch(p) == [(1, 1)]
