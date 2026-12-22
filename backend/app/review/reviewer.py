"""Review orchestration: the deterministic recommendation plus, when allowed, the AI review.

``review_revision`` flushes but never commits (the caller owns the transaction). Order:

1. Load the revision's tool runs, findings, analysis and changed files.
2. Gates, before any context is built or the provider factory is called: a ``tools_only``
   project (``skipped_privacy``), a blank ``ai_provider`` (``disabled``), the monthly token
   cap (``budget_exceeded``).
3. The provider factory (resolved at call time, see ``provider.get_provider``), then the
   context; a context with nothing reviewable (no patch and no finding referenceable)
   makes no call (``unavailable``/``empty_context``). Then, only when
   ``settings.standards_enabled``, the project's effective guidance standards (sent in the
   system prompt and checked by the validator; ``stats["standards_guidance_rules"]``). One
   provider call, never retried
   here: an ``LLMError`` is recorded by its category only (``failed``, or ``unavailable``
   for ``LLMNotConfigured``); any other exception propagates (job retry) with nothing
   written.
4. ``validate_ai_output`` (a ``ValueError`` is ``failed``/``bad_output``; it drops AI-vs-AI
   duplicates before its findings cap), then the raw-path mapping.
5. One savepoint: the usage row, the revision's previous AI findings deleted and triage
   reset, new AI findings and triage written, the ``Review`` row replaced. Tool findings
   are never modified except ``triage``/``triage_note``.

The review row is always written: an AI outage never blocks the deterministic result.
The model's ``change_request`` is stored as a draft only; nothing is posted anywhere.
"""

import hashlib
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingestion.store import SnapshotStore
from app.models import (
    Finding,
    LlmUsage,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Review,
    RevisionAnalysis,
    SnapshotFile,
    ToolRun,
)
from app.review.ai import context as ai_context
from app.review.ai import provider as ai_provider
from app.review.ai.context import ReviewContext, _Sanitizer
from app.review.ai.prompt import (
    OUTPUT_SCHEMA,
    GuidanceRule,
    build_system_prompt,
    select_standards,
)
from app.review.ai.types import LLMError, LLMNotConfigured, LLMProvider, LLMRequest
from app.review.ai.validate import AiFinding, AiReview, ToolFindingKey, validate_ai_output
from app.review.index.types import clean_text
from app.review.tools.runner import expected_tool_names
from app.review.verdict import FindingSummary, ToolRunSummary, compute_recommendation
from app.standards import service as standards_service
from app.standards.rules import SUGGESTION_EVIDENCE_SEPARATOR, validate_rule_fields

log = logging.getLogger(__name__)

AI_TOOL = "ai"
AI_RULE = "ai:review"
STANDARD_RULE_PREFIX = "standard:"
AI_SOURCE = "ai_suspected"
TOOL_SOURCE = "tool_confirmed"
AI_TITLE_FALLBACK = "AI-suspected issue"

_TITLE_MAX = 512
_TEXT_MAX = 4000
_SNIPPET_MAX = 2000
_MODEL_MAX = 64
_PROVIDER_MAX = 32
_LF = chr(10)
_CR = chr(13)
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class ReviewOutcome:
    status: str  # "done" | "noop"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _month_start(now: datetime) -> datetime:
    now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(
        timezone.utc
    )
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _tokens_this_month(session: Session, now: datetime) -> int:
    total = session.scalar(
        select(func.coalesce(func.sum(LlmUsage.input_tokens + LlmUsage.output_tokens), 0))
        .where(LlmUsage.created_at >= _month_start(now))
    )
    return int(total or 0)


def tokens_this_month(session: Session, now: datetime) -> int:
    """Input + output tokens recorded in ``llm_usage`` since the start of ``now``'s UTC
    month: the figure the monthly token cap (``ai_monthly_token_cap``) is checked against."""
    return _tokens_this_month(session, now)


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _ranges(raw: object) -> list[list[int]]:
    out: list[list[int]] = []
    if not isinstance(raw, list):
        return out
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            continue
        a, b = entry
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (a, b)):
            continue
        if 1 <= a <= b:
            out.append([a, b])
    return out


class _HeadLines:
    """Head-snapshot lines by shown (cleaned) path, read once per path. Any store failure,
    an unknown or ambiguous path, a binary or missing snapshot file: ``None``."""

    def __init__(self, store: SnapshotStore, snapshot_id: uuid.UUID | None,
                 raw_by_shown: dict[str, str], readable: set[str]) -> None:
        self._store = store
        self._snapshot_id = snapshot_id
        self._raw_by_shown = raw_by_shown
        self._readable = readable
        self._cache: dict[str, list[str] | None] = {}

    def __call__(self, shown: str) -> list[str] | None:
        if shown in self._cache:
            return self._cache[shown]
        lines = self._read(shown)
        self._cache[shown] = lines
        return lines

    def _read(self, shown: str) -> list[str] | None:
        raw = self._raw_by_shown.get(shown)
        if raw is None or self._snapshot_id is None or raw not in self._readable:
            return None
        try:
            data = self._store.get(self._snapshot_id, raw)
            text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else None
        except Exception:  # unavailable, whatever the store's failure type
            return None
        if text is None:
            return None
        return [line[:-1] if line.endswith(_CR) else line for line in text.split(_LF)]


