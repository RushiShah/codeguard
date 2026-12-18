import hashlib
import hmac
import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.projects import ProjectOut, _get_project
from app.auth import require_user
from app.config import Settings, get_settings
from app.db import get_session
from app.models import (
    Finding,
    Job,
    PostedComment,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Review,
    RevisionAnalysis,
    ReviewDraft,
    ToolRun,
)
from app.org import get_or_create_default_org
from app.review.jobs import enqueue
from app.review.post.poster import dedupe_key
from app.review.post.render import build_preview, default_draft_text
from app.review.tools.normalize import SEVERITIES
from app.review.tools.runner import BUILTIN_ADAPTERS

router = APIRouter(tags=["pulls"], dependencies=[Depends(require_user)])


class ReviewToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_enabled: bool


class PollOut(BaseModel):
    queued: bool


class PullOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    number: int
    title: str
    author: str
    state: str
    draft: bool
    base_ref: str
    head_ref: str
    head_repo: str
    html_url: str
    latest_head_sha: str
    latest_revision_status: str | None


class RevisionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    head_sha: str
    base_sha: str
    status: str
    error: str | None
    snapshot_id: uuid.UUID | None
    files_total: int
    patches_truncated: bool
    created_at: datetime


class PullDetailOut(PullOut):
    revisions: list[RevisionOut]


class FileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    previous_path: str | None
    status: str
    additions: int
    deletions: int
    patch_available: bool
    changed_ranges: list


class FileWithPatchOut(FileOut):
    patch: str | None


class AnalysisOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    revision_id: uuid.UUID
    status: str
    risk_level: str
    risk_reasons: list
    changed_symbols: list
    impacts: list
    stats: dict
    created_at: datetime


class FindingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tool: str
    rule_id: str
    severity: str
    confidence: str
    source: str
    title: str
    description: str
    path: str
    start_line: int
    end_line: int
    snippet: str
    why: str
    suggested_fix: str | None
    in_diff: bool
    # AI triage of a tool finding (advisory; never hides it): confirmed,
    # likely_false_positive or unsure. The note is untrusted AI text.
    triage: str | None
    triage_note: str | None


class ReviewOut(BaseModel):
    """The stored review. ``ai_summary`` and ``ai_change_request`` are AI-generated,
    untrusted text (escape when displaying); the recommendation never comes from them."""

    revision_id: uuid.UUID
    recommendation: str
    recommendation_reasons: list
    risk_level: str | None
    ai_status: str
    ai_error: str | None
    ai_model: str | None
    ai_summary: str | None
    ai_change_request: str | None
    inputs_incomplete: bool
    input_tokens: int
    output_tokens: int
    stats: dict
    created_at: datetime
    counts: dict[str, dict[str, int]]


class FindingsPage(BaseModel):
    items: list[FindingOut]
    total: int


class ToolRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tool: str
    status: str
    duration_ms: int
    findings_total: int
    findings_stored: int
    error: str | None


InDiffFilter = Literal["true", "false", "all"]
SourceFilter = Literal["tool_confirmed", "ai_suspected"]
SeverityFilter = Literal[SEVERITIES]  # type: ignore[valid-type]
ToolFilter = Literal[tuple(BUILTIN_ADAPTERS)]  # type: ignore[valid-type]
_SEVERITY_RANK = case(
    {s: i for i, s in enumerate(SEVERITIES)}, value=Finding.severity, else_=len(SEVERITIES)
)


def _org_revision(session: Session, revision_id: uuid.UUID) -> PullRequestRevision:
    org = get_or_create_default_org(session)
    rev = session.scalars(
        select(PullRequestRevision).where(
            PullRequestRevision.id == revision_id, PullRequestRevision.organization_id == org.id
        )
    ).first()
    if rev is None:
        raise HTTPException(status_code=404, detail="revision not found")
    return rev


def _github_project(session: Session, project_id: uuid.UUID) -> Project:
    project = _get_project(session, project_id)
    if project.source_type != "github" or not project.github_repo:
        raise HTTPException(status_code=409, detail="Project source_type is not github")
    return project


def _pull_out(pr: PullRequest, status: str | None) -> dict:
    data = PullOut.model_validate({**{k: getattr(pr, k) for k in PullOut.model_fields
                                      if k != "latest_revision_status"},
                                   "latest_revision_status": status})
    return data.model_dump()


