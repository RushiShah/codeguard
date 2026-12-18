"""Posting orchestration: gating, the idempotent summary, inline dedupe and failures."""

import hashlib
import inspect
import logging
import uuid

import pytest
from sqlalchemy import select

from app.config import Settings
from app.models import (
    Finding,
    Organization,
    PostedComment,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Review,
    ReviewDraft,
)
from app.review.github_api import (
    GitHubAuthError,
    GitHubNotFound,
    GitHubPermissionDenied,
    GitHubRateLimited,
    GitHubRejected,
    GitHubUnavailable,
    InlineComment,
)
from app.review.post import poster as poster_mod
from app.review.post.poster import (
    REFUSAL_MESSAGES,
    PostRefused,
    PostResult,
    dedupe_key,
    post_review,
)
from app.review.post.render import build_preview

from .conftest import BASE, BOT, HEAD, HEAD2, FakeApi

REPO = "o/r"
NUMBER = 7
MARKER = f"<!-- codeguard:summary pr={NUMBER} -->"
SECRET = "ghp_" + "S" * 36
FIXED_ERRORS = {
    "github: rejected", "github: rate limited", "github: unavailable",
    "github: write permission missing", "github: not found",
}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def settings(**kw) -> Settings:
    kw.setdefault("github_write_enabled", True)
    kw.setdefault("post_max_inline", 50)
    return Settings(**kw)


# --- database fixtures ------------------------------------------------------------------


@pytest.fixture
def pr(session):
    org = Organization(name="o")
    session.add(org)
    session.flush()
    proj = Project(organization_id=org.id, name="p", source_type="github", github_repo=REPO)
    session.add(proj)
    session.flush()
    p = PullRequest(
        organization_id=org.id, project_id=proj.id, number=NUMBER, title="Add login",
        author="alice", state="open", draft=False, base_ref="main", head_ref="f",
        head_repo=REPO, html_url="https://example.invalid/o/r/7", latest_head_sha=HEAD,
    )
    session.add(p)
    session.flush()
    return p


def make_rev(session, pr, head=HEAD, *, review=True, files=(("app/db.py", [[1, 100]]),)):
    r = PullRequestRevision(organization_id=pr.organization_id, pull_request_id=pr.id,
                            head_sha=head, base_sha=BASE, status="ready")
    session.add(r)
    session.flush()
    for path, ranges in files:
        session.add(PullRequestFile(
            organization_id=r.organization_id, revision_id=r.id, path=path,
            previous_path=None, status="modified", additions=1, deletions=0, patch="",
            patch_available=True, changed_ranges=ranges,
        ))
    if review:
        session.add(Review(organization_id=r.organization_id, revision_id=r.id,
                           recommendation="request_changes",
                           recommendation_reasons=["semgrep: 1 high in changed lines"],
                           risk_level="high", ai_status="done",
                           ai_change_request="Please fix the query."))
    session.flush()
    return r


@pytest.fixture
def rev(session, pr):
    return make_rev(session, pr)


def add_finding(session, rev, line=12, *, fp=None, path="app/db.py", title="SQL injection"):
    f = Finding(
        organization_id=rev.organization_id, revision_id=rev.id, tool="semgrep",
        rule_id="py.sqli", severity="high", confidence="high", source="tool_confirmed",
        title=title, description="desc", path=path, start_line=line, end_line=line,
        snippet="", why="why text", suggested_fix=None, in_diff=True,
        fingerprint=fp or uuid.uuid4().hex,
    )
    session.add(f)
    session.flush()
    return f


def approve(session, rev, ids, s=None):
    return build_preview(session, rev, s or settings(), inline_ids=ids)


def post(session, rev, api, ids, *, s=None, approved=None):
    s = s or settings()
    h = approved if approved is not None else approve(session, rev, ids, s).hash
    return post_review(session, rev, api, s, approved_hash=h, inline_ids=ids)


def rows(session, pr, kind=None):
    q = select(PostedComment).where(PostedComment.pull_request_id == pr.id)
    if kind:
        q = q.where(PostedComment.kind == kind)
    return list(session.scalars(q.order_by(PostedComment.created_at)))


def summary_row(session, pr):
    (row,) = rows(session, pr, "summary")
    return row


def inline_rows(session, pr):
    return {r.dedupe_key: r for r in rows(session, pr, "inline")}


# --- refusals ---------------------------------------------------------------------------


