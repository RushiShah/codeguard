"""Rule-based review recommendation. Pure logic, no I/O, never reads AI output.

The level comes only from tool-confirmed findings, tool run coverage, the regression
risk level and input completeness. ``ai_suspected`` findings can only raise
``no_blocking_issues_found`` to ``review_carefully`` (high or critical severity); they
never cause ``request_changes``, never lower a level and never remove a reason.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

REQUEST_CHANGES = "request_changes"
REVIEW_CAREFULLY = "review_carefully"
NO_BLOCKING = "no_blocking_issues_found"

MAX_REASONS = 20
MAX_REASON_LEN = 200
EVIDENCE_LINE = "this is evidence from automated checks, not an approval"
AI_HIGH_REASON = "AI-suspected high-severity issue (unverified)"

_SEVERITIES = ("critical", "high", "medium", "low", "info")
_BLOCKING = ("critical", "high")


@dataclass(frozen=True)
class ToolRunSummary:
    tool: str
    status: str
    error: str | None


@dataclass(frozen=True)
class FindingSummary:
    tool: str
    source: str
    severity: str
    in_diff: bool


@dataclass(frozen=True)
class Recommendation:
    level: str
    reasons: list[str]


def _sev(value: str) -> str:
    return value if value in _SEVERITIES else "info"


def _clip(line: str) -> str:
    return line if len(line) <= MAX_REASON_LEN else line[: MAX_REASON_LEN - 3] + "..."


def compute_recommendation(
    risk_level: str | None,
    tool_runs: Sequence[ToolRunSummary],
    findings: Sequence[FindingSummary],
    inputs_incomplete: bool,
) -> Recommendation:
    per_tool: dict[str, Counter] = {}
    ai_high = False
    for fd in findings:
        if not fd.in_diff:
            continue
        sev = _sev(fd.severity)
        if fd.source == "tool_confirmed":
            per_tool.setdefault(fd.tool, Counter())[sev] += 1
        elif fd.source == "ai_suspected" and sev in _BLOCKING:
            ai_high = True

    blocking = any(c[s] for c in per_tool.values() for s in _BLOCKING)
    medium = any(c["medium"] for c in per_tool.values())

    reasons: list[str] = []
    for tool in sorted(per_tool):
        parts = [f"{per_tool[tool][s]} {s}" for s in _SEVERITIES if per_tool[tool][s]]
        reasons.append(f"{tool}: {', '.join(parts)} in changed lines")

    risk_text = "not available" if risk_level is None else risk_level
    reasons.append(f"regression risk: {risk_text}")
    risk_needs_care = risk_level != "low"

    coverage = False
    for run in sorted(tool_runs, key=lambda r: r.tool):
        if run.status != "ok" or run.error:
            coverage = True
            detail = run.status if run.status != "ok" else "ok"
            if run.error:
                detail = f"{detail}, {run.error}"
            reasons.append(f"{run.tool} did not complete cleanly ({detail})")

    if inputs_incomplete:
        reasons.append("review inputs incomplete: some changes may not have been analyzed")
    if ai_high:
        reasons.append(AI_HIGH_REASON)

    if blocking:
        level = REQUEST_CHANGES
    elif risk_needs_care or medium or coverage or inputs_incomplete or ai_high:
        level = REVIEW_CAREFULLY
    else:
        level = NO_BLOCKING

    reasons = [_clip(r) for r in reasons]
    if len(reasons) > MAX_REASONS:
        extra = len(reasons) - MAX_REASONS
        reasons = reasons[:MAX_REASONS] + [f"... and {extra} more"]
    if level == NO_BLOCKING:
        reasons.append(EVIDENCE_LINE)
    return Recommendation(level, reasons)
