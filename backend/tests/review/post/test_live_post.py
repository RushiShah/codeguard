"""Opt-in live verification of the GitHub WRITE path: the real ``GitHubApi`` write methods
against real GitHub, with the owner's token, on a scratch repository's pull request.

USE A THROWAWAY REPOSITORY AND PULL REQUEST. These tests write to GitHub and nothing here
deletes what is written (``GitHubApi`` has no delete method): the comments are left behind
for MANUAL cleanup.

Skipped unless ``CG_LIVE_GITHUB_WRITE=1``. Tests 1-4 also need ``CG_LIVE_GITHUB_REPO``
(``owner/name``), ``CG_LIVE_GITHUB_PR`` (a pull request number in that repository) and a
``GITHUB_TOKEN`` configured through ``Settings`` (for example in ``backend/.env``; it is
never printed or asserted on). The token needs ``Pull requests: Read and write``.

Run: CG_LIVE_GITHUB_WRITE=1 CG_LIVE_GITHUB_REPO=owner/scratch CG_LIVE_GITHUB_PR=1 \
.venv/Scripts/python -W error -m pytest -q tests/review/post/test_live_post.py

What each test writes:

1. ``test_authenticated_login``: nothing (``GET /user``).
2. ``test_summary_comment_roundtrip``: ONE issue comment on the PR, created and then edited.
   It contains the marker ``<!-- codeguard:summary pr=N -->`` (N = the PR number) and the
   text "CodeGuard live check (safe to delete)". Find it by that text and delete it by hand.
3. ``test_inline_outside_diff_is_rejected``: expected to write NOTHING: it tries one inline
   comment on a path that is not in the PR and expects GitHub to refuse it. If GitHub
   unexpectedly accepts it, the test fails loudly and names the comment id to delete.
4. ``test_comment_review_with_inline_comment``: only when ``CG_LIVE_GITHUB_PATH`` and
   ``CG_LIVE_GITHUB_LINE`` name a line that IS changed in the PR. It posts ONE ``COMMENT``
   review exactly as ``create_pull_review`` sends it: the fixed one-line review body
   ``REVIEW_BODY`` and one inline comment that contains the marker
   ``<!-- codeguard:finding fp=livecheck -->``. Purpose: verify GitHub accepts that review
   shape. The review and its inline comment are left behind; find them by the marker or
   the review text and delete the comment by hand.
5. ``test_invalid_token_maps_to_auth_error``: nothing written (``GET /user`` with a
   deliberately invalid token); needs network but no valid token, repository or PR.

Test 3 records which exception GitHub answered with as the report property
``outside_diff_exception``; read it with ``--junitxml=live.xml -o junit_family=xunit1``
(the default xunit2 family cannot hold properties and pytest warns, which ``-W error``
turns into an error).

The suite-wide autouse guard (``tests/conftest.py``) makes every ``GitHubApi`` write raise.
These tests lift it for themselves only, through the ``real_github_writes`` fixture, which
monkeypatch undoes after each test: every other test stays protected. Collection reads no
token and makes no network call; ``Settings`` is built inside a fixture at run time.

The fake token is assembled at runtime so no token-shaped literal sits in the source.
"""

import os
import re

import pytest

from app.config import Settings
from app.review.github_api import (
    GitHubApi,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRejected,
    InlineComment,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("CG_LIVE_GITHUB_WRITE") != "1",
    reason="live GitHub write tests: set CG_LIVE_GITHUB_WRITE=1 (scratch repo and PR required)",
)

LIVE_TEXT = "CodeGuard live check (safe to delete)"


@pytest.fixture
def live_env():
    """Repo, PR number and token for the tests that write; skips with a reason if any is
    missing. The token is read through ``Settings`` and never printed."""
    repo = os.environ.get("CG_LIVE_GITHUB_REPO", "")
    pr_text = os.environ.get("CG_LIVE_GITHUB_PR", "")
    if not repo or not pr_text:
        pytest.skip("set CG_LIVE_GITHUB_REPO (owner/name) and CG_LIVE_GITHUB_PR (a number)")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
        part in (".", "..") for part in repo.split("/")
    ):
        pytest.skip("CG_LIVE_GITHUB_REPO must look like owner/name")
    if not re.fullmatch(r"[0-9]{1,9}", pr_text) or int(pr_text) < 1:
        pytest.skip("CG_LIVE_GITHUB_PR must be a positive pull request number")
    number = int(pr_text)
    try:
        token = Settings().github_token
    except Exception:
        token = None
    if not token:
        pytest.skip("no GITHUB_TOKEN configured (Settings)")
    return {"repo": repo, "number": number, "token": token}


