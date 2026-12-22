import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import case, exists, select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.db import get_session
from app.models import (
    PostedComment,
    Project,
    PullRequest,
    PullRequestRevision,
    Review,
    ReviewDraft,
)
from app.org import get_or_create_default_org

router = APIRouter(tags=["inbox"], dependencies=[Depends(require_user)])

INBOX_LIMIT = 200
_RECOMMENDATION_RANK = case(
    {"request_changes": 0, "review_carefully": 1, "no_blocking_issues_found": 2},
    value=Review.recommendation,
    else_=3,
)


class InboxItemOut(BaseModel):
    pull_id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    number: int
    title: str
    author: str
    draft: bool
    html_url: str
    latest_head_sha: str
    revision_id: uuid.UUID | None
    revision_status: str | None
    recommendation: str | None
    risk_level: str | None
    ai_status: str | None
    has_draft: bool
    posted: bool


@router.get("/inbox", response_model=list[InboxItemOut])
def inbox(session: Session = Depends(get_session)) -> list[InboxItemOut]:
    """Open pull requests of review-enabled projects, most severe recommendation first,
    then newest first by created_at (PullRequest has no updated_at; at most 200).

    One joined query. ``posted`` means a summary comment was posted for the pull
    request's current head revision.
    """
    org = get_or_create_default_org(session)
    has_draft = exists().where(
        ReviewDraft.revision_id == PullRequestRevision.id,
        ReviewDraft.organization_id == org.id,
    )
    posted = exists().where(
        PostedComment.pull_request_id == PullRequest.id,
        PostedComment.revision_id == PullRequestRevision.id,
        PostedComment.organization_id == org.id,
        PostedComment.kind == "summary",
        PostedComment.status == "posted",
    )
    rows = session.execute(
        select(
            PullRequest, Project.name, PullRequestRevision.id, PullRequestRevision.status,
            Review.recommendation, Review.risk_level, Review.ai_status,
            has_draft.label("has_draft"), posted.label("posted"),
        )
        .join(Project, Project.id == PullRequest.project_id)
        .outerjoin(
            PullRequestRevision,
            (PullRequestRevision.pull_request_id == PullRequest.id)
            & (PullRequestRevision.head_sha == PullRequest.latest_head_sha)
            & (PullRequestRevision.organization_id == org.id),
        )
        .outerjoin(
            Review,
            (Review.revision_id == PullRequestRevision.id) & (Review.organization_id == org.id),
        )
        .where(
            PullRequest.organization_id == org.id,
            Project.organization_id == org.id,
            PullRequest.state == "open",
            Project.review_enabled.is_(True),
        )
        .order_by(_RECOMMENDATION_RANK, PullRequest.created_at.desc(), PullRequest.id)
        .limit(INBOX_LIMIT)
    ).all()
    return [
        InboxItemOut(
            pull_id=pr.id, project_id=pr.project_id, project_name=name, number=pr.number,
            title=pr.title, author=pr.author, draft=pr.draft, html_url=pr.html_url,
            latest_head_sha=pr.latest_head_sha, revision_id=rev_id, revision_status=rev_status,
            recommendation=rec, risk_level=risk, ai_status=ai, has_draft=hd, posted=ps,
        )
        for pr, name, rev_id, rev_status, rec, risk, ai, hd, ps in rows
    ]