def _norm_title(title: str) -> str:
    return _WS.sub(" ", title).strip().casefold()


def _fingerprint(raw_path: str, start: int, evidence: str) -> str:
    return hashlib.sha256(f"ai|{raw_path}|{start}|{evidence}".encode("utf-8")).hexdigest()


def _dedupe(findings: list[AiFinding], raw_by_shown: dict[str, str]) -> tuple[list, int]:
    """Drop an AI finding that repeats an earlier one: same path, overlapping lines and the
    same normalised title, or the same stored fingerprint. The first one wins."""
    kept: list[tuple[AiFinding, str, str]] = []
    seen_fp: set[str] = set()
    dropped = 0
    for f in findings:
        raw = raw_by_shown.get(f.path)
        if raw is None:  # validated paths are always mapped; never store an unmapped one
            dropped += 1
            continue
        fp = _fingerprint(raw, f.start_line, f.evidence)
        title = _norm_title(f.title)
        if fp in seen_fp or any(
            k.path == f.path and _norm_title(k.title) == title
            and f.start_line <= k.end_line and k.start_line <= f.end_line
            for k, _, _ in kept
        ):
            dropped += 1
            continue
        seen_fp.add(fp)
        kept.append((f, raw, fp))
    return kept, dropped


def guidance_rules(
    session: Session,
    project: Project,
    settings: Settings,
    snapshot_id: uuid.UUID | None = None,
) -> tuple[GuidanceRule, ...]:
    """The project's effective guidance standards as sent to the model, ecosystem-filtered
    by ``snapshot_id`` (the PR head under review, or a scanned snapshot): none (and no
    query) when standards are disabled; a stored row that no longer validates is skipped."""
    if not settings.standards_enabled:
        return ()
    out: list[GuidanceRule] = []
    skipped = 0
    for row in standards_service.effective_rules(
        session, project, kinds=("guidance",), snapshot_id=snapshot_id
    ):
        try:
            rule = validate_rule_fields(
                key=row.key, title=row.title, kind=row.kind, ecosystem=row.ecosystem,
                severity=row.severity, guidance=row.guidance, semgrep_yaml=row.semgrep_yaml,
            )
        except ValueError:  # RuleError included
            skipped += 1
            continue
        if rule.kind == "guidance" and rule.guidance:
            text = rule.guidance
            if row.origin == "suggested":
                # The draft's evidence line is for the owner, not the review prompt.
                head, sep, _ = text.rpartition(SUGGESTION_EVIDENCE_SEPARATOR)
                if sep and head.strip():
                    text = head.strip()
            out.append(GuidanceRule(rule.key, rule.severity, text))
    if skipped:
        log.info("standards: guidance rules skipped=%d", skipped)
    return select_standards(out)


@dataclass
class _Ai:
    status: str
    error: str | None = None
    model: str | None = None
    summary: str | None = None
    change_request: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    usage: tuple[str, str, int, int] | None = None  # status, model, input, output
    provider: str = ""
    stats: dict | None = None
    ctx: ReviewContext | None = None
    review: AiReview | None = None
    findings: list | None = None  # (AiFinding, raw path, fingerprint)