@pytest.fixture
def api(live_env, real_github_writes):
    client = GitHubApi(live_env["token"])
    yield client
    client.close()


def test_authenticated_login(api):
    login = api.get_authenticated_login()
    assert isinstance(login, str) and login


def _find_by_marker(api, repo, number, marker, login):
    return [
        c
        for c in api.list_issue_comments(repo, number)
        if marker in c.body and c.user_login == login
    ]


def test_summary_comment_roundtrip(api, live_env):
    repo, number = live_env["repo"], live_env["number"]
    login = api.get_authenticated_login()
    marker = f"<!-- codeguard:summary pr={number} -->"
    body = f"{LIVE_TEXT}\n\n{marker}"
    cid = api.create_issue_comment(repo, number, body)
    assert isinstance(cid, int) and cid > 0

    found = [c for c in _find_by_marker(api, repo, number, marker, login) if c.id == cid]
    assert len(found) == 1, f"created comment {cid} not found by marker and author"
    assert found[0].body.replace("\r\n", "\n") == body

    new_body = f"{LIVE_TEXT} (edited)\n\n{marker}"
    api.update_issue_comment(repo, cid, new_body)

    again = [c for c in _find_by_marker(api, repo, number, marker, login) if c.id == cid]
    assert len(again) == 1, f"edited comment {cid} no longer found by marker and author"
    assert again[0].body.replace("\r\n", "\n") == new_body
    assert again[0].id == cid


def test_inline_outside_diff_is_rejected(api, live_env, record_property):
    repo, number = live_env["repo"], live_env["number"]
    head_sha = api.get_pull(repo, number).head_sha
    comment = InlineComment(
        "codeguard-live-check-does-not-exist.txt",
        1,
        f"{LIVE_TEXT}: this should never be posted\n\n<!-- codeguard:finding fp=livecheck-outside -->",
    )
    try:
        created = api.create_pull_comment(repo, number, head_sha, comment)
    except (GitHubRejected, GitHubNotFound) as exc:
        # Records which one GitHub really answers (422 rejected or 404 not found); see the
        # module docstring for how to read it.
        record_property("outside_diff_exception", type(exc).__name__)
        return
    pytest.fail(
        f"GitHub ACCEPTED an inline comment on a file outside the PR: comment id {created} "
        "was created on the scratch PR; delete it by hand"
    )


@pytest.mark.skipif(
    not (os.environ.get("CG_LIVE_GITHUB_PATH") and os.environ.get("CG_LIVE_GITHUB_LINE")),
    reason="needs a PR with a known changed line: set CG_LIVE_GITHUB_PATH and CG_LIVE_GITHUB_LINE",
)
def test_comment_review_with_inline_comment(api, live_env):
    """GitHub accepts a COMMENT review with the fixed review body ``REVIEW_BODY`` and one
    inline comment, as ``create_pull_review`` sends it. Leaves ONE review with ONE inline
    comment behind (marker ``<!-- codeguard:finding fp=livecheck -->``): delete it by hand."""
    repo, number = live_env["repo"], live_env["number"]
    path = os.environ["CG_LIVE_GITHUB_PATH"].strip()
    line_text = os.environ["CG_LIVE_GITHUB_LINE"].strip()
    if not path:
        pytest.skip("CG_LIVE_GITHUB_PATH is empty")
    if not re.fullmatch(r"[0-9]{1,9}", line_text) or int(line_text) < 1:
        pytest.skip("CG_LIVE_GITHUB_LINE must be a line number >= 1")
    line = int(line_text)
    head_sha = api.get_pull(repo, number).head_sha
    comment = InlineComment(
        path, line, f"{LIVE_TEXT}\n\n<!-- codeguard:finding fp=livecheck -->"
    )
    try:
        ids = api.create_pull_review(repo, number, head_sha, [comment])
    except GitHubRejected as exc:
        pytest.fail(
            f"GitHub answered {type(exc).__name__} (422) to the COMMENT review. Either "
            f"{path}:{line} is not a changed line of PR #{number} (check "
            "CG_LIVE_GITHUB_PATH / CG_LIVE_GITHUB_LINE against the PR diff), or GitHub "
            "rejected the review shape (fixed body, event COMMENT, line/side RIGHT)"
        )
    # [] means "created, ids unknown"; otherwise exactly the one comment we sent.
    assert ids == [] or (len(ids) == 1 and isinstance(ids[0], int) and ids[0] > 0), ids


def test_invalid_token_maps_to_auth_error(real_github_writes):
    bad = "ghp_" + "invalid" + "0" * 30
    with GitHubApi(bad) as client:
        with pytest.raises(GitHubAuthError):
            client.get_authenticated_login()
