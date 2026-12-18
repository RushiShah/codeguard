"""The exact Markdown CodeGuard would post to a pull request, and the hash the owner approves.

Pure functions over database rows: nothing here calls GitHub or writes to the database.

Much of the rendered text is attacker-influenced (the PR author controls code, titles and
comments that tool findings and AI text quote), and it is posted under the owner's GitHub
identity. Every piece of such text goes through ``neutralise`` before it is placed in a
template: it cannot mention or notify anyone, embed raw HTML or images, or contain the
``codeguard:`` text our hidden markers use. The markers themselves are appended by this
module after neutralising.

The preview hash covers the summary body and the selected, eligible inline comments, so the
owner approves exactly the text that would be posted.
"""

import hashlib
import json
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import (
    Finding,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Review,
    ReviewDraft,
)
from app.review.index.types import clean_text

_BS = chr(92)
_NL = chr(10)
_ZWSP = chr(0x200B)
_MARKER_TEXT = "codeguard:"
# A mention (``@name``, ``@org/team``), or a commit autolink (``owner/repo@<sha>``): any
# ``@`` followed by 7 or more hex characters, whatever precedes it.
_MENTION = re.compile(r"(?<![A-Za-z0-9_])@(?=[A-Za-z0-9_])|@(?=[0-9A-Fa-f]{7})")
# An issue/PR cross reference (``#123``, ``owner/repo#123``).
_ISSUE_REF = re.compile("#(?=[0-9])")
_APPROVAL = re.compile(
    _BS + "b(lgtm|approved|safe[- ]to[- ]merge|ready to merge|good to merge"
    "|looks good to me|ship it)" + _BS + "b", re.IGNORECASE)
_BREAKS = re.compile("[" + chr(13) + chr(10) + chr(9) + "]+")
# Any run of backslashes before a pipe collapses to exactly one: cmark-gfm pairs
# backslashes, so a user backslash could otherwise unescape our pipe escape.
_PIPE = re.compile(re.escape(_BS) + "*" + re.escape("|"))

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
INLINE_SEVERITIES = ("critical", "high", "medium")

RECOMMENDATION_WORDS = {
    "request_changes": "Request changes",
    "review_carefully": "Review carefully",
    "no_blocking_issues_found": "No blocking issues found by automated checks",
}

TITLE_MAX = 200
RULE_MAX = 80
WHERE_MAX = 120
SEVERITY_MAX = 16
REASON_MAX = 300
AI_LINE_MAX = 400
HEADER_MAX = 200
WHY_MAX = 1500
FIX_MAX = 800
INLINE_BODY_MAX = 4000

MAX_REASONS = 15
MAX_TABLE_ROWS = 20
MAX_AI_BULLETS = 10
MAX_DRAFT_BULLETS = 20

NO_BLOCKING_TEXT = "No blocking issues were found by the automated checks."
DRAFT_INTRO = "Please address the following before this can be merged:"
TRUNCATED = "… (truncated)"

OUTSIDE = "outside changed lines"
NOT_IN_PR = "file not in PR"
OVER_LIMIT = "over limit"

WARN_UNKNOWN_ID = "unknown inline id ignored"
WARN_LIMIT = "inline limit applied"
WARN_NO_DRAFT = "no draft saved, using default text"
WARN_APPROVAL = "draft text contains approval wording"


@dataclass(frozen=True)
class InlineCandidate:
    finding_id: uuid.UUID
    path: str
    line: int
    severity: str
    title: str
    body: str
    eligible: bool
    reason: str | None
    # Not in the brief's field list: eligible candidates over the limit stay eligible but
    # are not selected (reason "over limit"); only selected ones are posted and hashed.
    selected: bool


@dataclass(frozen=True)
class Preview:
    summary_body: str
    inline: list[InlineCandidate]
    hash: str
    warnings: list[str]


# --- neutralising ----------------------------------------------------------------------


def _strip_markers(text: str) -> str:
    """Remove every ``codeguard:`` (ASCII case-insensitive), including ones that removal
    itself would form (``codecodeguard:guard:``). One pass with a stack: linear time."""
    if _MARKER_TEXT not in text.lower():
        return text
    n = len(_MARKER_TEXT)
    out: list[str] = []
    for ch in text:
        out.append(ch)
        if ch == ":" and len(out) >= n and "".join(out[-n:]).lower() == _MARKER_TEXT:
            del out[-n:]
    return "".join(out)