def test_refusal_messages_are_fixed_and_str_is_the_message():
    assert REFUSAL_MESSAGES == {
        "write_disabled": "write disabled",
        "preview_changed": "preview changed",
        "superseded": "superseded: head moved",
        "no_review": "no review",
        "not_github": "not a github project",
    }
    for slug, message in REFUSAL_MESSAGES.items():
        e = PostRefused(slug)
        assert e.category == slug
        assert str(e) == message
    with pytest.raises(ValueError):
        PostRefused("anything else " + SECRET)


def test_write_disabled_refuses_before_anything(session, rev):
    f = add_finding(session, rev)
    api = FakeApi(allow_writes=False)
    s = settings(github_write_enabled=False)
    h = approve(session, rev, [f.id], s).hash
    with pytest.raises(PostRefused) as ei:
        post_review(session, rev, api, s, approved_hash=h, inline_ids=[f.id])
    assert ei.value.category == "write_disabled"
    assert api.calls == []
    assert rows(session, rev_pr(session, rev)) == []


def rev_pr(session, rev):
    return session.get(PullRequest, rev.pull_request_id)


@pytest.mark.parametrize("repo", [None, ""])
def test_not_github_refuses(session, pr, rev, repo):
    proj = session.get(Project, pr.project_id)
    proj.github_repo = repo
    session.flush()
    api = FakeApi(allow_writes=False)
    with pytest.raises(PostRefused) as ei:
        post_review(session, rev, api, settings(), approved_hash="0" * 64, inline_ids=[])
    assert ei.value.category == "not_github"
    assert api.calls == []


def test_no_review_refuses(session, pr):
    r = make_rev(session, pr, review=False)
    api = FakeApi(allow_writes=False)
    with pytest.raises(PostRefused) as ei:
        post_review(session, r, api, settings(), approved_hash="0" * 64, inline_ids=[])
    assert ei.value.category == "no_review"
    assert api.calls == []


@pytest.mark.parametrize("bad", ["0" * 64, "", "é" * 64, None])
def test_wrong_hash_refuses(session, pr, rev, bad):
    f = add_finding(session, rev)
    api = FakeApi(allow_writes=False)
    with pytest.raises(PostRefused) as ei:
        post_review(session, rev, api, settings(), approved_hash=bad, inline_ids=[f.id])
    assert ei.value.category == "preview_changed"
    assert api.calls == []
    assert rows(session, pr) == []


def test_draft_edited_after_approval_refuses(session, pr, rev):
    f = add_finding(session, rev)
    h = approve(session, rev, [f.id]).hash
    session.add(ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id,
                            body="An edited request."))
    session.flush()
    api = FakeApi(allow_writes=False)
    with pytest.raises(PostRefused) as ei:
        post_review(session, rev, api, settings(), approved_hash=h, inline_ids=[f.id])
    assert ei.value.category == "preview_changed"
    assert api.calls == []


def test_changed_selection_refuses(session, pr, rev):
    a = add_finding(session, rev, 10)
    b = add_finding(session, rev, 11)
    h = approve(session, rev, [a.id]).hash
    api = FakeApi(allow_writes=False)
    for ids in ([a.id, b.id], [b.id], []):
        with pytest.raises(PostRefused) as ei:
            post_review(session, rev, api, settings(), approved_hash=h, inline_ids=ids)
        assert ei.value.category == "preview_changed"
    assert api.calls == []


def test_superseded_refuses_after_only_the_head_read(session, pr, rev):
    f = add_finding(session, rev)
    api = FakeApi(head_sha=HEAD2, allow_writes=False)
    with pytest.raises(PostRefused) as ei:
        post(session, rev, api, [f.id])
    assert ei.value.category == "superseded"
    assert api.calls == [("get_pull", REPO, NUMBER)]
    assert api.writes == []
    assert rows(session, pr) == []


@pytest.mark.parametrize("exc", [GitHubRateLimited("x"), GitHubUnavailable("x"),
                                 GitHubNotFound("x"), GitHubAuthError("x")])
def test_head_check_errors_propagate(session, pr, rev, exc):
    api = FakeApi(allow_writes=False)
    api.fail["get_pull"] = exc
    with pytest.raises(type(exc)):
        post(session, rev, api, [])
    assert api.writes == []
    assert rows(session, pr) == []


# --- first post -------------------------------------------------------------------------


