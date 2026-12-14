"""A recording stand-in for ``GitHubApi`` used by the posting tests.

It is a separate class (never the real ``GitHubApi``), so the autouse write guard stays in
force. Every call is recorded as a tuple in ``calls``; ``writes`` lists only the write
calls. A method's behaviour is set per test through ``fail``: the value for a method name
may be an exception (raised on every call), a list (one entry per call; ``None`` means
succeed, an exception is raised; once exhausted, calls succeed), or a callable that
receives the call's arguments and returns an exception to raise or ``None``.
"""

from dataclasses import replace

import pytest

from app.review.github_api import GitHubNotFound, InlineComment, IssueComment, PullSummary

HEAD = "abcdef1234" + "0" * 30
HEAD2 = "1234abcdef" + "0" * 30
BASE = "b" * 40
BOT = "codeguard-bot"

WRITE_METHODS = (
    "create_issue_comment",
    "update_issue_comment",
    "create_pull_review",
    "create_pull_comment",
)


class FakeApi:
    def __init__(self, *, head_sha=HEAD, login=BOT, allow_writes=True):
        self.head_sha = head_sha
        self.login = login
        self.allow_writes = allow_writes
        self.calls: list[tuple] = []
        self.fail: dict[str, object] = {}
        self.issue_comments: list[IssueComment] = []
        self.review_comments: list[InlineComment] = []
        self._next_id = 1000

    # --- helpers ---------------------------------------------------------------------

    @property
    def writes(self) -> list[tuple]:
        return [c for c in self.calls if c[0] in WRITE_METHODS]

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def add_comment(self, login: str, body: str) -> int:
        cid = self._new_id()
        self.issue_comments.append(IssueComment(cid, login, body))
        return cid

    def comment_body(self, cid: int) -> str | None:
        for c in self.issue_comments:
            if c.id == cid:
                return c.body
        return None

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _call(self, name: str, *args):
        self.calls.append((name, *args))
        if name in WRITE_METHODS and not self.allow_writes:
            raise AssertionError(f"write not allowed in this test: {name}")
        rule = self.fail.get(name)
        exc = None
        if isinstance(rule, BaseException):
            exc = rule
        elif isinstance(rule, list):
            exc = rule.pop(0) if rule else None
        elif callable(rule):
            exc = rule(*args)
        if exc is not None:
            raise exc

    # --- reads -----------------------------------------------------------------------

    def get_pull(self, repo, number):
        self._call("get_pull", repo, number)
        return PullSummary(
            number=number, title="t", author="alice", state="open", draft=False,
            base_ref="main", head_ref="f", head_repo=repo, html_url="https://example.invalid",
            head_sha=self.head_sha, base_sha=BASE,
        )

    def get_authenticated_login(self):
        self._call("get_authenticated_login")
        return self.login

    def list_issue_comments(self, repo, number, max_pages=10):
        self._call("list_issue_comments", repo, number)
        return list(self.issue_comments)

    # --- writes ----------------------------------------------------------------------

    def create_issue_comment(self, repo, number, body):
        self._call("create_issue_comment", repo, number, body)
        return self.add_comment(self.login, body)

    def update_issue_comment(self, repo, comment_id, body):
        self._call("update_issue_comment", repo, comment_id, body)
        for i, c in enumerate(self.issue_comments):
            if c.id == comment_id:
                self.issue_comments[i] = replace(c, body=body)
                return None
        raise GitHubNotFound("pull request or comment not found (404)")

    def create_pull_review(self, repo, number, commit_id, comments):
        self._call("create_pull_review", repo, number, commit_id, list(comments))
        self.review_comments.extend(comments)
        # GitHub's own order, not the input order.
        return [self._new_id() for _ in comments][::-1]

    def create_pull_comment(self, repo, number, commit_id, comment):
        self._call("create_pull_comment", repo, number, commit_id, comment)
        self.review_comments.append(comment)
        return self._new_id()


@pytest.fixture
def api():
    return FakeApi()
