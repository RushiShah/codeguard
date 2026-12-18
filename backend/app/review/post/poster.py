"""Post an approved review to the pull request on GitHub, idempotently.

This is the only code that writes to a developer's pull request, under the owner's GitHub
identity. Every GitHub call goes through the injected ``api`` object; nothing here creates
a client or writes anything at import time. ``post_review`` flushes but never commits (the
caller owns the transaction).

Order (no GitHub write happens before step 4):

1. Refuse ``write_disabled`` unless ``settings.github_write_enabled``; ``not_github`` when
   the project has no ``github_repo``; ``no_review`` without a ``Review`` row.
2. Rebuild the preview for the approved inline ids and refuse ``preview_changed`` unless
   its hash equals the approved hash (constant-time comparison): the owner approved exactly
   this text, so an edited draft or a changed selection needs a new approval.
3. Read the pull request's head from GitHub and refuse ``superseded`` when it moved past
   the revision. GitHub errors here propagate.
4. Summary: one comment per pull request, found through the stored ``PostedComment`` row
   (``kind="summary"``, ``dedupe_key="summary"``) or, when there is no stored id or GitHub
   says it is gone, through the hidden marker ``<!-- codeguard:summary pr={number} -->`` in
   a comment written by the authenticated user (a marker planted by anyone else is
   ignored). The write is skipped (``unchanged``) when the stored row already holds the
   same body hash and a comment id. GitHub errors here propagate unchanged, with no row
   written for the failed write (the job layer classifies and retries).
5. Inline: the selected, eligible candidates in preview order, deduplicated per pull
   request by the finding's full fingerprint: a fingerprint already ``posted`` (for any
   revision) is skipped. The rest are posted as ``COMMENT`` reviews of at most
   ``INLINE_CHUNK`` comments; a review GitHub rejects (422) falls back to one comment at a
   time. Inline errors never abort the job and never roll back the summary: a rejected
   comment is recorded ``failed``; a rate limit, outage, missing permission or missing pull
   request marks every candidate not yet posted ``failed`` and stops. So does running out
   of time: once more than ``INLINE_DEADLINE_S`` of wall time has passed since the inline
   step began, no further write starts and the rest are ``failed`` ("github: unavailable"),
   which keeps the job inside its lease. Failed rows are retried by the next approval of
   the same preview; a ``posted`` row is never downgraded.

Rows are written only after the GitHub write they record succeeded, so a failure never
leaves a phantom ``posted`` row. Stored errors are fixed strings, never exception text.

Known risk: the caller commits once at the end. A crash after a successful GitHub write but
before that commit leaves GitHub ahead of our rows. The summary heals itself on the next
run (the marker search finds and updates the comment); inline comments posted in that
window may be posted a second time on the next run. That is rare and accepted.
"""

import hashlib
import hmac
import logging
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import (
    Finding,
    PostedComment,
    Project,
    PullRequest,
    PullRequestRevision,
    Review,
)
from app.review.github_api import (
    GitHubApi,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubRejected,
    GitHubUnavailable,
    InlineComment,
)
from app.review.post.render import InlineCandidate, build_preview

log = logging.getLogger(__name__)

REFUSAL_MESSAGES = {
    "write_disabled": "write disabled",
    "preview_changed": "preview changed",
    "superseded": "superseded: head moved",
    "no_review": "no review",
    "not_github": "not a github project",
}

SUMMARY_KEY = "summary"
INLINE_CHUNK = 30
# Wall time the inline step may spend before it stops starting writes (job lease 900 s).
INLINE_DEADLINE_S = 600
DEDUPE_KEY_MAX = 128

ERR_REJECTED = "github: rejected"
ERR_RATE_LIMITED = "github: rate limited"
ERR_UNAVAILABLE = "github: unavailable"
ERR_PERMISSION = "github: write permission missing"
ERR_NOT_FOUND = "github: not found"


class PostRefused(Exception):
    """A refusal before any GitHub write. ``category`` is one of ``REFUSAL_MESSAGES``;
    the message is the matching fixed string, never free text."""

    def __init__(self, category: str) -> None:
        if category not in REFUSAL_MESSAGES:
            raise ValueError("unknown refusal category")
        self.category = category
        super().__init__(REFUSAL_MESSAGES[category])


@dataclass(frozen=True)
class PostResult:
    summary: str  # created | updated | unchanged
    inline_posted: int
    inline_skipped: int
    inline_failed: int


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def dedupe_key(fingerprint: str) -> str:
    """The finding's full fingerprint, or its sha256 when longer than the column allows."""
    return fingerprint if len(fingerprint) <= DEDUPE_KEY_MAX else _sha256(fingerprint)


