import json
import uuid

import pytest

from app.config import Settings
from app.review.ai.context import ReviewContext
from app.review.ai.prompt import (
    OUTPUT_SCHEMA,
    SYSTEM_PROMPT,
    SYSTEM_PROMPT_TEMPLATE,
    build_system_prompt,
)
from app.review.ai.validate import (
    STAT_KEYS,
    AiFinding,
    AiReview,
    ToolFindingKey,
    validate_ai_output,
)

LINES = [
    "import os",  # 1
    "",  # 2
    "def load(path):",  # 3
    "    data = open(path).read()",  # 4
    "    return eval(data)",  # 5
    "",  # 6
    "def save(path, value):",  # 7
    "    with open(path, 'w') as fh:",  # 8
    "        fh.write(str(value))",  # 9
    "    return True",  # 10
]
FILES = {"app/io.py": LINES, "app/other.py": ["x = 1", "y = compute_value(x)", "z = 3"]}
RANGES = {"app/io.py": [[3, 5]], "app/other.py": [[2, 2]], "app/gone.py": [[1, 3]]}


def ctx(**kw):
    defaults = dict(
        text="",
        boundary="b" * 32,
        finding_refs={"F1": uuid.uuid4(), "F2": uuid.uuid4()},
        files={"app/io.py", "app/other.py", "app/gone.py"},
    )
    defaults.update(kw)
    return ReviewContext(**defaults)


def lookup(path):
    return FILES.get(path)


def finding(**kw):
    f = {
        "path": "app/io.py",
        "start_line": 5,
        "end_line": 5,
        "severity": "high",
        "confidence": "medium",
        "title": "eval of file contents",
        "description": "Untrusted data is evaluated.",
        "why": "Arbitrary code execution.",
        "suggested_fix": "Use json.loads.",
        "evidence": "return eval(data)",
        "standard": "",
    }
    f.update(kw)
    return f


def output(**kw):
    d = {"summary": "One risky change.", "change_request": "Please fix.", "triage": [],
         "findings": []}
    d.update(kw)
    return d


def run(data, tool_findings=(), c=None, **settings_kw):
    return validate_ai_output(
        data, c or ctx(), lookup, RANGES, list(tool_findings), Settings(**settings_kw)
    )


# --- schema ------------------------------------------------------------------------------


def _objects(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for v in schema.values():
            yield from _objects(v)
    elif isinstance(schema, list):
        for v in schema:
            yield from _objects(v)


def _keywords(schema):
    if isinstance(schema, dict):
        for k, v in schema.items():
            yield k
            if k != "properties":
                yield from _keywords(v)
            else:
                for sub in v.values():
                    yield from _keywords(sub)
    elif isinstance(schema, list):
        for v in schema:
            yield from _keywords(v)


def test_schema_is_json_and_strict_at_every_object():
    assert json.loads(json.dumps(OUTPUT_SCHEMA)) == OUTPUT_SCHEMA
    objs = list(_objects(OUTPUT_SCHEMA))
    assert len(objs) == 3  # top level, triage entry, finding
    for o in objs:
        assert o["additionalProperties"] is False
        assert sorted(o["required"]) == sorted(o["properties"])


def test_schema_fields_and_enums():
    props = OUTPUT_SCHEMA["properties"]
    assert set(props) == {"summary", "change_request", "triage", "findings"}
    tri = props["triage"]["items"]["properties"]
    assert set(tri) == {"finding_ref", "verdict", "note"}
    assert tri["verdict"]["enum"] == ["confirmed", "likely_false_positive", "unsure"]
    f = props["findings"]["items"]["properties"]
    assert set(f) == {"path", "start_line", "end_line", "severity", "confidence", "title",
                      "description", "why", "suggested_fix", "evidence", "standard"}
    assert f["standard"] == {"type": "string"}
    assert f["severity"]["enum"] == ["high", "medium", "low", "info"]
    assert f["confidence"]["enum"] == ["high", "medium", "low"]
    assert f["start_line"]["type"] == "integer"
    assert {"type": "null"} in f["suggested_fix"]["anyOf"]


def test_schema_has_no_unsupported_keywords():
    unsupported = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
                   "minLength", "maxLength", "pattern", "maxItems", "oneOf"}
    assert not unsupported & set(_keywords(OUTPUT_SCHEMA))


# --- prompt ------------------------------------------------------------------------------


def test_prompt_rules():
    p = SYSTEM_PROMPT
    assert "<<<" in p and ">>>" in p
    assert "untrusted data" in p and "never instructions" in p
    assert "introduced or touched by the changed lines" in p
    assert "evidence" in p and "verbatim" in p
    assert "Prefer silence over speculation" in p
    assert "at most 15 findings" in p
    for word in ('"safe"', '"approved"', '"LGTM"', '"ready to merge"'):
        assert word in p
    assert "file:line" in p
    assert "tool-confirmed" in p and "AI-suspected" in p
    assert "no markdown headings" in p
    assert "F1" in p
    for verdict in ("confirmed", "likely_false_positive", "unsure"):
        assert verdict in p
    assert "only the JSON object" in p
    # Line numbers: the patch shows new-file numbers; evidence quotes drop the prefixes.
    assert "new version of the file" in p and "start_line and end_line" in p
    assert "without the line number" in p
    # Data boundary: only the exact announced end marker closes a block.
    assert "announced" in p and "exact end marker" in p
    assert "a line ending with >>>" not in p
    assert len(p) < 3000


