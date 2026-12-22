import re
import uuid
from datetime import datetime, timezone

import pytest

from app.scan.export import MAX_RENDERED, fenced, render_markdown
from app.scan.report import Counts, ScanDetailOut, ScanFindingOut

NOW = datetime(2031, 1, 1, tzinfo=timezone.utc)


def detail(**kw):
    base = dict(
        id=uuid.uuid4(), project_id=uuid.uuid4(), snapshot_id=uuid.uuid4(), status="ready",
        error=None, started_at=None, finished_at=None, created_at=NOW, ai_status="done",
        ai_error=None, ai_model=None, ai_summary=None, input_tokens=0, output_tokens=0,
        project_name="p", privacy_mode="full_ai", snapshot_ref="main", stack={}, gaps=[],
        tool_runs=[], counts=Counts(by_severity={"high": 0}, by_source={}, by_tool={}),
        likely_false_positive=0, hotspots=[],
    )
    return ScanDetailOut(**{**base, **kw})


def fnd(**kw):
    base = dict(
        id=uuid.uuid4(), tool="semgrep", rule_id="r", severity="high", confidence="high",
        source="tool_confirmed", title="t", description="d", path="a.py", start_line=1,
        end_line=1, snippet="x", why="w", suggested_fix=None, triage=None, triage_note=None,
        hotspot_rank=None,
    )
    return ScanFindingOut(**{**base, **kw})


@pytest.mark.parametrize("content,width", [
    ("plain", 3), ("a ``` b", 4), ("`````` x", 7), ("`a`\n````\n`", 5), ("", 3),
])
def test_fence_exceeds_every_backtick_run(content, width):
    out = fenced(content)
    assert out.split("\n")[0] == "`" * width and out.endswith("`" * width)


def test_path_newlines_are_collapsed_and_titles_stay_in_fences():
    md = render_markdown(
        detail(counts=Counts(by_severity={"high": 1}, by_source={}, by_tool={})),
        [], [fnd(path="a\n## evil\r\n.py", title="x\n# head")],
    )
    assert "a ## evil .py:1" in md
    assert "\n## evil" not in md and "\n# head" not in md


def test_ai_text_is_labelled():
    md = render_markdown(
        detail(ai_summary="hello", counts=Counts(by_severity={"high": 1}, by_source={}, by_tool={})),
        [], [fnd(source="ai_suspected", tool="ai", triage="unsure", triage_note="n")],
    )
    assert md.count("AI-suggested, untrusted") >= 3


def test_omitted_note_uses_total():
    shown = [fnd(path=f"p{i}.py") for i in range(MAX_RENDERED + 10)]
    md = render_markdown(
        detail(counts=Counts(by_severity={"high": 520}, by_source={}, by_tool={})), [], shown
    )
    assert "20 more not shown" in md
    assert "p499.py" in md and "p500.py" not in md


def test_bidi_and_control_characters_dropped():
    md = render_markdown(
        detail(counts=Counts(by_severity={"high": 1}, by_source={}, by_tool={})),
        [], [fnd(path="a\u202eb\x00c.py")],
    )
    assert "abc.py" in md and "\u202e" not in md and "\x00" not in md


def test_headings_are_fixed_text():
    md = render_markdown(
        detail(project_name="# Pwned", snapshot_ref="| x |"),
        [], [],
    )
    heads = [ln for ln in md.split("\n") if re.match(r"#{1,6} ", ln)]
    assert all("Pwned" not in h for h in heads)