def _stop_error(exc: Exception) -> str:
    """The fixed error for an inline failure that stops posting (callers pass only rate
    limit, outage, auth/permission and not-found errors; anything else reads as an
    outage)."""
    if isinstance(exc, GitHubRateLimited):
        return ERR_RATE_LIMITED
    if isinstance(exc, GitHubUnavailable):
        return ERR_UNAVAILABLE
    if isinstance(exc, GitHubAuthError):  # includes GitHubPermissionDenied
        return ERR_PERMISSION
    if isinstance(exc, GitHubNotFound):
        return ERR_NOT_FOUND
    return ERR_UNAVAILABLE


def _same_hash(actual: str, approved: object) -> bool:
    if not isinstance(approved, str):
        return False
    return hmac.compare_digest(actual.encode("utf-8"),
                               approved.encode("utf-8", "surrogatepass"))


# --- summary ----------------------------------------------------------------------------


def _find_marker_comment(api: GitHubApi, repo: str, number: int) -> int | None:
    marker = f"<!-- codeguard:summary pr={int(number)} -->"
    me = api.get_authenticated_login().casefold()
    for c in api.list_issue_comments(repo, number):
        if marker in c.body and c.user_login.casefold() == me:
            return c.id
    return None


def _post_summary(
    session: Session,
    api: GitHubApi,
    revision: PullRequestRevision,
    pr: PullRequest,
    repo: str,
    body: str,
) -> str:
    body_hash = _sha256(body)
    row = session.scalars(select(PostedComment).where(
        PostedComment.pull_request_id == pr.id,
        PostedComment.kind == "summary",
        PostedComment.dedupe_key == SUMMARY_KEY,
    )).first()

    if (row is not None and row.status == "posted" and row.github_comment_id is not None
            and row.body_hash == body_hash):
        return "unchanged"

    comment_id: int | None = None
    outcome = "updated"
    if row is not None and row.github_comment_id is not None:
        try:
            api.update_issue_comment(repo, row.github_comment_id, body)
            comment_id = row.github_comment_id
        except GitHubNotFound:
            comment_id = None
    if comment_id is None:
        found = _find_marker_comment(api, repo, pr.number)
        if found is not None:
            api.update_issue_comment(repo, found, body)
            comment_id = found
        else:
            comment_id = api.create_issue_comment(repo, pr.number, body)
            outcome = "created"

    if row is None:
        row = PostedComment(
            organization_id=revision.organization_id, pull_request_id=pr.id,
            kind="summary", dedupe_key=SUMMARY_KEY,
        )
        session.add(row)
    row.revision_id = revision.id
    row.github_comment_id = comment_id
    row.body_hash = body_hash
    row.status = "posted"
    row.error = None
    row.posted_at = _now()
    session.flush()
    return outcome


# --- inline -----------------------------------------------------------------------------


@dataclass
class _Pending:
    key: str
    candidate: InlineCandidate

    @property
    def comment(self) -> InlineComment:
        c = self.candidate
        return InlineComment(c.path, c.line, c.body)


class _InlineRows:
    """Upserts of inline rows; a ``posted`` row is never changed."""

    def __init__(self, session: Session, revision: PullRequestRevision, pr: PullRequest,
                 existing: dict[str, PostedComment]) -> None:
        self.session = session
        self.revision = revision
        self.pr = pr
        self.existing = existing
        self.posted = 0
        self.failed = 0

    def _row(self, p: _Pending) -> PostedComment | None:
        row = self.existing.get(p.key)
        if row is not None and row.status == "posted":
            return None
        if row is None:
            row = PostedComment(
                organization_id=self.revision.organization_id, pull_request_id=self.pr.id,
                kind="inline", dedupe_key=p.key,
            )
            self.session.add(row)
            self.existing[p.key] = row
        row.revision_id = self.revision.id
        row.path = p.candidate.path
        row.line = p.candidate.line
        row.body_hash = _sha256(p.candidate.body)
        return row

    def posted_ok(self, p: _Pending, comment_id: int | None) -> None:
        row = self._row(p)
        if row is not None:
            row.github_comment_id = comment_id
            row.status = "posted"
            row.error = None
            row.posted_at = _now()
        self.posted += 1

    def failed_with(self, p: _Pending, error: str) -> None:
        row = self._row(p)
        if row is not None:
            row.github_comment_id = None
            row.status = "failed"
            row.error = error
            row.posted_at = None
        self.failed += 1


def _post_one_by_one(api: GitHubApi, repo: str, number: int, head_sha: str,
                     chunk: Sequence[_Pending], rows: _InlineRows,
                     expired: Callable[[], bool]) -> str | None:
    """Per-comment fallback. Returns the stop error when posting must stop."""
    for i, p in enumerate(chunk):
        if expired():
            for q in chunk[i:]:
                rows.failed_with(q, ERR_UNAVAILABLE)
            return ERR_UNAVAILABLE
        try:
            cid = api.create_pull_comment(repo, number, head_sha, p.comment)
        except (GitHubRejected, ValueError):
            rows.failed_with(p, ERR_REJECTED)
            continue
        except (GitHubRateLimited, GitHubUnavailable, GitHubAuthError, GitHubNotFound) as exc:
            error = _stop_error(exc)
            for q in chunk[i:]:
                rows.failed_with(q, error)
            return error
        rows.posted_ok(p, cid)
    return None