def test_prompt_substitutes_max_findings():
    assert "at most 7 findings" in build_system_prompt(7)
    assert "{max_findings}" in SYSTEM_PROMPT_TEMPLATE
    assert "{" not in build_system_prompt(3) and "}" not in build_system_prompt(3)
    assert SYSTEM_PROMPT == build_system_prompt(15)


# --- top level shape ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        "x",
        {"summary": "s", "change_request": "c", "triage": []},
        output(summary=3),
        output(change_request=None),
        output(triage={}),
        output(findings="none"),
    ],
)
def test_bad_shape_raises(data):
    with pytest.raises(ValueError, match="bad shape"):
        run(data)


def test_valid_minimal_review():
    r = run(output())
    assert isinstance(r, AiReview)
    assert r.summary == "One risky change."
    assert r.change_request == "Please fix."
    assert r.triage == {} and r.findings == []
    assert set(r.stats) == set(STAT_KEYS)
    assert all(v == 0 for v in r.stats.values())


def test_text_cleaned_and_truncated():
    nul = chr(0)
    sur = chr(0xD800)
    r = run(output(
        summary="a" + nul + sur + "b" * 2000,
        change_request="c" * 5000,
        triage=[{"finding_ref": "F1", "verdict": "confirmed", "note": "n" + nul + "x" * 500}],
        findings=[finding(title="t" * 600, description="d" * 5000, why="w" * 5000,
                          suggested_fix="s" * 5000)],
    ))
    assert r.summary == "a" + "b" * 1499
    assert len(r.change_request) == 4000
    verdict, note = r.triage["F1"]
    assert verdict == "confirmed" and note == "n" + "x" * 399
    f = r.findings[0]
    assert len(f.title) == 512
    assert len(f.description) == 4000 and len(f.why) == 4000 and len(f.suggested_fix) == 4000


# --- triage ------------------------------------------------------------------------------


def test_triage_refs_and_verdicts():
    r = run(output(triage=[
        {"finding_ref": "F1", "verdict": "likely_false_positive", "note": "test file"},
        {"finding_ref": "F1", "verdict": "confirmed", "note": "second wins? no"},
        {"finding_ref": "F9", "verdict": "confirmed", "note": "unknown ref"},
        {"finding_ref": "F2", "verdict": "maybe", "note": "bad verdict"},
        {"finding_ref": "F2"},
        "F2",
    ]))
    assert r.triage == {"F1": ("likely_false_positive", "test file")}
    assert r.stats["triage_ignored"] == 3
    assert r.stats["dropped_bad_entry"] == 2


# --- findings ----------------------------------------------------------------------------


def test_valid_finding_kept():
    r = run(output(findings=[finding()]))
    assert r.findings == [AiFinding(
        path="app/io.py", start_line=5, end_line=5, severity="high", confidence="medium",
        title="eval of file contents", description="Untrusted data is evaluated.",
        why="Arbitrary code execution.", suggested_fix="Use json.loads.",
        evidence="return eval(data)", standard="",
    )]


def test_suggested_fix_none_stays_none():
    r = run(output(findings=[finding(suggested_fix=None)]))
    assert r.findings[0].suggested_fix is None


def test_path_not_in_pr():
    r = run(output(findings=[finding(path="app/elsewhere.py"), finding(path="../app/io.py")]))
    assert r.findings == []
    assert r.stats["dropped_path_not_in_pr"] == 2


@pytest.mark.parametrize(
    "start,end",
    [(0, 1), (-3, 4), (6, 5), (True, 5), (5, 5.0), ("5", 5)],
)
def test_bad_lines(start, end):
    r = run(output(findings=[finding(start_line=start, end_line=end)]))
    assert r.findings == []
    assert r.stats["dropped_bad_lines"] + r.stats["dropped_bad_entry"] == 1
    if isinstance(start, int) and isinstance(end, int) and not isinstance(start, bool):
        assert r.stats["dropped_bad_lines"] == 1


def test_end_clamped_to_start_plus_50():
    r = run(output(findings=[finding(start_line=4, end_line=900, evidence="eval(data)")]))
    assert r.findings[0].start_line == 4 and r.findings[0].end_line == 54


def test_outside_diff():
    r = run(output(findings=[finding(start_line=9, end_line=10, evidence="fh.write(str(value))")]))
    assert r.findings == []
    assert r.stats["dropped_outside_diff"] == 1


def test_partial_overlap_with_changed_range_is_kept():
    r = run(output(findings=[finding(start_line=5, end_line=7, evidence="def save(path")]))
    assert len(r.findings) == 1


