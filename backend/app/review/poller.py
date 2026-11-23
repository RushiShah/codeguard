"""Poll a project's open pull requests and queue new revisions for ingestion.

``poll_project`` flushes but never commits (the caller owns the transaction). All GitHub
reads happen before any row is touched, so an exception (e.g. GitHubRateLimited) leaves
the session and the project's etag / last_polled_at exactly as they were.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Project, PullRequest, PullRequestRevision
from app.review.github_api import GitHubApi, PullSummary
from app.review.jobs import enqueue

_FIELDS = (
    ("title", 512), ("author", 255), ("base_ref", 255), ("head_ref", 255),
    ("head_repo", 255), ("html_url", 512),
)


@dataclass
class PollResult:
    new_revisions: int
    updated_prs: int
    closed_prs: int
    not_modified: bool


_SURROGATES = re.compile("[" + chr(0xD800) + "-" + chr(0xDFFF) + "]")


def _clean(value: str) -> str:
    """Make untrusted text storable: drop NUL, replace lone surrogates (before truncation)."""
    return _SURROGATES.sub(chr(0xFFFD), value.replace(chr(0), ""))


def _values(s: PullSummary) -> dict:
    vals = {name: _clean(getattr(s, name))[:limit] for name, limit in _FIELDS}
    vals["draft"] = s.draft
    vals["latest_head_sha"] = s.head_sha[:40]
    return vals


def poll_project(
    session: Session, project: Project, api: GitHubApi, *, now: datetime | None = None
) -> PollResult:
    """Sync open PRs for ``project``.

    updated_prs: existing PR rows (still open on GitHub) where any stored field changed,
    including the head SHA or draft flag. Brand-new PR rows count toward neither
    updated_prs nor closed_prs. closed_prs: PRs moved from open to closed/merged.
    The etag is stored exactly as returned by a non-304 response (None clears it).
    """
    if not project.github_repo:
        raise ValueError("project has no github_repo")
    if not project.review_enabled:
        raise ValueError("review is not enabled for this project")
    now = now or datetime.now(timezone.utc)
    repo = project.github_repo

    # Phase 1: every GitHub read, before any mutation.
    page = api.list_open_pulls(repo, project.pulls_etag)
    if page.not_modified:
        project.last_polled_at = now
        session.flush()
        return PollResult(0, 0, 0, True)

    existing = {
        pr.number: pr
        for pr in session.scalars(select(PullRequest).where(PullRequest.project_id == project.id))
    }
    listed = {s.number for s in page.pulls}
    finals: dict[int, PullSummary] = {}
    for number, pr in existing.items():
        if pr.state == "open" and number not in listed:
            finals[number] = api.get_pull(repo, number)

    # Phase 2: mutate.
    new_revisions = updated = closed = 0
    for s in page.pulls:
        vals = _values(s)
        pr = existing.get(s.number)
        if pr is None:
            pr = PullRequest(
                organization_id=project.organization_id, project_id=project.id,
                number=s.number, state="open", **vals,
            )
            session.add(pr)
        else:
            changed = pr.state != "open" or any(getattr(pr, k) != v for k, v in vals.items())
            if changed:
                updated += 1
            pr.state = "open"
            for k, v in vals.items():
                setattr(pr, k, v)
        session.flush()
        if s.draft:
            continue
        sha = s.head_sha[:40]
        have = session.scalar(
            select(PullRequestRevision.id).where(
                PullRequestRevision.pull_request_id == pr.id,
                PullRequestRevision.head_sha == sha,
            )
        )
        if have is not None:
            continue
        rev = PullRequestRevision(
            organization_id=project.organization_id, pull_request_id=pr.id,
            head_sha=sha, base_sha=s.base_sha[:40], status="pending",
            files_total=0, patches_truncated=False,
        )
        session.add(rev)
        session.flush()
        enqueue(session, "ingest_revision", str(rev.id), {"revision_id": str(rev.id)})
        new_revisions += 1

    for number, final in finals.items():
        if final.state in ("closed", "merged"):
            existing[number].state = final.state
            closed += 1

    project.pulls_etag = page.etag
    project.last_polled_at = now
    session.flush()
    return PollResult(new_revisions, updated, closed, False)