def _run_ai(
    session: Session,
    store: SnapshotStore,
    revision: PullRequestRevision,
    settings: Settings,
    project: Project | None,
    tool_rows: list[Finding],
    factory: Callable[[Settings], LLMProvider] | None,
    now: datetime,
) -> _Ai:
    if project is not None and project.privacy_mode == "tools_only":
        return _Ai("skipped_privacy")
    if project is None:
        return _Ai("skipped_privacy")  # privacy unknown: fail closed, nothing leaves
    if not (settings.ai_provider or "").strip():
        return _Ai("disabled")
    if _tokens_this_month(session, now) >= settings.ai_monthly_token_cap:
        return _Ai("budget_exceeded")

    make = factory if factory is not None else ai_provider.get_provider  # call-time lookup
    try:
        llm = make(settings)
    except LLMNotConfigured as exc:
        return _Ai("unavailable", exc.category)
    except LLMError as exc:
        return _Ai("failed", exc.category)
    provider_name = clean_text(str(getattr(llm, "name", "") or "unknown"), _PROVIDER_MAX)

    ctx = ai_context.build_context(session, revision, settings)
    stats = dict(ctx.stats)
    if not ctx.files and not ctx.finding_refs:
        return _Ai("unavailable", "empty_context", stats=stats, ctx=ctx)

    guidance = guidance_rules(session, project, settings, revision.snapshot_id)
    stats["standards_guidance_rules"] = len(guidance)
    request = LLMRequest(
        system=build_system_prompt(settings.ai_max_ai_findings, guidance),
        user=ctx.text,
        schema=OUTPUT_SCHEMA,
        max_tokens=settings.ai_max_output_tokens,
    )
    try:
        resp = llm.complete_json(request)
    except LLMError as exc:
        status = "unavailable" if isinstance(exc, LLMNotConfigured) else "failed"
        return _Ai(
            status, exc.category, provider=provider_name, stats=stats, ctx=ctx,
            usage=("error", clean_text(settings.ai_model, _MODEL_MAX), 0, 0),
        )

    model = clean_text(str(resp.model or ""), _MODEL_MAX) or clean_text(
        settings.ai_model, _MODEL_MAX
    )
    tin, tout = _count(resp.input_tokens), _count(resp.output_tokens)
    base = {"model": model, "input_tokens": tin, "output_tokens": tout,
            "usage": ("ok", model, tin, tout), "provider": provider_name, "ctx": ctx}

    # Validation inputs, all keyed by the shown (cleaned) path; the raw DB path is used
    # only to read the snapshot and to store findings.
    shown_of = _Sanitizer(ctx.boundary)
    raw_by_shown: dict[str, str] = {}
    ambiguous: set[str] = set()
    ranges: dict[str, list[list[int]]] = {}
    for path, changed in session.execute(
        select(PullRequestFile.path, PullRequestFile.changed_ranges).where(
            PullRequestFile.revision_id == revision.id
        )
    ):
        shown = shown_of(path)
        if shown in raw_by_shown:
            ambiguous.add(shown)
        raw_by_shown[shown] = path
        ranges[shown] = _ranges(changed)
    for shown in ambiguous:  # two raw paths shown alike: neither can be checked
        raw_by_shown.pop(shown, None)
        ranges.pop(shown, None)
    readable = set(session.scalars(
        select(SnapshotFile.path).where(
            SnapshotFile.snapshot_id == revision.snapshot_id, SnapshotFile.is_binary.is_(False)
        )
    )) if revision.snapshot_id is not None else set()
    lookup = _HeadLines(store, revision.snapshot_id, raw_by_shown, readable)
    tool_keys = [
        ToolFindingKey(shown_of(f.path), f.start_line, f.end_line) for f in tool_rows
    ]

    try:
        review = validate_ai_output(
            resp.data, ctx, lookup, ranges, tool_keys, settings,
            standards={g.key: g for g in guidance},
        )
    except ValueError:
        return _Ai("failed", "bad_output", stats=stats, **base)

    # validate_ai_output already drops AI-vs-AI duplicates before its cap; this pass maps
    # shown paths to raw ones and catches anything left (counted together).
    kept, dup = _dedupe(review.findings, raw_by_shown)
    stats.update(review.stats)
    stats["dropped_duplicate_ai"] = review.stats.get("dropped_duplicate_ai", 0) + dup
    # Model text is redacted for well-known token formats and stripped of the boundary
    # before it is stored (defence in depth: the model never saw a raw secret).
    out = _Sanitizer(ctx.boundary)
    return _Ai(
        "done", None,
        summary=out(review.summary, one_line=False),
        change_request=out(review.change_request, one_line=False),
        stats=stats, review=review,
        findings=[(f, raw, fp) for f, raw, fp in kept],
        **base,
    )


def missing_review_inputs(
    session: Session, revision: PullRequestRevision, settings: Settings
) -> bool:
    """True when the revision's analysis row is missing, or a known enabled tool
    (``expected_tool_names``) has no ``tool_runs`` row. Shared by the review job's
    readiness wait and the stored ``inputs_incomplete`` flag."""
    has_analysis = session.scalar(
        select(RevisionAnalysis.id).where(RevisionAnalysis.revision_id == revision.id).limit(1)
    ) is not None
    if not has_analysis:
        return True
    expected = expected_tool_names(settings)
    if not expected:
        return False
    present = set(session.scalars(
        select(ToolRun.tool).where(ToolRun.revision_id == revision.id).distinct()
    ))
    return not expected <= present