def test_first_post_creates_summary_and_inline(session, pr, rev):
    a = add_finding(session, rev, 10)
    b = add_finding(session, rev, 20, title="Another")
    add_finding(session, rev, 30, title="not selected")
    api = FakeApi()
    preview = approve(session, rev, [a.id, b.id])
    result = post(session, rev, api, [a.id, b.id])
    assert result == PostResult(summary="created", inline_posted=2, inline_skipped=0,
                                inline_failed=0)

    assert api.names() == ["get_pull", "get_authenticated_login", "list_issue_comments",
                           "create_issue_comment", "create_pull_review"]
    assert api.writes[0] == ("create_issue_comment", REPO, NUMBER, preview.summary_body)
    chosen = [c for c in preview.inline if c.selected and c.eligible]
    assert api.writes[1] == ("create_pull_review", REPO, NUMBER, HEAD,
                             [InlineComment(c.path, c.line, c.body) for c in chosen])

    srow = summary_row(session, pr)
    assert (srow.kind, srow.dedupe_key, srow.status, srow.error) == (
        "summary", "summary", "posted", None)
    assert srow.github_comment_id == api.issue_comments[0].id
    assert srow.body_hash == sha(preview.summary_body)
    assert srow.revision_id == rev.id
    assert srow.posted_at is not None and srow.posted_at.utcoffset() is not None
    assert srow.organization_id == rev.organization_id

    irows = inline_rows(session, pr)
    assert set(irows) == {a.fingerprint, b.fingerprint}
    for f, c in zip((a, b), chosen):
        r = irows[f.fingerprint]
        assert (r.kind, r.path, r.line, r.status, r.error) == (
            "inline", f.path, f.start_line, "posted", None)
        assert r.body_hash == sha(c.body)
        # Batch ids come in GitHub's order: never matched by index.
        assert r.github_comment_id is None
        assert r.revision_id == rev.id and r.posted_at is not None


def test_no_inline_selected_makes_no_review_call(session, pr, rev):
    add_finding(session, rev)
    api = FakeApi()
    result = post(session, rev, api, [])
    assert result == PostResult("created", 0, 0, 0)
    assert [w[0] for w in api.writes] == ["create_issue_comment"]
    assert inline_rows(session, pr) == {}


def test_ineligible_candidate_is_not_posted(session, pr, rev):
    inside = add_finding(session, rev, 10)
    outside = add_finding(session, rev, 500)
    api = FakeApi()
    result = post(session, rev, api, [inside.id, outside.id])
    assert result.inline_posted == 1
    (review_call,) = [w for w in api.writes if w[0] == "create_pull_review"]
    assert [c.line for c in review_call[4]] == [10]
    assert set(inline_rows(session, pr)) == {inside.fingerprint}


# --- idempotency ------------------------------------------------------------------------


def test_second_run_posts_nothing(session, pr, rev):
    a = add_finding(session, rev, 10)
    b = add_finding(session, rev, 20)
    api = FakeApi()
    post(session, rev, api, [a.id, b.id])
    before = {r.id: (r.status, r.github_comment_id, r.posted_at) for r in rows(session, pr)}
    api.calls.clear()
    api.allow_writes = False
    result = post(session, rev, api, [a.id, b.id])
    assert result == PostResult("unchanged", 0, 2, 0)
    assert api.calls == [("get_pull", REPO, NUMBER)]
    after = {r.id: (r.status, r.github_comment_id, r.posted_at) for r in rows(session, pr)}
    assert after == before


def test_changed_body_updates_the_same_comment(session, pr, rev):
    a = add_finding(session, rev, 10)
    api = FakeApi()
    post(session, rev, api, [a.id])
    cid = summary_row(session, pr).github_comment_id
    session.add(ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id,
                            body="Now a different request."))
    session.flush()
    api.calls.clear()
    preview = approve(session, rev, [a.id])
    result = post(session, rev, api, [a.id])
    assert result == PostResult("updated", 0, 1, 0)
    assert api.writes == [("update_issue_comment", REPO, cid, preview.summary_body)]
    assert "list_issue_comments" not in api.names()
    srow = summary_row(session, pr)
    assert srow.github_comment_id == cid
    assert srow.body_hash == sha(preview.summary_body)
    assert len(api.issue_comments) == 1
    assert api.comment_body(cid) == preview.summary_body


