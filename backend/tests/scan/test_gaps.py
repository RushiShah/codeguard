from app.review.tools.runner import SnapshotFinding, SnapshotToolResult
from app.review.tools.types import ToolFinding
from app.scan.gaps import SEMGREP_MAX_BYTES, compute_tool_gaps


def tf():
    return ToolFinding(
        tool="t", rule_id="r", severity="low", title="t", description="d", path="a.py",
        start_line=1, end_line=1, snippet="", why="", suggested_fix=None, confidence="high",
    )


def res(tool="semgrep", status="ok", total=0, stored=0, scan_gaps=0):
    return SnapshotToolResult(
        tool, status, 1, None, total, [SnapshotFinding(tf(), str(i)) for i in range(stored)],
        scan_gaps,
    )


def kinds(gaps):
    return {g["kind"]: g for g in gaps}


OK = [("a.py", 10, False)]


def test_clean_scan_has_no_gaps():
    assert compute_tool_gaps(OK, [res()], 2000) == []


def test_file_too_large():
    files = OK + [("big.js", SEMGREP_MAX_BYTES + 1, False), ("edge.js", SEMGREP_MAX_BYTES, False)]
    g = kinds(compute_tool_gaps(files, [res()], 2000))["file_too_large"]
    assert g["count"] == 1 and g["examples"] == ["big.js"]
    assert g["detail"].endswith("are skipped by Semgrep") and "tools" not in g["detail"]


def test_binary_skipped_and_big_binary_not_too_large():
    files = OK + [("x.bin", SEMGREP_MAX_BYTES * 2, True)]
    g = kinds(compute_tool_gaps(files, [res()], 2000))
    assert g["binary_skipped"]["count"] == 1 and g["binary_skipped"]["examples"] == ["x.bin"]
    assert "file_too_large" not in g


def test_tool_not_run_names_the_tool():
    g = kinds(compute_tool_gaps(OK, [res("ruff", "timeout"), res()], 2000))["tool_not_run"]
    assert g["count"] == 1 and "ruff" in g["detail"] and "timeout" in g["detail"]


def test_tool_partial():
    g = kinds(compute_tool_gaps(OK, [res(scan_gaps=3)], 2000))["tool_partial"]
    assert g["count"] == 3


def test_unknown_coverage_is_not_partial():
    assert "tool_partial" not in kinds(compute_tool_gaps(OK, [res(scan_gaps=None)], 2000))


def test_findings_capped():
    g = kinds(compute_tool_gaps(OK, [res(total=3000, stored=3)], 2000))["findings_capped"]
    assert g["count"] == 2997 and "semgrep" in g["detail"]


def test_examples_capped_and_truncated():
    files = [(f"{i}/" + "p" * 300, SEMGREP_MAX_BYTES + 1, False) for i in range(8)]
    g = kinds(compute_tool_gaps(files + OK, [res()], 2000))["file_too_large"]
    assert g["count"] == 8 and len(g["examples"]) == 5
    assert all(len(e) == 200 for e in g["examples"])


def test_empty_file_list_nothing_scannable():
    assert "nothing_scannable" in kinds(compute_tool_gaps([], [res()], 2000))


def test_only_binary_files_nothing_scannable():
    assert "nothing_scannable" in kinds(compute_tool_gaps([("x", 1, True)], [res()], 2000))


def test_no_tool_ok_nothing_scannable():
    assert "nothing_scannable" in kinds(compute_tool_gaps(OK, [res(status="failed")], 2000))
    assert "nothing_scannable" in kinds(compute_tool_gaps(OK, [], 2000))