@router.patch("/projects/{project_id}", response_model=ProjectOut)
def set_review_enabled(
    project_id: uuid.UUID, body: ReviewToggle, session: Session = Depends(get_session)
) -> Project:
    project = _github_project(session, project_id)
    try:
        project.review_enabled = body.review_enabled
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return project


@router.post("/projects/{project_id}/poll", status_code=202, response_model=PollOut)
def poll_project(
    project_id: uuid.UUID,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> PollOut:
    """202 {"queued": bool}. 409 if the project is not a GitHub project or review is disabled."""
    project = _github_project(session, project_id)
    if not project.review_enabled:
        raise HTTPException(status_code=409, detail="Review is not enabled for this project")
    if not settings.github_token:
        raise HTTPException(status_code=503, detail="GitHub is not configured")
    try:
        job = enqueue(
            session, "poll_project", str(project.id), {"project_id": str(project.id)}
        )
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return PollOut(queued=job is not None)


@router.get("/projects/{project_id}/pulls", response_model=list[PullOut])
def list_pulls(project_id: uuid.UUID, session: Session = Depends(get_session)) -> list[dict]:
    """Newest first: ordered by PR number descending (GitHub numbers are creation-ordered)."""
    project = _get_project(session, project_id)
    rows = session.execute(
        select(PullRequest, PullRequestRevision.status)
        .outerjoin(
            PullRequestRevision,
            (PullRequestRevision.pull_request_id == PullRequest.id)
            & (PullRequestRevision.head_sha == PullRequest.latest_head_sha),
        )
        .where(
            PullRequest.project_id == project.id,
            PullRequest.organization_id == project.organization_id,
        )
        .order_by(PullRequest.number.desc())
    ).all()
    return [_pull_out(pr, status) for pr, status in rows]


@router.get("/pulls/{pull_id}", response_model=PullDetailOut)
def get_pull(pull_id: uuid.UUID, session: Session = Depends(get_session)) -> dict:
    org = get_or_create_default_org(session)
    pr = session.scalars(
        select(PullRequest).where(PullRequest.id == pull_id, PullRequest.organization_id == org.id)
    ).first()
    if pr is None:
        raise HTTPException(status_code=404, detail="Pull request not found")
    revisions = list(
        session.scalars(
            select(PullRequestRevision)
            .where(
                PullRequestRevision.pull_request_id == pr.id,
                PullRequestRevision.organization_id == org.id,
            )
            .order_by(PullRequestRevision.created_at.desc(), PullRequestRevision.id)
        )
    )
    status = next((r.status for r in revisions if r.head_sha == pr.latest_head_sha), None)
    return {**_pull_out(pr, status), "revisions": revisions}


@router.get(
    "/revisions/{revision_id}/files",
    response_model=list[FileWithPatchOut] | list[FileOut],
)
def list_revision_files(
    revision_id: uuid.UUID,
    include_patch: bool = False,
    session: Session = Depends(get_session),
) -> list[FileOut] | list[FileWithPatchOut]:
    """Files ordered by path. Patch text is omitted (key absent) unless include_patch=true."""
    org = get_or_create_default_org(session)
    rev = session.scalars(
        select(PullRequestRevision).where(
            PullRequestRevision.id == revision_id, PullRequestRevision.organization_id == org.id
        )
    ).first()
    if rev is None:
        raise HTTPException(status_code=404, detail="Revision not found")
    files = session.scalars(
        select(PullRequestFile)
        .where(
            PullRequestFile.revision_id == rev.id, PullRequestFile.organization_id == org.id
        )
        .order_by(PullRequestFile.path)
    )
    model = FileWithPatchOut if include_patch else FileOut
    return [model.model_validate(f) for f in files]


@router.get("/revisions/{revision_id}/analysis", response_model=AnalysisOut)
def get_revision_analysis(
    revision_id: uuid.UUID, session: Session = Depends(get_session)
) -> RevisionAnalysis:
    """Stored regression-risk analysis. 404 "revision not found" / "no analysis yet"."""
    org = get_or_create_default_org(session)
    rev = session.scalars(
        select(PullRequestRevision).where(
            PullRequestRevision.id == revision_id, PullRequestRevision.organization_id == org.id
        )
    ).first()
    if rev is None:
        raise HTTPException(status_code=404, detail="revision not found")
    analysis = session.scalars(
        select(RevisionAnalysis).where(
            RevisionAnalysis.revision_id == rev.id, RevisionAnalysis.organization_id == org.id
        )
    ).first()
    if analysis is None:
        raise HTTPException(status_code=404, detail="no analysis yet")
    return analysis


@router.get("/revisions/{revision_id}/findings", response_model=FindingsPage)
def list_revision_findings(
    revision_id: uuid.UUID,
    in_diff: InDiffFilter = "true",
    severity: SeverityFilter | None = None,
    tool: ToolFilter | None = None,
    source: SourceFilter | None = None,
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0, le=2**31 - 1),
    session: Session = Depends(get_session),
) -> FindingsPage:
    """Findings (tool-confirmed and AI-suspected unless ``source`` narrows them), in-diff
    first, then severity (critical first), path, line and id.

    ``total`` counts every row matching the filters. A revision without findings (not
    scanned yet, or clean) gives an empty page; 404 "revision not found".
    """
    rev = _org_revision(session, revision_id)
    conditions = [Finding.revision_id == rev.id, Finding.organization_id == rev.organization_id]
    if in_diff != "all":
        conditions.append(Finding.in_diff.is_(in_diff == "true"))
    if severity is not None:
        conditions.append(Finding.severity == severity)
    if tool is not None:
        conditions.append(Finding.tool == tool)
    if source is not None:
        conditions.append(Finding.source == source)
    total = session.scalar(select(func.count()).select_from(Finding).where(*conditions))
    rows = session.scalars(
        select(Finding)
        .where(*conditions)
        .order_by(
            Finding.in_diff.desc(), _SEVERITY_RANK, Finding.path, Finding.start_line, Finding.id
        )
        .limit(limit)
        .offset(offset)
    )
    return FindingsPage(items=[FindingOut.model_validate(f) for f in rows], total=total or 0)


