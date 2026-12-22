import hashlib

from app.config import Settings
from app.models import ScanFinding
from app.scan.hotspots import MAX_HOTSPOTS, Hotspot, rank_hotspots

from ..review.tools.test_runner import ctx, store  # noqa: F401  (fixtures)
from .test_tools_stage import make_scan

SETTINGS = Settings()
CODE = b"def run(x):\n    return x + 1\n\n\ndef other(y):\n    return y\n"


def add_finding(session, scan, path, line=1, *, severity="high", tool="semgrep", rule="r"):
    fp = hashlib.sha256(f"{tool}|{rule}|{path}|{line}".encode()).hexdigest()
    row = ScanFinding(
        organization_id=scan.organization_id, scan_id=scan.id, tool=tool, rule_id=rule,
        severity=severity, confidence="high", source="tool_confirmed", title="t",
        description="d", path=path, start_line=line, end_line=line, snippet="s", why="w",
        suggested_fix=None, fingerprint=fp,
    )
    session.add(row)
    session.flush()
    return row


def paths(hotspots):
    return [h.path for h in hotspots]


def test_findings_and_auth_path_outrank_a_plain_helper(session, store, ctx):
    scan = make_scan(session, store, ctx, files={
        "src/auth/login.py": CODE, "src/helpers.py": CODE,
    })
    for line in (1, 2, 5):
        add_finding(session, scan, "src/auth/login.py", line, rule=f"r{line}")
    ranked, gaps = rank_hotspots(session, store, scan, SETTINGS)
    assert paths(ranked)[:2] == ["src/auth/login.py", "src/helpers.py"]
    top = ranked[0]
    assert isinstance(top, Hotspot) and top.score > ranked[1].score
    assert "tool findings" in top.reasons and "security-sensitive path" in top.reasons
    assert "tool findings" not in ranked[1].reasons
    assert gaps == []


def test_ranking_is_deterministic_and_ties_break_by_path(session, store, ctx):
    scan = make_scan(session, store, ctx, files={"b.py": CODE, "a.py": CODE, "c.py": CODE})
    first, _ = rank_hotspots(session, store, scan, SETTINGS)
    second, _ = rank_hotspots(session, store, scan, SETTINGS)
    assert paths(first) == paths(second) == ["a.py", "b.py", "c.py"]
    assert len({h.score for h in first}) == 1
    assert first == second


def test_callers_and_tests_change_the_score(session, store, ctx):
    scan = make_scan(session, store, ctx, files={
        "util.py": b"def helper(x):\n    return x\n",
        "a.py": b"from util import helper\ndef a():\n    return helper(1)\n",
        "b.py": b"from util import helper\ndef b():\n    return helper(2)\n",
        "lonely.py": b"def lonely():\n    return 0\n",
        "tests/test_util.py": b"from util import helper\ndef test_h():\n    helper(3)\n",
    })
    ranked, _ = rank_hotspots(session, store, scan, SETTINGS)
    by = {h.path: h for h in ranked}
    assert paths(ranked)[0] == "util.py"
    assert "called from other files" in by["util.py"].reasons
    assert "no test references it" not in by["util.py"].reasons
    assert "no test references it" in by["lonely.py"].reasons
    assert by["util.py"].score > by["lonely.py"].score


def test_binary_and_oversized_files_are_never_hotspots(session, store, ctx):
    big = b"x = 1\n" * (1_000_000 // 6 + 1)
    assert len(big) > 1_000_000
    scan = make_scan(session, store, ctx, files={
        "blob.bin": b"\x00\x01\x02 binary",
        "big.py": big,
        "auth.py": CODE,
    })
    for p in ("blob.bin", "big.py", "auth.py"):
        add_finding(session, scan, p)
    ranked, _ = rank_hotspots(session, store, scan, SETTINGS)
    assert paths(ranked) == ["auth.py"]


def test_non_code_file_is_a_hotspot_only_with_findings(session, store, ctx):
    scan = make_scan(session, store, ctx, files={
        "config/settings.yml": b"key: value\n", "README.md": b"# readme\n", "app.py": CODE,
    })
    add_finding(session, scan, "config/settings.yml", tool="gitleaks")
    ranked, _ = rank_hotspots(session, store, scan, SETTINGS)
    assert "config/settings.yml" in paths(ranked) and "README.md" not in paths(ranked)


def test_index_limit_gap(session, store, ctx):
    files = {f"m{i}.py": CODE for i in range(5)}
    scan = make_scan(session, store, ctx, files=files)
    ranked, gaps = rank_hotspots(session, store, scan, Settings(max_index_files=2))
    [gap] = gaps
    assert gap["kind"] == "index_limit" and gap["count"] == 3
    assert "2" in gap["detail"]
    assert set(gap) == {"kind", "count", "detail", "examples"}


def test_at_most_max_hotspots(session, store, ctx):
    files = {f"f{i:03}.py": CODE for i in range(MAX_HOTSPOTS + 5)}
    scan = make_scan(session, store, ctx, files=files)
    ranked, _ = rank_hotspots(session, store, scan, SETTINGS)
    assert len(ranked) == MAX_HOTSPOTS == 50


def test_empty_snapshot(session, store, ctx):
    scan = make_scan(session, store, ctx, files={})
    assert rank_hotspots(session, store, scan, SETTINGS) == ([], [])
