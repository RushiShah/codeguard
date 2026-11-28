import itertools

import pytest

from app.review.verdict import (
    EVIDENCE_LINE,
    MAX_REASONS,
    FindingSummary,
    Recommendation,
    ToolRunSummary,
    compute_recommendation,
)

OK = ToolRunSummary("ruff", "ok", None)


def f(severity="high", tool="ruff", source="tool_confirmed", in_diff=True):
    return FindingSummary(tool, source, severity, in_diff)


def rec(risk="low", runs=(OK,), findings=(), incomplete=False):
    return compute_recommendation(risk, list(runs), list(findings), incomplete)


def test_clean_low_risk_is_no_blocking_with_evidence_line():
    r = rec()
    assert isinstance(r, Recommendation)
    assert r.level == "no_blocking_issues_found"
    assert EVIDENCE_LINE in r.reasons
    assert EVIDENCE_LINE == "this is evidence from automated checks, not an approval"
    assert any("low" in x for x in r.reasons)


def test_no_runs_and_no_findings_still_no_blocking_when_low():
    assert rec(runs=()).level == "no_blocking_issues_found"


@pytest.mark.parametrize("sev", ["critical", "high"])
def test_in_diff_tool_critical_or_high_requests_changes(sev):
    r = rec(findings=[f(sev), f(sev, tool="bandit")])
    assert r.level == "request_changes"
    assert any("bandit" in x and sev in x for x in r.reasons)
    assert any("ruff" in x and sev in x for x in r.reasons)


def test_out_of_diff_high_does_not_count():
    r = rec(findings=[f("critical", in_diff=False)])
    assert r.level == "no_blocking_issues_found"


def test_medium_in_diff_is_review_carefully_and_out_of_diff_is_not():
    r = rec(findings=[f("medium")])
    assert r.level == "review_carefully"
    assert any("medium" in x for x in r.reasons)
    assert rec(findings=[f("medium", in_diff=False)]).level == "no_blocking_issues_found"


def test_low_and_info_in_diff_do_not_escalate_but_are_counted():
    r = rec(findings=[f("low"), f("info")])
    assert r.level == "no_blocking_issues_found"
    assert any("1 low" in x for x in r.reasons)


@pytest.mark.parametrize("risk", ["high", "medium", "unknown"])
def test_risk_levels_needing_care(risk):
    r = rec(risk=risk)
    assert r.level == "review_carefully"
    assert any(risk in x for x in r.reasons)


def test_none_risk_is_review_carefully_not_available():
    r = rec(risk=None)
    assert r.level == "review_carefully"
    assert any("not available" in x for x in r.reasons)


def test_high_risk_with_tool_high_is_request_changes_and_names_risk():
    r = rec(risk="high", findings=[f("high")])
    assert r.level == "request_changes"
    assert any("high" in x and "risk" in x for x in r.reasons)


@pytest.mark.parametrize(
    "run,expected",
    [
        (ToolRunSummary("semgrep", "unavailable", None), "semgrep did not complete cleanly (unavailable)"),
        (ToolRunSummary("semgrep", "failed", "timeout"), "semgrep did not complete cleanly (failed)"),
        (ToolRunSummary("semgrep", "weird", None), "semgrep did not complete cleanly (unrecognised)"),
        (ToolRunSummary("semgrep", "ok", "partial scan"), "semgrep: partial scan (see tool-runs)"),
    ],
)
def test_tool_run_coverage_problem(run, expected):
    r = rec(runs=[OK, run])
    assert r.level == "review_carefully"
    assert r.reasons == ["regression risk: low", expected]


def test_error_text_is_never_echoed():
    r = rec(runs=[ToolRunSummary("semgrep", "failed", "secret detail xyz")])
    assert not any("xyz" in x for x in r.reasons)


def test_empty_or_whitespace_error_is_not_a_problem():
    for err in ("", "   ", chr(10) + " "):
        assert rec(runs=[ToolRunSummary("semgrep", "ok", err)]).level == "no_blocking_issues_found"


def test_tool_name_sanitised_and_clipped():
    r = rec(runs=[ToolRunSummary("a b/" + "x" * 100, "failed", None)])
    line = r.reasons[1]
    assert line.startswith("a?b?" + "x" * 28 + " did not")


def test_inputs_incomplete():
    r = rec(incomplete=True)
    assert r.level == "review_carefully"
    assert r.reasons == [
        "regression risk: low",
        "review inputs incomplete: some changes may not have been analyzed",
    ]


def test_ai_high_in_diff_is_review_carefully():
    for sev in ("high", "critical"):
        r = rec(findings=[f(sev, source="ai_suspected")])
        assert r.level == "review_carefully"
        assert r.reasons == ["regression risk: low", "AI-suspected high-severity issue (unverified)"]


def test_ai_never_requests_changes_or_escalates():
    r = rec(findings=[f("critical", source="ai_suspected")] * 5)
    assert r.level == "review_carefully"
    for sev in ("medium", "low", "info"):
        assert rec(findings=[f(sev, source="ai_suspected")]).level == "no_blocking_issues_found"
    assert rec(findings=[f("high", source="ai_suspected", in_diff=False)]).level == (
        "no_blocking_issues_found"
    )