def neutralise(text: str) -> str:
    """Make untrusted text inert for a GitHub comment. Idempotent; never raises."""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    s = clean_text(text, len(text))
    s = _strip_markers(s)
    s = s.replace("<", "&lt;")
    s = s.replace("![", "!" + _BS + "[")
    s = _MENTION.sub("@" + _ZWSP, s)
    s = _ISSUE_REF.sub("#" + _ZWSP, s)
    return s.strip()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _u16(text: str) -> int:
    """Length in UTF-16 code units, the unit GitHub's body limits may count in."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _clip16(text: str, limit: int) -> str:
    """Clip to at most ``limit`` UTF-16 code units, ending in an ellipsis when cut."""
    if _u16(text) <= limit:
        return text
    used = 0
    for k, ch in enumerate(text):
        used += 2 if ord(ch) > 0xFFFF else 1
        if used > limit - 1:
            return text[:k].rstrip() + "…"
    return text


def _quote(text: str) -> str:
    """Render multi-line untrusted Markdown as a blockquote. Fences, headings, setext
    underlines and lists stay inside the quote, which the following blank line closes.
    ``splitlines`` also splits on a bare CR, which Markdown treats as a line ending."""
    return _NL.join("> " + ln if ln.strip() else ">" for ln in text.splitlines())


def _line(text: object, limit: int) -> str:
    """Neutralised single line, clipped."""
    return _clip(_BREAKS.sub(" ", neutralise(text)), limit)


def cell(text: object, limit: int) -> str:
    """Neutralised Markdown table cell: one line, pipes escaped, clipped."""
    # Clip before escaping (the escape regex is linear only on bounded input), then
    # again, since escaping can lengthen the text.
    short = _clip(_BREAKS.sub(" ", neutralise(text)), limit)
    return _clip(_PIPE.sub(_BS + _BS + "|", short), limit)


# --- shared helpers ---------------------------------------------------------------------


def _rank(f: Finding) -> int:
    return SEVERITY_RANK.get(f.severity, len(SEVERITY_RANK))


def _order(f: Finding) -> tuple:
    line = f.start_line if type(f.start_line) is int else 0
    return (_rank(f), str(f.path), line, str(f.id))


def _in_diff(findings: Sequence[Finding], source: str) -> list[Finding]:
    return sorted((f for f in findings if f.in_diff and f.source == source), key=_order)


def _one(value: object) -> str:
    """Every whitespace run (newlines included) collapsed to one space."""
    return " ".join(str(value).split())


def _more(n: int) -> str:
    return f"…and {n} more"


# --- default draft ----------------------------------------------------------------------


def default_draft_text(review: Review, findings: Sequence[Finding]) -> str:
    """The AI change request when the AI review finished, else a fixed text listing the
    in-diff tool-confirmed findings. Not neutralised here (that happens at render time)."""
    request = review.ai_change_request
    if review.ai_status == "done" and isinstance(request, str) and request.strip():
        return request
    return _tool_draft_text(findings)


def _tool_draft_text(findings: Sequence[Finding]) -> str:
    """The deterministic draft: the in-diff tool-confirmed findings, else NO_BLOCKING_TEXT."""
    tool = _in_diff(findings, "tool_confirmed")
    if not tool:
        return NO_BLOCKING_TEXT
    bullets = [
        "- {}:{} — {} ({})".format(_one(f.path), f.start_line, _one(f.title), _one(f.rule_id))
        for f in tool[:MAX_DRAFT_BULLETS]
    ]
    text = DRAFT_INTRO + _NL + _NL + _NL.join(bullets)
    if len(tool) > MAX_DRAFT_BULLETS:
        text += _NL + _NL + _more(len(tool) - MAX_DRAFT_BULLETS)
    return text


# --- summary ----------------------------------------------------------------------------


def _reasons(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    out = []
    for r in raw:
        if isinstance(r, str):
            line = _line(r, REASON_MAX)
            if line:
                out.append(line)
    return out


def _row(f: Finding) -> str:
    return "| {} | {} | {} | {} |".format(
        cell(f.severity, SEVERITY_MAX),
        cell(f"{f.path}:{f.start_line}", WHERE_MAX),
        cell(f.rule_id, RULE_MAX),
        cell(f.title, TITLE_MAX),
    )


def _ai_bullet(f: Finding) -> str:
    text = f"{f.severity} · {f.path}:{f.start_line} — {_clip(str(f.title), TITLE_MAX)}"
    return "- (unverified) " + _line(text, AI_LINE_MAX)


def render_summary(
    review: Review,
    draft_body: str | None,
    findings: Sequence[Finding],
    *,
    number: int,
    head_sha: str,
    max_chars: int,
) -> str:
    """The summary comment. ``draft_body`` None (or blank after neutralising) means no
    draft: the default text is used. The draft is rendered as a blockquote.

    At most ``max_chars`` UTF-16 code units: AI bullets are dropped first, then table
    rows, then reasons; the draft is truncated only when it alone does not fit. The
    heading, the draft, the marker and the footer are always present."""
    words = RECOMMENDATION_WORDS.get(review.recommendation, RECOMMENDATION_WORDS[
        "review_carefully"])
    reasons = _reasons(review.recommendation_reasons)
    draft = neutralise(draft_body) if draft_body is not None else ""
    if not draft:
        draft = neutralise(default_draft_text(review, findings))
    if not draft:
        # The AI change request neutralised to nothing (e.g. only marker text): that is
        # not "no blocking issues", so fall back to the tool findings' text.
        draft = neutralise(_tool_draft_text(findings))
    rows = [_row(f) for f in _in_diff(findings, "tool_confirmed")]
    ai = [_ai_bullet(f) for f in _in_diff(findings, "ai_suspected")]
    marker = f"<!-- codeguard:summary pr={int(number)} -->"
    footer = f"Revision {_line(str(head_sha)[:7], 7)} · generated by CodeGuard"

    def listing(items: list[str], shown: int, empty: str | None) -> list[str]:
        if not items:
            return [empty] if empty else []
        out = []
        if shown:
            out.append(_NL.join(items[:shown]))
        if len(items) > shown:
            out.append(_more(len(items) - shown))
        return out

    def table(shown: int) -> list[str]:
        out = listing(rows, shown, "None.")
        if shown:
            head = "| severity | where | rule | title |" + _NL + "| --- | --- | --- | --- |"
            out[0] = head + _NL + out[0]
        return out

    def assemble(n_reasons: int, n_rows: int, n_ai: int, body: str) -> str:
        blocks = [
            "### CodeGuard review",
            "> Automated evidence for the reviewer — not an approval.",
            f"**Recommendation:** {words}",
            *listing(["- " + r for r in reasons], n_reasons, None),
            "#### Requested changes",
            *([body] if body else []),
            "#### Tool-confirmed findings (changed lines)",
            *table(n_rows),
            "#### AI-suspected (unverified)",
            *listing(ai, n_ai, "None."),
            marker,
            footer,
        ]
        return (_NL + _NL).join(blocks)

    counts = [min(len(reasons), MAX_REASONS), min(len(rows), MAX_TABLE_ROWS),
              min(len(ai), MAX_AI_BULLETS)]
    quoted = _quote(draft)
    out = assemble(*counts, quoted)
    for i in (2, 1, 0):  # lowest priority first: AI list, table rows, reasons
        while _u16(out) > max_chars and counts[i] > 0:
            counts[i] -= 1
            out = assemble(*counts, quoted)
    if _u16(out) > max_chars:
        # Longest draft prefix whose quoted, marked rendering fits (binary search).
        def cut(k: int) -> str:
            return assemble(*counts, _quote(draft[:k].rstrip() + _NL + _NL + TRUNCATED))

        lo, hi = 0, len(draft)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _u16(cut(mid)) <= max_chars:
                lo = mid
            else:
                hi = mid - 1
        out = cut(lo)
    return out


# --- inline comments --------------------------------------------------------------------


def _ranges(raw: object) -> list[tuple[int, int]]:
    if not isinstance(raw, list):
        return []
    out = []
    for entry in raw:
        if (isinstance(entry, (list, tuple)) and len(entry) == 2
                and all(type(v) is int for v in entry) and 1 <= entry[0] <= entry[1]):
            out.append((entry[0], entry[1]))
    return out


def _fingerprint(value: object) -> str:
    kept = "".join(c for c in str(value) if c.isascii() and c.isalnum())[:16]
    if kept:
        return kept
    raw = str(value).encode("utf-8", "surrogatepass")
    return hashlib.sha256(raw).hexdigest()[:16]


def _inline_body(f: Finding) -> str:
    label = f.tool if f.source == "tool_confirmed" else "AI-suspected (unverified)"
    # The title goes in the header block behind a bold label, so it can never start a
    # line: no fence, heading, quote, list or setext underline can open from it.
    header = _line(f"**{f.severity}** · {label} · {f.rule_id}", HEADER_MAX)
    title = _line(f.title, TITLE_MAX)
    parts = [header + (_NL + "**Title:** " + title if title else "")]
    why = f.why if isinstance(f.why, str) and f.why.strip() else f.description
    detail = _clip(neutralise(why), WHY_MAX)
    if detail:
        parts.append(_quote(detail))
    if isinstance(f.suggested_fix, str) and f.suggested_fix.strip():
        parts.append(_quote(_clip(neutralise("Suggested fix: " + f.suggested_fix), FIX_MAX)))
    marker = f"<!-- codeguard:finding fp={_fingerprint(f.fingerprint)} -->"
    body = (_NL + _NL).join(p for p in parts if p)
    # A clipped prefix of quoted lines is still quoted lines.
    body = _clip16(body, INLINE_BODY_MAX - _u16(marker) - 2)
    return body + _NL + _NL + marker


def inline_candidates(
    findings: Sequence[Finding],
    changed_ranges: Mapping[str, object],
    *,
    max_inline: int,
    inline_ids: Collection[uuid.UUID] = (),
) -> tuple[list[InlineCandidate], list[str]]:
    """Every inline candidate of the findings (sorted severity, path, line) with its
    eligibility and selection, plus the selection warnings."""
    pool = sorted(
        (f for f in findings if f.in_diff and (
            (f.source == "tool_confirmed" and f.severity in INLINE_SEVERITIES)
            or f.source == "ai_suspected")),
        key=_order,
    )
    requested = {str(i) for i in inline_ids}
    known = {str(f.id) for f in pool}
    warnings = []
    if requested - known:
        warnings.append(WARN_UNKNOWN_ID)

    out = []
    taken = 0
    limited = False
    for f in pool:
        line = f.start_line
        if f.path not in changed_ranges:
            eligible, reason = False, NOT_IN_PR
        elif type(line) is int and line >= 1 and any(
                lo <= line <= hi for lo, hi in _ranges(changed_ranges[f.path])):
            eligible, reason = True, None
        else:
            eligible, reason = False, OUTSIDE
        selected = False
        if eligible and str(f.id) in requested:
            if taken < max_inline:
                selected = True
                taken += 1
            else:
                reason = OVER_LIMIT
                limited = True
        out.append(InlineCandidate(
            finding_id=f.id, path=f.path, line=line, severity=f.severity,
            title=_line(f.title, TITLE_MAX), body=_inline_body(f), eligible=eligible,
            reason=reason, selected=selected,
        ))
    if limited:
        warnings.append(WARN_LIMIT)
    return out, warnings


# --- hash and preview -------------------------------------------------------------------


def preview_hash(summary_body: str, inline: Sequence[InlineCandidate]) -> str:
    chosen = sorted((c for c in inline if c.eligible and c.selected),
                    key=lambda c: str(c.finding_id))
    payload = json.dumps(
        {"summary": summary_body,
         "inline": [[str(c.finding_id), c.path, c.line, c.body] for c in chosen]},
        ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_preview(
    session: Session,
    revision: PullRequestRevision,
    settings: Settings,
    *,
    inline_ids: Collection[uuid.UUID] = (),
) -> Preview:
    """Render what would be posted for the revision. Three reads; no writes."""
    org = revision.organization_id
    row = session.execute(
        select(Review, ReviewDraft, PullRequest.number)
        .select_from(Review)
        .join(PullRequestRevision, PullRequestRevision.id == Review.revision_id)
        .join(PullRequest, PullRequest.id == PullRequestRevision.pull_request_id)
        .outerjoin(ReviewDraft, ReviewDraft.revision_id == Review.revision_id)
        .where(Review.revision_id == revision.id, Review.organization_id == org)
    ).first()
    if row is None:
        raise LookupError("no review")
    review, draft, number = row

    findings = list(session.scalars(
        select(Finding).where(Finding.revision_id == revision.id,
                              Finding.organization_id == org,
                              Finding.in_diff.is_(True))
    ))
    ranges: dict[str, list] = {}
    for path, raw in session.execute(
        select(PullRequestFile.path, PullRequestFile.changed_ranges).where(
            PullRequestFile.revision_id == revision.id, PullRequestFile.organization_id == org)
    ):
        ranges.setdefault(path, []).extend(raw if isinstance(raw, list) else [])

    body = draft.body if draft is not None and neutralise(draft.body) else None
    summary_body = render_summary(
        review, body, findings, number=number,
        head_sha=revision.head_sha, max_chars=settings.summary_max_chars,
    )
    inline, warnings = inline_candidates(
        findings, ranges, max_inline=settings.post_max_inline, inline_ids=inline_ids)
    if body is None:
        warnings.append(WARN_NO_DRAFT)
    effective = body if body is not None else default_draft_text(review, findings)
    if _APPROVAL.search(neutralise(effective)):
        warnings.append(WARN_APPROVAL)
    return Preview(summary_body, inline, preview_hash(summary_body, inline), warnings)