def review_revision(
    session: Session,
    store: SnapshotStore,
    revision: PullRequestRevision,
    settings: Settings,
    *,
    provider_factory: Callable[[Settings], LLMProvider] | None = None,
    now: Callable[[], datetime] | None = None,
) -> ReviewOutcome:
    """Store the revision's ``Review`` (and AI findings/triage when the AI ran)."""
    if revision.status != "ready":
        return ReviewOutcome("noop")
    clock = now if now is not None else _utcnow
    at = clock()

    pr = session.get(PullRequest, revision.pull_request_id)
    project = session.get(Project, pr.project_id) if pr is not None else None
    runs = list(session.scalars(select(ToolRun).where(ToolRun.revision_id == revision.id)))
    tool_rows = list(session.scalars(
        select(Finding).where(Finding.revision_id == revision.id, Finding.source == TOOL_SOURCE)
    ))
    analysis = session.scalars(
        select(RevisionAnalysis).where(RevisionAnalysis.revision_id == revision.id)
    ).first()
    inputs_incomplete = missing_review_inputs(session, revision, settings)

    ai = _run_ai(session, store, revision, settings, project, tool_rows, provider_factory, at)

    out = _Sanitizer(ai.ctx.boundary) if ai.ctx is not None else None
    nested = session.begin_nested()
    try:
        if ai.usage is not None:
            u_status, u_model, u_in, u_out = ai.usage
            session.add(LlmUsage(
                organization_id=revision.organization_id, revision_id=revision.id,
                provider=ai.provider or "unknown", model=u_model or "unknown",
                input_tokens=u_in, output_tokens=u_out, status=u_status, created_at=at,
            ))
        # The previous AI review's output is replaced whatever happens to this one.
        session.execute(
            delete(Finding).where(Finding.revision_id == revision.id,
                                  Finding.source == AI_SOURCE)
        )
        session.execute(
            update(Finding).where(Finding.revision_id == revision.id)
            .values(triage=None, triage_note=None)
        )
        new_ai: list[Finding] = []
        if ai.status == "done" and ai.review is not None and out is not None:
            for f, raw, fp in ai.findings or []:
                row = Finding(
                    organization_id=revision.organization_id,
                    revision_id=revision.id,
                    tool=AI_TOOL,
                    rule_id=STANDARD_RULE_PREFIX + f.standard if f.standard else AI_RULE,
                    severity=f.severity,
                    confidence=f.confidence,
                    source=AI_SOURCE,
                    title=out(f.title, _TITLE_MAX) or AI_TITLE_FALLBACK,
                    description=out(f.description, _TEXT_MAX, one_line=False),
                    path=raw,
                    start_line=f.start_line,
                    end_line=f.end_line,
                    snippet=out(f.evidence, _SNIPPET_MAX, one_line=False),
                    why=out(f.why, _TEXT_MAX, one_line=False),
                    suggested_fix=None if f.suggested_fix is None
                    else out(f.suggested_fix, _TEXT_MAX, one_line=False),
                    in_diff=True,
                    fingerprint=fp,
                )
                session.add(row)
                new_ai.append(row)
            tool_ids = {f.id for f in tool_rows}
            for ref, (verdict, note) in ai.review.triage.items():
                fid = ai.ctx.finding_refs.get(ref)
                if fid is None or fid not in tool_ids:
                    continue
                session.execute(
                    update(Finding)
                    .where(Finding.id == fid, Finding.revision_id == revision.id,
                           Finding.source == TOOL_SOURCE)
                    .values(triage=verdict, triage_note=out(note, one_line=False))
                )

        rec = compute_recommendation(
            analysis.risk_level if analysis is not None else None,
            [ToolRunSummary(r.tool, r.status, r.error) for r in runs],
            [FindingSummary(f.tool, f.source, f.severity, f.in_diff) for f in tool_rows]
            + [FindingSummary(f.tool, f.source, f.severity, f.in_diff) for f in new_ai],
            inputs_incomplete,
        )
        session.execute(delete(Review).where(Review.revision_id == revision.id))
        session.add(Review(
            organization_id=revision.organization_id,
            revision_id=revision.id,
            recommendation=rec.level,
            recommendation_reasons=rec.reasons,
            risk_level=analysis.risk_level if analysis is not None else None,
            ai_status=ai.status,
            ai_error=ai.error,
            ai_model=ai.model,
            ai_summary=ai.summary if ai.status == "done" else None,
            ai_change_request=ai.change_request if ai.status == "done" else None,
            input_tokens=ai.input_tokens,
            output_tokens=ai.output_tokens,
            inputs_incomplete=inputs_incomplete,
            stats=ai.stats or {},
        ))
        session.flush()
        nested.commit()
    except BaseException:
        try:
            nested.rollback()
        except Exception as exc:
            # Type name only: a DB error's text and traceback can hold bound parameters.
            log.warning("review cleanup: rollback failed (%s)", type(exc).__name__)
        raise

    # Ids, enums and counts only: never the prompt, the reply, a key or error text.
    log.info(
        "review: revision %s ai_status=%s recommendation=%s input_tokens=%d output_tokens=%d",
        revision.id, ai.status, rec.level, ai.input_tokens, ai.output_tokens,
    )
    return ReviewOutcome("done")
