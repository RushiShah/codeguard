from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from app.models import Job, Organization, Project, PullRequest, PullRequestRevision
from app.review.github_api import GitHubRateLimited, PullsPage, PullSummary
from app.review.poller import PollResult, poll_project

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
LATER = datetime(2030, 1, 2, tzinfo=timezone.utc)


def pull(number=1, sha="a" * 40, **kw):
    fields = dict(
        title="Fix", author="octo", state="open", draft=False, base_ref="main",
        head_ref="feat", head_repo="a/b", html_url=f"https://github.com/a/b/pull/{number}",
        base_sha="b" * 40,
    )
    fields.update(kw)
    return PullSummary(number=number, head_sha=sha, **fields)


class FakeApi:
    def __init__(self, pulls=(), etag='"e1"', not_modified=False, singles=None, error=None):
        self.pulls = list(pulls)
        self.etag = etag
        self.not_modified = not_modified
        self.singles = singles or {}
        self.error = error
        self.list_calls = []
        self.get_calls = []

    def list_open_pulls(self, repo, etag=None):
        self.list_calls.append((repo, etag))
        if self.error:
            raise self.error
        if self.not_modified:
            return PullsPage(True, [], etag)
        return PullsPage(False, list(self.pulls), self.etag)

    def get_pull(self, repo, number):
        self.get_calls.append((repo, number))
        if self.error:
            raise self.error
        return self.singles[number]


def make_project(session, repo="a/b", enabled=True, name="p"):
    org = Organization(name=name)
    session.add(org)
    session.flush()
    p = Project(
        organization_id=org.id, name=name, source_type="github", github_repo=repo,
        review_enabled=enabled,
    )
    session.add(p)
    session.flush()
    return p


def count(session, model):
    return session.scalar(sa.select(sa.func.count()).select_from(model))


def test_first_poll_creates_pr_revision_and_job(session):
    p = make_project(session)
    api = FakeApi([pull(1)])
    res = poll_project(session, p, api, now=NOW)
    assert res == PollResult(1, 0, 0, False)
    assert api.list_calls == [("a/b", None)]
    pr = session.scalars(sa.select(PullRequest)).one()
    assert pr.organization_id == p.organization_id and pr.project_id == p.id
    assert (pr.title, pr.author, pr.state, pr.latest_head_sha) == ("Fix", "octo", "open", "a" * 40)
    rev = session.scalars(sa.select(PullRequestRevision)).one()
    assert rev.status == "pending" and rev.head_sha == "a" * 40 and rev.base_sha == "b" * 40
    assert rev.organization_id == p.organization_id and rev.pull_request_id == pr.id
    job = session.scalars(sa.select(Job)).one()
    assert job.kind == "ingest_revision" and job.dedupe_key == str(rev.id)
    assert job.payload == {"revision_id": str(rev.id)}
    assert p.pulls_etag == '"e1"' and p.last_polled_at == NOW


def test_not_modified_only_updates_last_polled_at(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1)]), now=NOW)
    api = FakeApi(not_modified=True, etag='"other"')
    res = poll_project(session, p, api, now=LATER)
    assert res == PollResult(0, 0, 0, True)
    assert api.list_calls == [("a/b", '"e1"')]
    assert p.pulls_etag == '"e1"' and p.last_polled_at == LATER
    assert count(session, PullRequestRevision) == 1 and count(session, Job) == 1
    assert api.get_calls == []


def test_new_commit_creates_second_revision_and_keeps_first(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1, "a" * 40)]), now=NOW)
    res = poll_project(session, p, FakeApi([pull(1, "c" * 40, base_sha="d" * 40)]), now=LATER)
    assert res == PollResult(1, 1, 0, False)
    pr = session.scalars(sa.select(PullRequest)).one()
    assert pr.latest_head_sha == "c" * 40
    revs = {r.head_sha: r for r in session.scalars(sa.select(PullRequestRevision))}
    assert set(revs) == {"a" * 40, "c" * 40}
    assert revs["a" * 40].status == "pending" and revs["a" * 40].base_sha == "b" * 40
    assert revs["c" * 40].base_sha == "d" * 40
    assert count(session, Job) == 2


