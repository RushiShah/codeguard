"""Validation of the model's reply: every AI claim is untrusted until checked against the diff.

``validate_ai_output`` raises ``ValueError("bad shape")`` only when the top level is wrong;
each bad triage entry or finding is skipped and counted in ``AiReview.stats`` instead.
A finding survives only when its path is a file whose patch the model saw, its lines are
valid and overlap the file's changed ranges, its ``evidence`` quote appears in the head
snapshot near those lines, and no tool finding already covers the same lines. A finding
that repeats an earlier (higher-ranked) one is dropped before the ``ai_max_ai_findings`` cap.

A finding naming an owner standard (non-empty ``standard``) survives only when that key is
one of the guidance rules sent with the prompt; its severity is then clamped to at most
the rule's severity (never raised). When no standards were sent, a non-empty ``standard``
is cleared (``standard_ignored``) and the finding is checked as usual. A missing
``standard`` counts as empty; a present non-string one makes the entry bad.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from app.config import Settings
from app.review.ai.context import ReviewContext
from app.review.ai.prompt import GuidanceRule
from app.review.index.types import clean_text

SUMMARY_MAX = 1500
CHANGE_REQUEST_MAX = 4000
NOTE_MAX = 400
TITLE_MAX = 512
TEXT_MAX = 4000  # description, why, suggested_fix
EVIDENCE_MAX = 2000
STANDARD_MAX = 128
PATH_MAX = 4096
EVIDENCE_MIN = 8  # normalised characters
MAX_SPAN = 50  # end_line is clamped to start_line + MAX_SPAN
WINDOW = 2  # evidence may sit this many lines around the claimed range
TOOL_OVERLAP = 2  # a tool finding's range is widened by this much for dedupe

VERDICTS = ("confirmed", "likely_false_positive", "unsure")
SEVERITIES = ("high", "medium", "low", "info")
CONFIDENCES = ("high", "medium", "low")
_SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}
# Standard rules may also be "critical"; lower rank = more severe.
_RULE_RANK = {"critical": -1, **_SEVERITY_RANK}

STAT_KEYS = (
    "dropped_path_not_in_pr",
    "dropped_bad_lines",
    "dropped_outside_diff",
    "dropped_evidence_missing",
    "dropped_file_unavailable",
    "dropped_duplicate_of_tool",
    "dropped_duplicate_ai",
    "dropped_over_cap",
    "dropped_bad_entry",
    "dropped_unknown_standard",
    "standard_ignored",
    "triage_ignored",
)

_TEXT_FIELDS = ("path", "title", "description", "why", "evidence")
_WS = re.compile(r"\s+")
# The head line number the context puts before each patch line ("  12 +code").
_LINE_NUMBER = re.compile("^ {0,12}[0-9]{1,9} ", re.MULTILINE)


@dataclass(frozen=True)
class ToolFindingKey:
    path: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class AiFinding:
    path: str
    start_line: int
    end_line: int
    severity: str
    confidence: str
    title: str
    description: str
    why: str
    suggested_fix: str | None
    evidence: str
    standard: str = ""  # the owner standard's key, empty when none


@dataclass(frozen=True)
class AiReview:
    summary: str
    change_request: str
    triage: dict[str, tuple[str, str]]
    findings: list[AiFinding]
    stats: dict[str, int]


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _norm(s: str) -> str:
    return _WS.sub(" ", s).strip()


def _unprefixed(s: str) -> str:
    return "\n".join(
        line[1:] if line[:1] in ("+", "-", " ") else line for line in s.split("\n")
    )


def _ranges(raw: object) -> list[tuple[int, int]]:
    out = []
    if isinstance(raw, list):
        for r in raw:
            if (isinstance(r, (list, tuple)) and len(r) == 2 and _is_int(r[0])
                    and _is_int(r[1])):
                out.append((r[0], r[1]))
    return out


def _overlaps(start: int, end: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= b and a <= end for a, b in ranges)


def _evidence_found(evidence: str, lines: list[str], start: int, end: int) -> bool:
    lo = max(1, start - WINDOW)
    hi = min(len(lines), end + WINDOW)
    window = _norm("\n".join(lines[lo - 1:hi]))
    if not window:
        return False
    unnumbered = _unprefixed(_LINE_NUMBER.sub("", evidence))
    for candidate in (_norm(evidence), _norm(_unprefixed(evidence)), _norm(unnumbered)):
        if len(candidate) >= EVIDENCE_MIN and candidate in window:
            return True
    return False


def _dedupe(findings: list[AiFinding], stats: dict[str, int]) -> list[AiFinding]:
    """Drop a finding that repeats an earlier one: same path and start line and evidence,
    or same path, overlapping lines and the same normalised title. The first one wins."""
    kept: list[AiFinding] = []
    seen: set[tuple[str, int, str]] = set()
    for f in findings:
        key = (f.path, f.start_line, f.evidence)
        title = _norm(f.title).casefold()
        if key in seen or any(
            k.path == f.path and _norm(k.title).casefold() == title
            and f.start_line <= k.end_line and k.start_line <= f.end_line
            for k in kept
        ):
            stats["dropped_duplicate_ai"] += 1
            continue
        seen.add(key)
        kept.append(f)
    return kept


def _parse_finding(raw: object) -> dict | None:
    """The finding's cleaned fields, or None when it does not match the schema's shape."""
    if not isinstance(raw, dict):
        return None
    if any(not isinstance(raw.get(k), str) for k in _TEXT_FIELDS):
        return None
    if not (_is_int(raw.get("start_line")) and _is_int(raw.get("end_line"))):
        return None
    severity = raw.get("severity")
    if severity == "critical":
        severity = "high"  # cannot come from the schema; capped if it ever does
    if severity not in SEVERITIES or raw.get("confidence") not in CONFIDENCES:
        return None
    fix = raw.get("suggested_fix", ...)
    if fix is not None and not isinstance(fix, str):
        return None
    standard = raw.get("standard", "")  # missing: no standard (older replies omit it)
    if not isinstance(standard, str):
        return None
    return {
        "path": clean_text(raw["path"], PATH_MAX),
        "start_line": raw["start_line"],
        "end_line": raw["end_line"],
        "severity": severity,
        "confidence": raw["confidence"],
        "title": clean_text(raw["title"], TITLE_MAX),
        "description": clean_text(raw["description"], TEXT_MAX),
        "why": clean_text(raw["why"], TEXT_MAX),
        "suggested_fix": None if fix is None else clean_text(fix, TEXT_MAX),
        "evidence": clean_text(raw["evidence"], EVIDENCE_MAX),
        "standard": clean_text(standard, STANDARD_MAX).strip(),
    }


def validate_ai_output(
    data: object,
    ctx: ReviewContext,
    lookup: Callable[[str], list[str] | None],
    changed_ranges: dict[str, list[list[int]]],
    tool_findings: list[ToolFindingKey],
    settings: Settings,
    standards: Mapping[str, GuidanceRule] | None = None,
) -> AiReview:
    """Check the model's JSON reply against the review context and the head snapshot.

    ``standards``: the guidance rules sent with the prompt, by key (None: none sent)."""
    if not isinstance(data, dict):
        raise ValueError("bad shape")
    summary = data.get("summary")
    change_request = data.get("change_request")
    triage_raw = data.get("triage")
    findings_raw = data.get("findings")
    if not (isinstance(summary, str) and isinstance(change_request, str)
            and isinstance(triage_raw, list) and isinstance(findings_raw, list)):
        raise ValueError("bad shape")

    stats = {k: 0 for k in STAT_KEYS}

    triage: dict[str, tuple[str, str]] = {}
    for entry in triage_raw:
        if not (isinstance(entry, dict) and isinstance(entry.get("finding_ref"), str)
                and isinstance(entry.get("verdict"), str)
                and isinstance(entry.get("note"), str)):
            stats["dropped_bad_entry"] += 1
            continue
        ref = entry["finding_ref"]
        if ref not in ctx.finding_refs or entry["verdict"] not in VERDICTS or ref in triage:
            stats["triage_ignored"] += 1
            continue
        triage[ref] = (entry["verdict"], clean_text(entry["note"], NOTE_MAX))

    tools: dict[str, list[tuple[int, int]]] = {}
    for t in tool_findings:
        tools.setdefault(clean_text(t.path, PATH_MAX), []).append(
            (t.start_line - TOOL_OVERLAP, max(t.end_line, t.start_line) + TOOL_OVERLAP)
        )

    kept: list[AiFinding] = []
    for raw in findings_raw:
        f = _parse_finding(raw)
        if f is None:
            stats["dropped_bad_entry"] += 1
            continue
        if f["standard"] and not standards:
            # No standards were offered: the model's value means nothing, keep the finding.
            f["standard"] = ""
            stats["standard_ignored"] += 1
        if f["standard"]:
            rule = standards.get(f["standard"])
            if rule is None:
                stats["dropped_unknown_standard"] += 1
                continue
            cap_rank = _RULE_RANK.get(rule.severity, _SEVERITY_RANK["info"])
            if _SEVERITY_RANK[f["severity"]] < cap_rank:
                f["severity"] = SEVERITIES[cap_rank]
        path = f["path"]
        if path not in ctx.files:
            stats["dropped_path_not_in_pr"] += 1
            continue
        start, end = f["start_line"], f["end_line"]
        if not 1 <= start <= end:
            stats["dropped_bad_lines"] += 1
            continue
        end = f["end_line"] = min(end, start + MAX_SPAN)
        if not _overlaps(start, end, _ranges(changed_ranges.get(path))):
            stats["dropped_outside_diff"] += 1
            continue
        lines = lookup(path)
        if lines is None:
            stats["dropped_file_unavailable"] += 1
            continue
        if not _evidence_found(f["evidence"], lines, start, end):
            stats["dropped_evidence_missing"] += 1
            continue
        if _overlaps(start, end, tools.get(path, [])):
            stats["dropped_duplicate_of_tool"] += 1
            continue
        kept.append(AiFinding(**f))

    kept.sort(key=lambda x: (_SEVERITY_RANK[x.severity], x.start_line))  # stable
    kept = _dedupe(kept, stats)
    cap = max(0, int(settings.ai_max_ai_findings))
    stats["dropped_over_cap"] = max(0, len(kept) - cap)

    return AiReview(
        summary=clean_text(summary, SUMMARY_MAX),
        change_request=clean_text(change_request, CHANGE_REQUEST_MAX),
        triage=triage,
        findings=kept[:cap],
        stats=stats,
    )
