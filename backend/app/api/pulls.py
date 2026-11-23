import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.projects import ProjectOut, _get_project
from app.auth import require_user
from app.config import Settings, get_settings
from app.db import get_session
from app.models import (
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    RevisionAnalysis,
)
from app.org import get_or_create_default_org
from app.review.jobs import enqueue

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
