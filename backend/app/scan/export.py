"""Markdown export of a scan.

Every value that comes from a repository, a tool or the AI (paths, titles, snippets,
descriptions, names, summaries) is placed inside a fenced block whose fence is longer than
any backtick run in its content, so it cannot close the fence or become structure. The
document has no tables and no raw user text outside fences; headings are fixed strings
and numbers. Newlines are collapsed in single-line values, control and bidi characters are
dropped. AI-written text is labeled as such.
"""
import re

from app.scan.report import ScanDetailOut, ScanFindingOut

MAX_RENDERED = 500
SNIPPET_MAX = 800
TEXT_MAX = 1500
TITLE_MAX = 300
AI_LABEL = "AI-suggested, untrusted"

_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_LINEBREAKS = re.compile("[\r\n\u0085\u2028\u2029\x0b\x0c]+")
_TICKS = re.compile("`+")


def _text(value: object, limit: int) -> str:
    """Multi-line text: control chars dropped, CRLF normalised, cut to ``limit``."""
    s = str(value if value is not None else "").replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", s)[:limit]


def _line(value: object, limit: int) -> str:
    """One line: every line break run becomes one space."""
    s = _CONTROL.sub("", _LINEBREAKS.sub(" ", str(value if value is not None else "")))
    return s[:limit]


def fenced(content: str) -> str:
    longest = max((len(m.group()) for m in _TICKS.finditer(content)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{content}\n{fence}"


def _finding_block(n: int, f: ScanFindingOut) -> list[str]:
    origin = AI_LABEL if f.source == "ai_suspected" else "confirmed by a tool"
    where = f"{_line(f.path, 1024)}:{f.start_line}" + (
        f"-{f.end_line}" if f.end_line != f.start_line else ""
    )
    head = [
        f"{where}",
        f"[{_line(f.tool, 32)}] {_line(f.rule_id, 255)}",
        _line(f.title, TITLE_MAX),
    ]
    out = [f"#### {n}. {f.severity} ({f.confidence} confidence) - {origin}", "", fenced("\n".join(head))]
    if f.snippet:
        out += ["", "Code:", fenced(_text(f.snippet, SNIPPET_MAX))]
    prose = []
    for label, value in (
        ("Description", f.description), ("Why it matters", f.why),
        ("Suggested fix (a suggestion only, not applied)", f.suggested_fix),
    ):
        if value:
            prose.append(f"{label}: {_text(value, TEXT_MAX)}")
    if prose:
        title = f"Details ({AI_LABEL}):" if f.source == "ai_suspected" else "Details:"
        out += ["", title, fenced("\n".join(prose))]
    if f.triage:
        note = f"{f.triage}: {_text(f.triage_note, 500)}" if f.triage_note else f.triage
        out += ["", f"Triage ({AI_LABEL}):", fenced(_text(note, 600))]
    return out + [""]


def render_markdown(
    detail: ScanDetailOut, top: list[ScanFindingOut], findings: list[ScanFindingOut]
) -> str:
    c = detail.counts
    total = sum(c.by_severity.values())
    out = [
        "# CodeGuard codebase scan report", "",
        fenced("\n".join([
            f"Project: {_line(detail.project_name, 255)}",
            f"Snapshot: {_line(detail.snapshot_ref, 255)}",
            f"Scan: {detail.id}",
            f"Status: {_line(detail.status, 16)}",
        ])), "",
        "Fixes shown below are suggestions only; nothing was changed in the code.", "",
        "## Summary", "",
        f"- Findings: {total}",
    ]
    out += [f"- {s}: {n}" for s, n in c.by_severity.items()]
    out += [f"- Confirmed by a tool: {c.by_source.get('tool_confirmed', 0)}",
            f"- {AI_LABEL}: {c.by_source.get('ai_suspected', 0)}",
            f"- Marked likely false positive by the AI (not counted): {detail.likely_false_positive}",
            ""]
    if detail.ai_summary:
        out += [f"AI summary ({AI_LABEL}):", fenced(_text(detail.ai_summary, 3000)), ""]
    out += ["## Coverage gaps", ""]
    if not detail.gaps:
        out += ["No gaps recorded.", ""]
    for g in detail.gaps:
        if not isinstance(g, dict):
            continue
        out += [
            f"- {_line(g.get('kind', ''), 40)} ({int(g.get('count') or 0)})",
            "",
            fenced("\n".join(
                [_line(g.get("detail", ""), 300)]
                + [_line(e, 200) for e in (g.get("examples") or [])[:5]]
            )), "",
        ]
    out += ["## Hotspots", ""]
    if not detail.hotspots:
        out += ["No hotspots ranked.", ""]
    else:
        out += [fenced("\n".join(
            f"{h.score:g} {_line(h.path, 1024)} ({_line(', '.join(h.reasons), 200)})"
            for h in detail.hotspots[:50]
        )), ""]
    out += ["## Top findings", ""]
    if not top:
        out += ["None.", ""]
    for i, f in enumerate(top, 1):
        out += _finding_block(i, f)
    out += ["## All findings", ""]
    shown = findings[:MAX_RENDERED]
    omitted = max(0, total - len(shown))
    if omitted:
        out += [f"Showing {len(shown)} of {total} findings; {omitted} more not shown.", ""]
    last = None
    for i, f in enumerate(shown, 1):
        if f.severity != last:
            last = f.severity
            out += [f"### Severity: {f.severity}", ""]
        out += _finding_block(i, f)
    return "\n".join(out).rstrip("\n") + "\n"
