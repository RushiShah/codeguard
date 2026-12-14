"""The conftest guard keeps every test away from real GitHub writes unless it opts out."""

import json

import httpx
import pytest

from app.review.github_api import GitHubApi, InlineComment

TOKEN = "".join(["gh", "p_", "G" * 36])
SHA = "e" * 40
GUARD_TEXT = "real GitHub write attempted in a test"


def _resp(status, data):
    return httpx.Response(status, stream=httpx.ByteStream(json.dumps(data).encode()))


def _api(calls):
    def h(r):
        calls.append(r)
        return _resp(201, {"id": 1})

    return GitHubApi(TOKEN, transport=httpx.MockTransport(h))


def _writes(a):
    return [
        lambda: a.create_issue_comment("o/r", 7, "b"),
        lambda: a.update_issue_comment("o/r", 9, "b"),
        lambda: a.create_pull_review("o/r", 7, SHA, [InlineComment("a.py", 1, "b")]),
        lambda: a.create_pull_comment("o/r", 7, SHA, InlineComment("a.py", 1, "b")),
        lambda: a._send("POST", "/repos/o/r/issues/7/comments", {"body": "b"}),
    ]


def test_guard_blocks_every_write_by_default():
    calls = []
    a = _api(calls)
    for call in _writes(a):
        with pytest.raises(AssertionError, match=GUARD_TEXT):
            call()
    with GitHubApi(TOKEN) as bare:
        with pytest.raises(AssertionError, match=GUARD_TEXT):
            bare.create_issue_comment("o/r", 7, "hello")
    assert calls == []


def test_guard_can_be_lifted_deliberately(real_github_writes):
    calls = []
    assert _api(calls).create_issue_comment("o/r", 7, "b") == 1
    assert len(calls) == 1


def test_guard_is_back_after_a_lifted_test():
    with pytest.raises(AssertionError, match=GUARD_TEXT):
        _api([]).create_issue_comment("o/r", 7, "b")


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE", "post"])
def test_guard_refuses_non_get_requests_below_send(method):
    calls = []
    a = _api(calls)
    with pytest.raises(AssertionError, match=GUARD_TEXT):
        a._request(method, "/repos/o/r/issues/7/comments", json_body={"body": "b"})
    assert calls == []


def test_guard_lets_get_requests_through():
    calls = []
    status, _, data = _api(calls)._request("GET", "/user")
    assert data == {"id": 1} and len(calls) == 1


def test_lifted_guard_restores_request(real_github_writes):
    calls = []
    _, _, data = _api(calls)._request("POST", "/repos/o/r/issues/7/comments", json_body={"body": "b"})
    assert data == {"id": 1} and calls[0].method == "POST"


def test_reads_are_not_guarded():
    a = GitHubApi(TOKEN, transport=httpx.MockTransport(lambda r: _resp(200, {"login": "me"})))
    assert a.get_authenticated_login() == "me"