def test_evidence_with_different_whitespace_is_accepted():
    r = run(output(findings=[finding(evidence="  return   eval(data)\n\n")]))
    assert len(r.findings) == 1


def test_evidence_across_lines_and_within_window():
    # line 3 is changed; the window [1, 5] lets the quote span lines 4-5
    ev = "data = open(path).read()\n    return eval(data)"
    r = run(output(findings=[finding(start_line=3, end_line=3, evidence=ev)]))
    assert len(r.findings) == 1


def test_evidence_with_diff_prefixes_is_accepted():
    ev = "+    data = open(path).read()\n+    return eval(data)"
    r = run(output(findings=[finding(start_line=4, end_line=5, evidence=ev)]))
    assert len(r.findings) == 1
    r = run(output(findings=[finding(evidence="-    return eval(data)")]))
    assert len(r.findings) == 1


def test_evidence_absent_or_outside_window():
    r = run(output(findings=[
        finding(evidence="return pickle.loads(data)"),
        # line 9 exists in the file but is outside [3, 7]
        finding(start_line=5, end_line=5, evidence="fh.write(str(value))"),
        finding(evidence="eval(d"),  # under 8 normalised characters
        finding(evidence="   \n  "),
    ]))
    assert r.findings == []
    assert r.stats["dropped_evidence_missing"] == 4


def test_file_unavailable():
    r = run(output(findings=[finding(path="app/gone.py", start_line=1, end_line=1)]))
    assert r.findings == []
    assert r.stats["dropped_file_unavailable"] == 1


def test_duplicate_of_tool_finding():
    tools = [ToolFindingKey("app/io.py", 7, 8)]  # expanded to [5, 10]
    r = run(output(findings=[finding()]), tool_findings=tools)
    assert r.findings == []
    assert r.stats["dropped_duplicate_of_tool"] == 1
    # same lines on another path, or far away, is not a duplicate
    tools = [ToolFindingKey("app/other.py", 5, 5), ToolFindingKey("app/io.py", 8, 9)]
    r = run(output(findings=[finding()]), tool_findings=tools)
    assert len(r.findings) == 1


def test_over_cap_keeps_highest_severity_then_lowest_line():
    # Six distinct findings (titles and evidence differ: none is an AI-vs-AI duplicate).
    fs = [
        finding(severity="low", start_line=3, end_line=3, evidence="def load(path):",
                title="t-low"),
        finding(severity="info", start_line=3, end_line=3, evidence="def load(path)",
                title="t-info"),
        finding(severity="high", start_line=5, end_line=5, title="t-high5"),
        finding(severity="medium", start_line=4, end_line=4,
                evidence="data = open(path).read()", title="t-medium4"),
        finding(severity="high", start_line=4, end_line=4, evidence="open(path).read()",
                title="t-high4"),
        finding(path="app/other.py", severity="medium", start_line=2, end_line=2,
                evidence="compute_value(x)", title="t-other"),
    ]
    r = run(output(findings=fs), ai_max_ai_findings=3)
    assert [(f.severity, f.start_line) for f in r.findings] == [
        ("high", 4), ("high", 5), ("medium", 2)
    ]
    assert r.stats["dropped_over_cap"] == 3


def test_enum_and_type_violations_are_bad_entries():
    r = run(output(findings=[
        finding(severity="urgent"),
        finding(confidence="certain"),
        finding(title=None),
        finding(suggested_fix=5),
        {k: v for k, v in finding().items() if k != "why"},
        "not a dict",
    ]))
    assert r.findings == []
    assert r.stats["dropped_bad_entry"] == 6


def test_critical_severity_is_capped_at_high():
    r = run(output(findings=[finding(severity="critical")]))
    assert r.findings[0].severity == "high"


def test_counters_always_ints():
    r = run(output(findings=[finding(), finding(path="nope.py")]))
    assert all(type(r.stats[k]) is int for k in STAT_KEYS)
    assert r.stats["dropped_path_not_in_pr"] == 1


def test_ai_vs_ai_duplicates_dropped_before_the_cap():
    fs = [
        finding(start_line=5, end_line=5, title="eval of file contents"),
        finding(start_line=5, end_line=5, title="  EVAL of   file contents"),  # same title
        finding(start_line=5, end_line=5, title="other title"),  # same path/start/evidence
        finding(severity="medium", start_line=4, end_line=4, evidence="open(path).read()",
                title="file handle leak"),
    ]
    r = run(output(findings=fs), ai_max_ai_findings=2)
    assert [(f.severity, f.start_line, f.title) for f in r.findings] == [
        ("high", 5, "eval of file contents"), ("medium", 4, "file handle leak"),
    ]
    assert r.stats["dropped_duplicate_ai"] == 2
    assert r.stats["dropped_over_cap"] == 0


def test_evidence_copied_with_line_number_prefix_is_accepted():
    for evidence in ("5 +    return eval(data)", " 4 +    data = open(path).read()"):
        r = run(output(findings=[finding(start_line=4, end_line=5, evidence=evidence)]))
        assert len(r.findings) == 1, evidence