@router.get("/revisions/{revision_id}/review", response_model=ReviewOut)
def get_revision_review(
    revision_id: uuid.UUID, session: Session = Depends(get_session)
) -> ReviewOut:
    """The stored review with finding counts by severity: ``tool_in_diff`` (tool-confirmed
    findings on changed lines) and ``ai_suspected``. 404 "revision not found" /
    "no review yet"."""
    rev = _org_revision(session, revision_id)
    review = session.scalars(
        select(Review).where(
            Review.revision_id == rev.id, Review.organization_id == rev.organization_id
        )
    ).first()
    if review is None:
        raise HTTPException(status_code=404, detail="no review yet")
    counts: dict[str, dict[str, int]] = {
        "tool_in_diff": dict.fromkeys(SEVERITIES, 0),
        "ai_suspected": dict.fromkeys(SEVERITIES, 0),
    }
    for source, in_diff, severity, n in session.execute(
        select(Finding.source, Finding.in_diff, Finding.severity, func.count())
        .where(Finding.revision_id == rev.id, Finding.organization_id == rev.organization_id)
        .group_by(Finding.source, Finding.in_diff, Finding.severity)
    ):
        if source == "ai_suspected":
            name = "ai_suspected"
        elif source == "tool_confirmed" and in_diff:
            name = "tool_in_diff"
        else:
            continue
        if severity in counts[name]:
            counts[name][severity] += n
    data = {k: getattr(review, k) for k in ReviewOut.model_fields if k != "counts"}
    return ReviewOut(**data, counts=counts)


@router.get("/revisions/{revision_id}/tool-runs", response_model=list[ToolRunOut])
def list_revision_tool_runs(
    revision_id: uuid.UUID, session: Session = Depends(get_session)
) -> list[ToolRunOut]:
    """One row per tool run on the revision, by tool name; empty until the tools job ran."""
    rev = _org_revision(session, revision_id)
    rows = session.scalars(
        select(ToolRun)
        .where(ToolRun.revision_id == rev.id, ToolRun.organization_id == rev.organization_id)
        .order_by(ToolRun.tool)
    )
    return [ToolRunOut.model_validate(r) for r in rows]


DRAFT_MAX_CHARS = 20000
MAX_INLINE_IDS = 100


class DraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str

    @field_validator("body")
    @classmethod
    def _check(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("body must not be empty")
        if len(v) > DRAFT_MAX_CHARS:
            raise ValueError(f"body must be at most {DRAFT_MAX_CHARS} characters")
        if "\x00" in v:
            raise ValueError("body must not contain NUL characters")
        return v


class DraftOut(BaseModel):
    body: str
    is_default: bool
    updated_at: datetime | None


class InlineOut(BaseModel):
    finding_id: uuid.UUID
    path: str
    line: int
    severity: str
    title: str
    body: str
    eligible: bool
    selected: bool
    reason: str | None


class PreviewOut(BaseModel):
    summary_body: str
    inline: list[InlineOut]
    preview_hash: str
    write_enabled: bool
    head_sha: str
    warnings: list[str]


def _review_for(session: Session, rev: PullRequestRevision) -> Review:
    review = session.scalars(
        select(Review).where(
            Review.revision_id == rev.id, Review.organization_id == rev.organization_id
        )
    ).first()
    if review is None:
        raise HTTPException(status_code=404, detail="no review yet")
    return review


def _draft_for(session: Session, rev: PullRequestRevision) -> ReviewDraft | None:
    return session.scalars(
        select(ReviewDraft).where(
            ReviewDraft.revision_id == rev.id,
            ReviewDraft.organization_id == rev.organization_id,
        )
    ).first()


def _default_text(session: Session, rev: PullRequestRevision, review: Review) -> str:
    findings = list(session.scalars(
        select(Finding).where(
            Finding.revision_id == rev.id,
            Finding.organization_id == rev.organization_id,
            Finding.in_diff.is_(True),
        )
    ))
    return default_draft_text(review, findings)


@router.get("/revisions/{revision_id}/review/draft", response_model=DraftOut)
def get_review_draft(
    revision_id: uuid.UUID, session: Session = Depends(get_session)
) -> DraftOut:
    """The saved draft, else the default text (shown raw: it is what the owner edits).
    404 "revision not found" / "no review yet"."""
    rev = _org_revision(session, revision_id)
    review = _review_for(session, rev)
    draft = _draft_for(session, rev)
    if draft is not None:
        return DraftOut(body=draft.body, is_default=False, updated_at=draft.updated_at)
    return DraftOut(body=_default_text(session, rev, review), is_default=True, updated_at=None)


@router.put("/revisions/{revision_id}/review/draft", response_model=DraftOut)
def put_review_draft(
    revision_id: uuid.UUID, body: DraftIn, session: Session = Depends(get_session)
) -> DraftOut:
    """Save the owner's edited draft (stripped). The first save records the hash of the
    default text it started from; later saves keep it."""
    rev = _org_revision(session, revision_id)
    review = _review_for(session, rev)
    try:
        now = datetime.now(timezone.utc)
        draft = _draft_for(session, rev)
        if draft is None:
            seeded = hashlib.sha256(
                _default_text(session, rev, review).encode("utf-8", "surrogatepass")
            ).hexdigest()
            try:
                with session.begin_nested():
                    draft = ReviewDraft(
                        organization_id=rev.organization_id, revision_id=rev.id,
                        body=body.body, updated_at=now, seeded_hash=seeded,
                    )
                    session.add(draft)
            except IntegrityError:
                # A concurrent first save won the race: replace its body instead.
                draft = _draft_for(session, rev)
                if draft is None:
                    raise
                draft.body = body.body
                draft.updated_at = now
        else:
            draft.body = body.body
            draft.updated_at = now
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return DraftOut(body=draft.body, is_default=False, updated_at=draft.updated_at)


@router.get("/revisions/{revision_id}/review/preview", response_model=PreviewOut)
def get_review_preview(
    revision_id: uuid.UUID,
    inline: list[uuid.UUID] = Query(default=[], max_length=MAX_INLINE_IDS),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> PreviewOut:
    """What would be posted, rendered from stored rows. Pure read: no writes, no GitHub.
    404 "revision not found" / "no review yet"."""
    rev = _org_revision(session, revision_id)
    _review_for(session, rev)
    preview = build_preview(session, rev, settings, inline_ids=set(inline))
    return PreviewOut(
        summary_body=preview.summary_body,
        inline=[InlineOut(
            finding_id=c.finding_id, path=c.path, line=c.line, severity=c.severity,
            title=c.title, body=c.body, eligible=c.eligible, selected=c.selected,
            reason=c.reason,
        ) for c in preview.inline],
        preview_hash=preview.hash,
        write_enabled=settings.github_write_enabled,
        head_sha=rev.head_sha,
        warnings=preview.warnings,
    )


class ApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_hash: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    inline_finding_ids: list[uuid.UUID] = Field(default_factory=list, max_length=MAX_INLINE_IDS)


class ApproveOut(BaseModel):
    queued: bool
    job_id: uuid.UUID


class PostedSummaryOut(BaseModel):
    status: str
    github_comment_id: int | None
    posted_at: datetime | None
    error: str | None


class PostedInlineOut(BaseModel):
    finding_id: uuid.UUID | None
    path: str | None
    line: int | None
    status: str
    error: str | None


class PostJobOut(BaseModel):
    status: str
    last_error: str | None
    updated_at: datetime


class PostedOut(BaseModel):
    summary: PostedSummaryOut | None
    inline: list[PostedInlineOut]
    last_job: PostJobOut | None


def _post_dedupe_key(rev: PullRequestRevision) -> str:
    # One active post job per pull request: two posts to the same PR never run at once.
    return f"post:{rev.pull_request_id}"


@router.post("/revisions/{revision_id}/review/post", status_code=202,
             response_model=ApproveOut)
def approve_review_post(
    revision_id: uuid.UUID,
    body: ApproveIn,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> ApproveOut:
    """Approve the preview the owner saw and queue the post_review job. Never calls GitHub.

    The preview is rebuilt with the same inline ids and must hash to ``preview_hash``.
    404 "revision not found" / "no review yet"; 409, checked in this order: "write disabled"
    (GITHUB_WRITE_ENABLED off), "not a github project", "preview changed", then
    "post in progress" (a post job for this pull request is queued or running)."""
    rev = _org_revision(session, revision_id)
    _review_for(session, rev)
    if not settings.github_write_enabled:
        raise HTTPException(status_code=409, detail="write disabled")
    repo = session.scalar(
        select(Project.github_repo)
        .join(PullRequest, PullRequest.project_id == Project.id)
        .where(PullRequest.id == rev.pull_request_id,
               PullRequest.organization_id == rev.organization_id,
               Project.organization_id == rev.organization_id)
    )
    if not repo:
        raise HTTPException(status_code=409, detail="not a github project")
    ids = list(dict.fromkeys(body.inline_finding_ids))
    preview = build_preview(session, rev, settings, inline_ids=set(ids))
    if not hmac.compare_digest(preview.hash.encode("ascii"),
                               body.preview_hash.encode("ascii")):
        raise HTTPException(status_code=409, detail="preview changed")
    try:
        job = enqueue(session, "post_review", _post_dedupe_key(rev), {
            "revision_id": str(rev.id),
            "preview_hash": body.preview_hash,
            "inline_ids": [str(i) for i in ids],
        })
        if job is None:
            raise HTTPException(status_code=409, detail="post in progress")
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return ApproveOut(queued=True, job_id=job.id)


@router.get("/revisions/{revision_id}/review/posted", response_model=PostedOut)
def get_review_posted(
    revision_id: uuid.UUID, session: Session = Depends(get_session)
) -> PostedOut:
    """What was posted to the revision's pull request (all its revisions) and the newest
    post job. Inline rows map back to this revision's finding ids (else null).
    ``last_job.updated_at`` is the job's ``run_after``: when its latest attempt was (or is)
    due. 404 "revision not found" / "no review yet"."""
    rev = _org_revision(session, revision_id)
    _review_for(session, rev)
    org = rev.organization_id
    rows = list(session.scalars(
        select(PostedComment)
        .where(PostedComment.pull_request_id == rev.pull_request_id,
               PostedComment.organization_id == org)
        .order_by(PostedComment.path, PostedComment.line, PostedComment.created_at,
                  PostedComment.id)
    ))
    by_key = {
        dedupe_key(fp): fid for fid, fp in session.execute(
            select(Finding.id, Finding.fingerprint)
            .where(Finding.revision_id == rev.id, Finding.organization_id == org)
        )
    }
    summary = next((r for r in rows if r.kind == "summary"), None)
    job = session.scalars(
        select(Job)
        .where(Job.kind == "post_review", Job.dedupe_key == _post_dedupe_key(rev),
               Job.organization_id == org)
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
    ).first()
    return PostedOut(
        summary=None if summary is None else PostedSummaryOut(
            status=summary.status, github_comment_id=summary.github_comment_id,
            posted_at=summary.posted_at, error=summary.error,
        ),
        inline=[PostedInlineOut(
            finding_id=by_key.get(r.dedupe_key), path=r.path, line=r.line,
            status=r.status, error=r.error,
        ) for r in rows if r.kind == "inline"],
        last_job=None if job is None else PostJobOut(
            status=job.status, last_error=job.last_error, updated_at=job.run_after,
        ),
    )