def test_draft_pr_has_row_but_no_revision_or_job(session):
    p = make_project(session)
    res = poll_project(session, p, FakeApi([pull(1, draft=True)]), now=NOW)
    assert res == PollResult(0, 0, 0, False)
    pr = session.scalars(sa.select(PullRequest)).one()
    assert pr.draft is True and pr.latest_head_sha == "a" * 40
    assert count(session, PullRequestRevision) == 0 and count(session, Job) == 0


def test_draft_to_ready_creates_revision_then(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1, draft=True)]), now=NOW)
    res = poll_project(session, p, FakeApi([pull(1, draft=False)]), now=LATER)
    assert res == PollResult(1, 1, 0, False)
    assert session.scalars(sa.select(PullRequest)).one().draft is False
    assert count(session, PullRequestRevision) == 1 and count(session, Job) == 1


def test_draft_head_moves_while_draft_creates_nothing(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1, "a" * 40, draft=True)]), now=NOW)
    res = poll_project(session, p, FakeApi([pull(1, "c" * 40, draft=True)]), now=LATER)
    assert res == PollResult(0, 1, 0, False)
    assert session.scalars(sa.select(PullRequest)).one().latest_head_sha == "c" * 40
    assert count(session, PullRequestRevision) == 0


def test_disappeared_pr_merged(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1), pull(2, "e" * 40)]), now=NOW)
    api = FakeApi([pull(2, "e" * 40)], etag='"e2"', singles={1: pull(1, state="merged")})
    res = poll_project(session, p, api, now=LATER)
    assert res == PollResult(0, 0, 1, False)
    assert api.get_calls == [("a/b", 1)]
    states = {r.number: r.state for r in session.scalars(sa.select(PullRequest))}
    assert states == {1: "merged", 2: "open"}
    assert count(session, PullRequestRevision) == 2  # revisions kept, none added


def test_disappeared_pr_closed_and_still_open_left_alone(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1), pull(2, "e" * 40)]), now=NOW)
    api = FakeApi([], singles={1: pull(1, state="closed"), 2: pull(2, "e" * 40, state="open")})
    res = poll_project(session, p, api, now=LATER)
    assert res == PollResult(0, 0, 1, False)
    states = {r.number: r.state for r in session.scalars(sa.select(PullRequest))}
    assert states == {1: "closed", 2: "open"}


def test_closed_pr_gets_no_new_revision_and_is_not_refetched(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1)]), now=NOW)
    poll_project(session, p, FakeApi([], singles={1: pull(1, "f" * 40, state="closed")}), now=LATER)
    api = FakeApi([])
    res = poll_project(session, p, api, now=LATER)
    assert res == PollResult(0, 0, 0, False)
    assert api.get_calls == []
    assert count(session, PullRequestRevision) == 1


def test_identical_polls_are_idempotent(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1), pull(2, "e" * 40)]), now=NOW)
    res = poll_project(session, p, FakeApi([pull(1), pull(2, "e" * 40)]), now=LATER)
    assert res == PollResult(0, 0, 0, False)
    assert count(session, PullRequest) == 2
    assert count(session, PullRequestRevision) == 2 and count(session, Job) == 2


def test_existing_revision_for_head_sha_is_not_recreated_or_reenqueued(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1, "a" * 40)]), now=NOW)
    poll_project(session, p, FakeApi([pull(1, "c" * 40)]), now=NOW)
    # head moves back to an older sha (force push back): revision already exists
    res = poll_project(session, p, FakeApi([pull(1, "a" * 40)]), now=LATER)
    assert res.new_revisions == 0 and res.updated_prs == 1
    assert count(session, PullRequestRevision) == 2 and count(session, Job) == 2


def test_updated_prs_counts_changed_fields(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1)]), now=NOW)
    res = poll_project(session, p, FakeApi([pull(1, title="New title")]), now=LATER)
    assert res == PollResult(0, 1, 0, False)
    assert session.scalars(sa.select(PullRequest)).one().title == "New title"


def test_same_pr_number_in_two_projects_does_not_collide(session):
    p1 = make_project(session, "a/b", name="one")
    p2 = make_project(session, "c/d", name="two")
    poll_project(session, p1, FakeApi([pull(1)]), now=NOW)
    poll_project(session, p2, FakeApi([pull(1)]), now=NOW)
    prs = session.scalars(sa.select(PullRequest)).all()
    assert len(prs) == 2 and {x.project_id for x in prs} == {p1.id, p2.id}
    assert {x.organization_id for x in prs} == {p1.organization_id, p2.organization_id}
    assert count(session, PullRequestRevision) == 2