def test_new_revision_updates_summary_and_dedupes_inline(session, pr, rev):
    kept = add_finding(session, rev, 10, fp="fp-kept")
    add_finding(session, rev, 20, fp="fp-gone")
    api = FakeApi()
    post(session, rev, api, [f.id for f in session.scalars(
        select(Finding).where(Finding.revision_id == rev.id))])
    cid = summary_row(session, pr).github_comment_id

    rev2 = make_rev(session, pr, HEAD2)
    again = add_finding(session, rev2, 11, fp=kept.fingerprint)
    new = add_finding(session, rev2, 30, fp="fp-new")
    api.head_sha = HEAD2
    api.calls.clear()
    preview = approve(session, rev2, [again.id, new.id])
    result = post(session, rev2, api, [again.id, new.id])
    assert result == PostResult("updated", 1, 1, 0)
    assert [w[0] for w in api.writes] == ["update_issue_comment", "create_pull_review"]
    assert api.writes[0] == ("update_issue_comment", REPO, cid, preview.summary_body)
    review_call = api.writes[1]
    assert review_call[3] == HEAD2
    assert [c.line for c in review_call[4]] == [30]

    srow = summary_row(session, pr)
    assert (srow.github_comment_id, srow.revision_id) == (cid, rev2.id)
    irows = inline_rows(session, pr)
    assert irows["fp-kept"].revision_id == rev.id
    assert irows["fp-new"].revision_id == rev2.id and irows["fp-new"].status == "posted"


# --- summary target resolution ----------------------------------------------------------


def test_stale_stored_id_falls_back_to_marker_search(session, pr, rev):
    a = add_finding(session, rev)
    api = FakeApi()
    post(session, rev, api, [a.id])
    srow = summary_row(session, pr)
    real = srow.github_comment_id
    srow.github_comment_id = 999_999  # deleted on GitHub, or never ours
    srow.body_hash = "0" * 64
    session.flush()
    api.calls.clear()
    preview = approve(session, rev, [a.id])
    result = post(session, rev, api, [a.id])
    assert result.summary == "updated"
    assert api.names() == ["get_pull", "update_issue_comment", "get_authenticated_login",
                           "list_issue_comments", "update_issue_comment"]
    assert api.writes[0][2] == 999_999 and api.writes[1][2] == real
    assert summary_row(session, pr).github_comment_id == real
    assert len(api.issue_comments) == 1
    assert api.comment_body(real) == preview.summary_body


def test_stale_stored_id_without_marker_creates(session, pr, rev):
    session.add(PostedComment(
        organization_id=rev.organization_id, pull_request_id=pr.id, revision_id=rev.id,
        kind="summary", dedupe_key="summary", github_comment_id=555, body_hash="0" * 64,
        status="posted"))
    session.flush()
    api = FakeApi()
    result = post(session, rev, api, [])
    assert result.summary == "created"
    srow = summary_row(session, pr)
    assert srow.github_comment_id == api.issue_comments[0].id != 555


def test_existing_marker_comment_is_adopted_without_stored_row(session, pr, rev):
    api = FakeApi()
    api.add_comment("someone", "unrelated")
    first = api.add_comment("CodeGuard-Bot", "old\n\n" + MARKER)
    api.add_comment(BOT, "second\n\n" + MARKER)
    preview = approve(session, rev, [])
    result = post(session, rev, api, [])
    assert result.summary == "updated"
    assert api.writes == [("update_issue_comment", REPO, first, preview.summary_body)]
    assert summary_row(session, pr).github_comment_id == first


def test_marker_of_another_pr_is_ignored(session, pr, rev):
    api = FakeApi()
    other = api.add_comment(BOT, "<!-- codeguard:summary pr=70 -->")
    result = post(session, rev, api, [])
    assert result.summary == "created"
    assert api.comment_body(other) == "<!-- codeguard:summary pr=70 -->"


def test_marker_hijack_by_another_user_is_ignored(session, pr, rev):
    api = FakeApi()
    hostile = "planted " + MARKER
    theirs = api.add_comment("mallory", hostile)
    result = post(session, rev, api, [])
    assert result.summary == "created"
    assert [w[0] for w in api.writes] == ["create_issue_comment"]
    assert all(w[2] != theirs for w in api.writes if w[0] == "update_issue_comment")
    assert api.comment_body(theirs) == hostile
    assert summary_row(session, pr).github_comment_id != theirs


# --- summary errors ---------------------------------------------------------------------