def _post_inline(
    session: Session,
    api: GitHubApi,
    revision: PullRequestRevision,
    pr: PullRequest,
    repo: str,
    candidates: Sequence[InlineCandidate],
    clock: Callable[[], float] = time.monotonic,
) -> tuple[int, int, int]:
    if not candidates:
        return 0, 0, 0
    started = clock()

    def expired() -> bool:
        return clock() - started > INLINE_DEADLINE_S

    ids = [c.finding_id for c in candidates]
    fingerprints = dict(session.execute(
        select(Finding.id, Finding.fingerprint).where(
            Finding.id.in_(ids),
            Finding.organization_id == revision.organization_id,
            Finding.revision_id == revision.id,
        )
    ).all())
    pending = [_Pending(dedupe_key(fingerprints[c.finding_id]), c)
               for c in candidates if c.finding_id in fingerprints]

    existing = {r.dedupe_key: r for r in session.scalars(select(PostedComment).where(
        PostedComment.pull_request_id == pr.id,
        PostedComment.kind == "inline",
        PostedComment.dedupe_key.in_([p.key for p in pending]),
    ))} if pending else {}

    skipped = 0
    todo: list[_Pending] = []
    for p in pending:
        row = existing.get(p.key)
        if row is not None and row.status == "posted":
            skipped += 1
        else:
            todo.append(p)

    rows = _InlineRows(session, revision, pr, existing)
    chunks = [todo[i:i + INLINE_CHUNK] for i in range(0, len(todo), INLINE_CHUNK)]
    for n, chunk in enumerate(chunks):
        if expired():
            stop = ERR_UNAVAILABLE
            for p in chunk:
                rows.failed_with(p, stop)
            for later in chunks[n + 1:]:
                for p in later:
                    rows.failed_with(p, stop)
            session.flush()
            break
        try:
            # GitHub returns ids in its own order: they are never matched by index.
            api.create_pull_review(repo, pr.number, revision.head_sha,
                                   [p.comment for p in chunk])
        except (GitHubRejected, ValueError):
            stop = _post_one_by_one(api, repo, pr.number, revision.head_sha, chunk, rows,
                                    expired)
        except (GitHubRateLimited, GitHubUnavailable, GitHubAuthError, GitHubNotFound) as exc:
            stop = _stop_error(exc)
            for p in chunk:
                rows.failed_with(p, stop)
        else:
            stop = None
            for p in chunk:
                rows.posted_ok(p, None)
        session.flush()
        if stop is not None:
            for later in chunks[n + 1:]:
                for p in later:
                    rows.failed_with(p, stop)
            session.flush()
            break
    return rows.posted, skipped, rows.failed


# --- entry point ------------------------------------------------------------------------


def post_review(
    session: Session,
    revision: PullRequestRevision,
    api: GitHubApi,
    settings: Settings,
    *,
    approved_hash: str,
    inline_ids: Collection[uuid.UUID],
    clock: Callable[[], float] | None = None,
) -> PostResult:
    """Post the approved preview of ``revision``. See the module docstring for the order."""
    if not settings.github_write_enabled:
        raise PostRefused("write_disabled")
    org = revision.organization_id
    pr, repo = session.execute(
        select(PullRequest, Project.github_repo)
        .join(Project, Project.id == PullRequest.project_id)
        .where(PullRequest.id == revision.pull_request_id,
               PullRequest.organization_id == org, Project.organization_id == org)
    ).one()
    if not repo:
        raise PostRefused("not_github")
    has_review = session.scalar(select(Review.id).where(
        Review.revision_id == revision.id, Review.organization_id == org))
    if has_review is None:
        raise PostRefused("no_review")

    try:
        preview = build_preview(session, revision, settings, inline_ids=inline_ids)
    except LookupError:
        raise PostRefused("no_review") from None
    if not _same_hash(preview.hash, approved_hash):
        raise PostRefused("preview_changed")

    if api.get_pull(repo, pr.number).head_sha != revision.head_sha:
        raise PostRefused("superseded")

    summary = _post_summary(session, api, revision, pr, repo, preview.summary_body)
    chosen = [c for c in preview.inline if c.selected and c.eligible]
    posted, skipped, failed = _post_inline(session, api, revision, pr, repo, chosen,
                                           clock or time.monotonic)

    log.info("post_review pr=%d summary=%s inline_posted=%d skipped=%d failed=%d",
             pr.number, summary, posted, skipped, failed)
    return PostResult(summary, posted, skipped, failed)