def test_review_disabled_raises_before_api_call(session):
    p = make_project(session, enabled=False)
    api = FakeApi([pull(1)])
    with pytest.raises(ValueError):
        poll_project(session, p, api, now=NOW)
    assert api.list_calls == [] and p.last_polled_at is None


def test_missing_github_repo_raises(session):
    p = make_project(session, repo=None)
    api = FakeApi([pull(1)])
    with pytest.raises(ValueError):
        poll_project(session, p, api, now=NOW)
    assert api.list_calls == []


def test_long_strings_are_truncated(session):
    p = make_project(session)
    big = "x" * 10_000
    poll_project(
        session, p,
        FakeApi([pull(1, title=big, author=big, base_ref=big, head_ref=big, head_repo=big, html_url=big)]),
        now=NOW,
    )
    pr = session.scalars(sa.select(PullRequest)).one()
    assert len(pr.title) == 512 and len(pr.html_url) == 512
    assert len(pr.author) == len(pr.base_ref) == len(pr.head_ref) == len(pr.head_repo) == 255
    # a second identical poll sees no change despite truncation
    res = poll_project(
        session, p,
        FakeApi([pull(1, title=big, author=big, base_ref=big, head_ref=big, head_repo=big, html_url=big)]),
        now=LATER,
    )
    assert res == PollResult(0, 0, 0, False)


def test_fork_pr_stores_head_repo(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1, head_repo="fork/b")]), now=NOW)
    assert session.scalars(sa.select(PullRequest)).one().head_repo == "fork/b"


def test_new_etag_none_clears_stored_etag(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1)]), now=NOW)
    poll_project(session, p, FakeApi([pull(1)], etag=None), now=LATER)
    assert p.pulls_etag is None


def test_default_now_is_timezone_aware(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([]))
    assert p.last_polled_at.tzinfo is not None


def test_rate_limit_on_list_propagates_with_no_state_change(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1)]), now=NOW)
    err = GitHubRateLimited("slow down")
    with pytest.raises(GitHubRateLimited) as ei:
        poll_project(session, p, FakeApi(error=err), now=LATER)
    assert ei.value is err
    assert p.pulls_etag == '"e1"' and p.last_polled_at == NOW
    assert not session.dirty and not session.new


def test_rate_limit_on_get_pull_leaves_session_untouched(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1), pull(2, "e" * 40)]), now=NOW)

    class Api(FakeApi):
        def get_pull(self, repo, number):
            raise GitHubRateLimited("slow down")

    # PR 1 disappeared, PR 2 has a new head: nothing may be applied.
    api = Api([pull(2, "f" * 40)], etag='"e2"')
    with pytest.raises(GitHubRateLimited):
        poll_project(session, p, api, now=LATER)
    assert p.pulls_etag == '"e1"' and p.last_polled_at == NOW
    assert not session.dirty and not session.new
    assert {r.number: r.latest_head_sha for r in session.scalars(sa.select(PullRequest))} == {
        1: "a" * 40, 2: "e" * 40,
    }
    assert count(session, PullRequestRevision) == 2


def test_untrusted_strings_are_cleaned_before_storage(session):
    p = make_project(session)
    title = "a" + chr(0) + "b" + chr(0xD800) + "c"
    poll_project(session, p, FakeApi([pull(1, title=title, author="x" + chr(0), head_ref=chr(0xDC00))]), now=NOW)
    session.flush()
    pr = session.scalars(sa.select(PullRequest)).one()
    assert pr.title == "ab" + chr(0xFFFD) + "c"
    assert pr.author == "x" and pr.head_ref == chr(0xFFFD)
    session.expire_all()
    assert session.scalars(sa.select(PullRequest)).one().title == "ab" + chr(0xFFFD) + "c"


def test_nul_is_stripped_before_truncation(session):
    p = make_project(session)
    poll_project(session, p, FakeApi([pull(1, title=chr(0) * 600 + "x" * 600)]), now=NOW)
    assert session.scalars(sa.select(PullRequest)).one().title == "x" * 512