@pytest.mark.parametrize("exc", [
    GitHubAuthError("token " + SECRET), GitHubPermissionDenied("x"),
    GitHubRateLimited("x"), GitHubUnavailable("x"), GitHubNotFound("x"),
])
@pytest.mark.parametrize("method", ["create_issue_comment", "get_authenticated_login",
                                    "list_issue_comments"])
def test_summary_errors_propagate_and_record_nothing(session, pr, rev, exc, method):
    a = add_finding(session, rev)
    api = FakeApi()
    api.fail[method] = exc
    with pytest.raises(type(exc)):
        post(session, rev, api, [a.id])
    assert "create_pull_review" not in api.names()
    assert "create_pull_comment" not in api.names()
    assert rows(session, pr) == []


def test_summary_update_error_keeps_the_old_row(session, pr, rev):
    a = add_finding(session, rev)
    api = FakeApi()
    post(session, rev, api, [a.id])
    old = summary_row(session, pr)
    old_state = (old.body_hash, old.github_comment_id, old.revision_id, old.posted_at)
    session.add(ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id,
                            body="Edited."))
    session.flush()
    api.fail["update_issue_comment"] = GitHubRateLimited("x")
    with pytest.raises(GitHubRateLimited):
        post(session, rev, api, [a.id])
    row = summary_row(session, pr)
    assert (row.body_hash, row.github_comment_id, row.revision_id, row.posted_at) == old_state


# --- inline chunking, fallback and failures ---------------------------------------------


def many(session, rev, n):
    return [add_finding(session, rev, i + 1, title=f"t{i}") for i in range(n)]


def test_chunks_of_thirty(session, pr, rev):
    fs = many(session, rev, 35)
    api = FakeApi()
    result = post(session, rev, api, [f.id for f in fs])
    assert result == PostResult("created", 35, 0, 0)
    reviews = [w for w in api.writes if w[0] == "create_pull_review"]
    assert [len(w[4]) for w in reviews] == [30, 5]
    preview = approve(session, rev, [f.id for f in fs])
    chosen = [InlineComment(c.path, c.line, c.body)
              for c in preview.inline if c.selected and c.eligible]
    assert reviews[0][4] + reviews[1][4] == chosen
    assert len(inline_rows(session, pr)) == 35


def test_batch_rejected_falls_back_per_comment(session, pr, rev):
    a, b, c = many(session, rev, 3)
    api = FakeApi()
    api.fail["create_pull_review"] = GitHubRejected("x")
    api.fail["create_pull_comment"] = (
        lambda repo, number, commit, comment: GitHubRejected("bad " + SECRET + comment.body)
        if comment.line == b.start_line else None)
    result = post(session, rev, api, [a.id, b.id, c.id])
    assert result == PostResult("created", 2, 0, 1)
    singles = [w for w in api.writes if w[0] == "create_pull_comment"]
    assert [w[4].line for w in singles] == [1, 2, 3]
    assert all(w[3] == HEAD for w in singles)
    irows = inline_rows(session, pr)
    assert irows[b.fingerprint].status == "failed"
    assert irows[b.fingerprint].error == "github: rejected"
    assert irows[b.fingerprint].github_comment_id is None
    assert irows[b.fingerprint].posted_at is None
    for f in (a, c):
        assert irows[f.fingerprint].status == "posted"
        assert irows[f.fingerprint].github_comment_id is not None
    assert summary_row(session, pr).status == "posted"


@pytest.mark.parametrize("exc,error", [
    (GitHubRateLimited("x " + SECRET), "github: rate limited"),
    (GitHubUnavailable("x"), "github: unavailable"),
    (GitHubAuthError("x"), "github: write permission missing"),
    (GitHubPermissionDenied("x"), "github: write permission missing"),
    (GitHubNotFound("x"), "github: not found"),
])
def test_error_in_second_chunk_marks_remaining_failed(session, pr, rev, exc, error):
    fs = many(session, rev, 65)
    api = FakeApi()
    api.fail["create_pull_review"] = [None, exc]
    result = post(session, rev, api, [f.id for f in fs[:50]], s=settings(post_max_inline=50))
    assert result == PostResult("created", 30, 0, 20)
    assert [len(w[4]) for w in api.writes if w[0] == "create_pull_review"] == [30, 20]
    statuses = [inline_rows(session, pr)[f.fingerprint] for f in fs[:50]]
    assert [r.status for r in statuses] == ["posted"] * 30 + ["failed"] * 20
    assert {r.error for r in statuses[30:]} == {error}
    assert summary_row(session, pr).status == "posted"