def test_ai_cannot_downgrade_or_remove_reasons():
    base = rec(findings=[f("high")])
    r = rec(findings=[f("high")] + [f("info", source="ai_suspected")] * 10)
    assert r.level == "request_changes"
    assert all(x in r.reasons for x in base.reasons)
    careful = rec(risk="high")
    r2 = rec(risk="high", findings=[f("low", source="ai_suspected")])
    assert r2.level == careful.level == "review_carefully"
    assert all(x in r2.reasons for x in careful.reasons)


def test_ai_findings_not_counted_in_severity_lines():
    r = rec(findings=[f("high", source="ai_suspected")])
    assert not any("ruff" in x for x in r.reasons)


def test_unknown_source_ignored():
    assert rec(findings=[f("critical", source="mystery")]).level == "no_blocking_issues_found"


def test_unknown_severity_treated_as_info():
    r = rec(findings=[f("bogus")])
    assert r.level == "no_blocking_issues_found"
    assert any("1 info" in x for x in r.reasons)


def test_reason_order_is_rule_order_then_tool_alphabetical():
    r = rec(
        risk="high",
        runs=[ToolRunSummary("zeta", "failed", None), ToolRunSummary("alpha", "failed", None)],
        findings=[f("high", tool="zz"), f("high", tool="aa")],
        incomplete=True,
    )
    idx = lambda s: next(i for i, x in enumerate(r.reasons) if s in x)  # noqa: E731
    assert idx("aa") < idx("zz") < idx("risk") < idx("alpha") < idx("zeta") < idx("incomplete")


def test_deterministic_and_input_order_independent():
    a = [f("high", tool="b"), f("high", tool="a"), f("medium", tool="a")]
    assert rec(findings=a) == rec(findings=list(reversed(a)))


def test_finding_lines_capped_and_fixed_reasons_survive():
    findings = [f("high", tool=f"t{i:02d}") for i in range(30)] + [f("critical", tool="zz")]
    runs = [ToolRunSummary("semgrep", "failed", None)]
    r = rec(risk="high", runs=runs, findings=findings + [f("high", source="ai_suspected")],
            incomplete=True)
    assert r.level == "request_changes"
    assert r.reasons[0] == "zz: 1 critical in changed lines"  # highest severity first
    assert r.reasons[MAX_REASONS] == "... and 11 more"
    assert r.reasons[MAX_REASONS + 1:] == [
        "regression risk: high",
        "semgrep did not complete cleanly (failed)",
        "review inputs incomplete: some changes may not have been analyzed",
        "AI-suspected high-severity issue (unverified)",
    ]


def test_many_failed_runs_are_all_kept():
    runs = [ToolRunSummary(f"t{i:02d}", "failed", None) for i in range(40)]
    assert len(rec(runs=runs).reasons) == 41


def test_evidence_line_only_when_no_blocking():
    assert EVIDENCE_LINE not in rec(risk="high").reasons
    assert EVIDENCE_LINE not in rec(findings=[f("high")]).reasons


def test_odd_risk_string_is_unrecognised_and_careful():
    r = rec(risk="LOW")
    assert r.level == "review_carefully"
    assert r.reasons == ["regression risk: unrecognised"]


def test_ai_unknown_severity_is_ignored():
    assert rec(findings=[f("bogus", source="ai_suspected")]).level == "no_blocking_issues_found"


def test_tool_critical_wins_over_everything():
    r = rec(
        risk=None,
        runs=[ToolRunSummary("semgrep", "failed", None)],
        findings=[f("critical"), f("high", source="ai_suspected")],
        incomplete=True,
    )
    assert r.level == "request_changes"


def test_safe_substring_is_withheld():
    r = rec(runs=[ToolRunSummary("unsafe", "failed", None)], findings=[f("high", tool="unsafe")])
    assert r.reasons[0] == "reason withheld"
    assert "reason withheld" in r.reasons[1:]
    assert not any("safe" in x.lower() for x in r.reasons)


def test_exact_reasons_single_rules():
    assert rec(findings=[f("high")]).reasons == [
        "ruff: 1 high in changed lines", "regression risk: low"]
    assert rec(findings=[f("medium")]).reasons == [
        "ruff: 1 medium in changed lines", "regression risk: low"]
    assert rec(risk="medium").reasons == ["regression risk: medium"]
    assert rec().reasons == ["regression risk: low", EVIDENCE_LINE]


@pytest.mark.parametrize(
    "risk,runs,findings,incomplete",
    [
        (risk, runs, findings, inc)
        for risk, runs, findings, inc in itertools.product(
            ["low", "medium", "high", "unknown", None, "unsafe", "SAFE"],
            [
                [OK],
                [ToolRunSummary("semgrep", "failed", "timeout")],
                [ToolRunSummary("semgrep", "unavailable", None)],
                [ToolRunSummary("unsafe-tool", "ok", "this is safe")],
            ],
            [
                [],
                [f("critical")],
                [f("medium")],
                [f("high", source="ai_suspected")],
                [f("info"), f("bogus", source="x")],
                [f("high", tool="Safe tool")],
            ],
            [False, True],
        )
    ],
)
def test_never_says_safe(risk, runs, findings, incomplete):
    r = compute_recommendation(risk, runs, findings, incomplete)
    assert r.level in {"request_changes", "review_carefully", "no_blocking_issues_found"}
    assert r.reasons
    assert not any("safe" in x.lower() for x in r.reasons)
    if r.level == "no_blocking_issues_found":
        assert EVIDENCE_LINE in r.reasons
