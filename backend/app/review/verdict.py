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


_RISK_LEVELS = ("low", "medium", "high", "unknown")
_RUN_STATUSES = ("ok", "unavailable", "timeout", "failed", "output_too_large")
_WITHHELD = "reason withheld"
_NAME_OK = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")


def _sev(value: str) -> str:
    return value if value in _SEVERITIES else "info"


def _clip(line: str) -> str:
    return line if len(line) <= MAX_REASON_LEN else line[: MAX_REASON_LEN - 3] + "..."


def _name(tool: str) -> str:
    return "".join(c if c in _NAME_OK else "?" for c in str(tool)[:32])


def _scrub(line: str) -> str:
    return _WITHHELD if "safe" in line.lower() else line


def _rank(counts: Counter) -> int:
    return next(i for i, s in enumerate(_SEVERITIES) if counts[s])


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

    # Only these per-tool lines are capped; the fixed reasons below are never cut.
    finding_lines: list[str] = []
    for tool in sorted(per_tool, key=lambda t: (_rank(per_tool[t]), t)):
        parts = [f"{per_tool[tool][s]} {s}" for s in _SEVERITIES if per_tool[tool][s]]
        finding_lines.append(f"{_name(tool)}: {', '.join(parts)} in changed lines")
    if len(finding_lines) > MAX_REASONS:
        extra = len(finding_lines) - MAX_REASONS
        finding_lines = finding_lines[:MAX_REASONS] + [f"... and {extra} more"]

    if risk_level is None:
        risk_text = "not available"
    elif risk_level in _RISK_LEVELS:
        risk_text = risk_level
    else:
        risk_text = "unrecognised"
    fixed = [f"regression risk: {risk_text}"]

    coverage = False
    for run in sorted(tool_runs, key=lambda r: r.tool):
        partial = isinstance(run.error, str) and bool(run.error.strip())
        if run.status != "ok":
            coverage = True
            status = run.status if run.status in _RUN_STATUSES else "unrecognised"
            fixed.append(f"{_name(run.tool)} did not complete cleanly ({status})")
        elif partial:
            coverage = True
            fixed.append(f"{_name(run.tool)}: partial scan (see tool-runs)")

    if inputs_incomplete:
        fixed.append("review inputs incomplete: some changes may not have been analyzed")
    if ai_high:
        fixed.append(AI_HIGH_REASON)

    if blocking:
        level = REQUEST_CHANGES
    elif risk_level != "low" or medium or coverage or inputs_incomplete or ai_high:
        level = REVIEW_CAREFULLY
    else:
        level = NO_BLOCKING

    reasons = finding_lines + fixed
    if level == NO_BLOCKING:
        reasons.append(EVIDENCE_LINE)
    return Recommendation(level, [_scrub(_clip(r)) for r in reasons])