def test_rate_limit_stops_further_chunks(session, pr, rev):
    fs = many(session, rev, 65)
    api = FakeApi()
    api.fail["create_pull_review"] = GitHubRateLimited("x")
    s = settings(post_max_inline=50)
    result = post(session, rev, api, [f.id for f in fs[:50]], s=s)
    assert result == PostResult("created", 0, 0, 50)
    assert len([w for w in api.writes if w[0] == "create_pull_review"]) == 1


def test_rate_limit_during_fallback_stops_and_marks_remaining(session, pr, rev):
    fs = many(session, rev, 4)
    api = FakeApi()
    api.fail["create_pull_review"] = GitHubRejected("x")
    api.fail["create_pull_comment"] = [None, GitHubRateLimited("x")]
    result = post(session, rev, api, [f.id for f in fs])
    assert result == PostResult("created", 1, 0, 3)
    assert len([w for w in api.writes if w[0] == "create_pull_comment"]) == 2
    irows = inline_rows(session, pr)
    assert [irows[f.fingerprint].status for f in fs] == ["posted", "failed", "failed",
                                                         "failed"]
    assert {irows[f.fingerprint].error for f in fs[1:]} == {"github: rate limited"}


def test_stored_errors_never_carry_tokens_or_bodies(session, pr, rev):
    fs = many(session, rev, 3)
    api = FakeApi()
    api.fail["create_pull_review"] = GitHubRejected(SECRET)
    api.fail["create_pull_comment"] = [GitHubRejected(SECRET), GitHubUnavailable(SECRET)]
    post(session, rev, api, [f.id for f in fs])
    errors = [r.error for r in rows(session, pr) if r.error is not None]
    assert errors and set(errors) <= FIXED_ERRORS
    for r in rows(session, pr):
        assert r.error is None or (SECRET not in r.error and "SQL" not in r.error)


def test_failed_row_is_retried_and_flipped_to_posted(session, pr, rev):
    a, b = many(session, rev, 2)
    api = FakeApi()
    api.fail["create_pull_review"] = GitHubRejected("x")
    api.fail["create_pull_comment"] = [None, GitHubRejected("x")]
    post(session, rev, api, [a.id, b.id])
    failed = inline_rows(session, pr)[b.fingerprint]
    assert failed.status == "failed"
    failed_id = failed.id

    api.fail.clear()
    api.calls.clear()
    result = post(session, rev, api, [a.id, b.id])
    assert result == PostResult("unchanged", 1, 1, 0)
    (review_call,) = [w for w in api.writes if w[0] == "create_pull_review"]
    assert [c.line for c in review_call[4]] == [b.start_line]
    row = inline_rows(session, pr)[b.fingerprint]
    assert (row.id, row.status, row.error) == (failed_id, "posted", None)
    assert row.posted_at is not None


def test_posted_row_is_never_downgraded(session, pr, rev):
    a = add_finding(session, rev)
    session.add(PostedComment(
        organization_id=rev.organization_id, pull_request_id=pr.id, revision_id=None,
        kind="inline", dedupe_key=a.fingerprint, github_comment_id=42, path=a.path,
        line=a.start_line, body_hash="1" * 64, status="posted"))
    session.flush()
    api = FakeApi()
    api.fail["create_pull_review"] = GitHubRateLimited("x")
    api.fail["create_pull_comment"] = GitHubRejected("x")
    result = post(session, rev, api, [a.id])
    assert result == PostResult("created", 0, 1, 0)
    assert "create_pull_review" not in api.names()
    row = inline_rows(session, pr)[a.fingerprint]
    assert (row.status, row.github_comment_id, row.body_hash, row.error) == (
        "posted", 42, "1" * 64, None)


def test_other_prs_rows_do_not_dedupe(session, pr, rev):
    a = add_finding(session, rev, fp="shared-fp")
    other = PullRequest(
        organization_id=pr.organization_id, project_id=pr.project_id, number=8, title="x",
        author="a", state="open", draft=False, base_ref="main", head_ref="g",
        head_repo=REPO, html_url="https://example.invalid/o/r/8", latest_head_sha=HEAD2)
    session.add(other)
    session.flush()
    session.add(PostedComment(
        organization_id=pr.organization_id, pull_request_id=other.id, kind="inline",
        dedupe_key="shared-fp", body_hash="1" * 64, status="posted"))
    session.flush()
    result = post(session, rev, FakeApi(), [a.id])
    assert result.inline_posted == 1


# --- small units and hygiene ------------------------------------------------------------


def test_dedupe_key_is_the_full_fingerprint_or_its_hash():
    fp = "a" * 64
    assert dedupe_key(fp) == fp
    assert dedupe_key("b" * 128) == "b" * 128
    long = "c" * 129
    assert dedupe_key(long) == sha(long)


def test_one_log_line_without_bodies(session, pr, rev, caplog):
    a = add_finding(session, rev, title="UNIQUE-TITLE-TEXT")
    api = FakeApi()
    with caplog.at_level(logging.DEBUG, logger="app.review.post.poster"):
        post(session, rev, api, [a.id])
    lines = [r.getMessage() for r in caplog.records if r.name == "app.review.post.poster"]
    assert lines == [
        f"post_review pr={NUMBER} summary=created inline_posted=1 skipped=0 failed=0"]


def test_module_only_writes_through_the_injected_api():
    src = inspect.getsource(poster_mod)
    assert "GitHubApi(" not in src
    assert "httpx" not in src
    assert ".commit(" not in src


# --- inline wall-time deadline ----------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def jump(self, seconds):
        def rule(*args):
            self.t += seconds
            return None
        return rule


def post_with_clock(session, rev, api, ids, clock, s=None):
    s = s or settings()
    h = approve(session, rev, ids, s).hash
    return post_review(session, rev, api, s, approved_hash=h, inline_ids=ids, clock=clock)


def test_inline_deadline_defaults_to_monotonic_and_600_s():
    import time

    assert poster_mod.INLINE_DEADLINE_S == 600
    assert inspect.signature(post_review).parameters["clock"].default is None
    assert inspect.signature(poster_mod._post_inline).parameters["clock"].default is (
        time.monotonic)


def test_inline_deadline_stops_further_chunks(session, pr, rev, monkeypatch):
    monkeypatch.setattr(poster_mod, "INLINE_CHUNK", 10)
    fs = many(session, rev, 25)
    clock = FakeClock()
    api = FakeApi()
    api.fail["create_pull_review"] = clock.jump(601)
    result = post_with_clock(session, rev, api, [f.id for f in fs], clock)
    assert result == PostResult("created", 10, 0, 15)
    assert [len(w[4]) for w in api.writes if w[0] == "create_pull_review"] == [10]
    irows = inline_rows(session, pr)
    statuses = [irows[f.fingerprint] for f in sorted(fs, key=lambda f: f.start_line)]
    assert sorted(r.status for r in statuses) == ["failed"] * 15 + ["posted"] * 10
    assert {r.error for r in statuses if r.status == "failed"} == {"github: unavailable"}
    assert summary_row(session, pr).status == "posted"


def test_inline_deadline_not_reached_at_exactly_600_s(session, pr, rev, monkeypatch):
    monkeypatch.setattr(poster_mod, "INLINE_CHUNK", 10)
    fs = many(session, rev, 25)
    clock = FakeClock()
    api = FakeApi()
    api.fail["create_pull_review"] = clock.jump(300)
    result = post_with_clock(session, rev, api, [f.id for f in fs], clock)
    # 0 s, 300 s, 600 s: the third chunk still starts; nothing runs after it.
    assert result == PostResult("created", 25, 0, 0)


def test_inline_deadline_stops_the_per_comment_fallback(session, pr, rev):
    fs = many(session, rev, 4)
    clock = FakeClock()
    api = FakeApi()
    api.fail["create_pull_review"] = GitHubRejected("x")
    api.fail["create_pull_comment"] = clock.jump(601)
    result = post_with_clock(session, rev, api, [f.id for f in fs], clock)
    assert result == PostResult("created", 1, 0, 3)
    assert len([w for w in api.writes if w[0] == "create_pull_comment"]) == 1
    irows = inline_rows(session, pr)
    assert [irows[f.fingerprint].status for f in fs] == ["posted", "failed", "failed",
                                                         "failed"]
    assert {irows[f.fingerprint].error for f in fs[1:]} == {"github: unavailable"}


def test_module_has_no_assert_statements():
    import ast

    tree = ast.parse(inspect.getsource(poster_mod))
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Assert)]
