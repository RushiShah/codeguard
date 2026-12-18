"""Write methods of the GitHub client (Plan 3A).

Every test in this module runs with the conftest write guard deliberately lifted (the
``real_github_writes`` fixture), so the real methods run against a recording fake
transport. No request leaves the process. The guard itself is tested in
``test_write_guard.py``.

The response fixtures below are recorded-style shapes of the GitHub REST API
(X-GitHub-Api-Version 2022-11-28), trimmed to the fields the client reads.
"""

import json as json_mod

import httpx
import pytest

from app.config import Settings
from app.ingestion.errors import IngestError
from app.review.github_api import (
    GitHubApi,
    GitHubAuthError,
    GitHubNotFound,
    GitHubPermissionDenied,
    GitHubRateLimited,
    GitHubRejected,
    GitHubUnavailable,
    InlineComment,
    IssueComment,
)

pytestmark = pytest.mark.usefixtures("real_github_writes")

# Assembled at runtime so no token-shaped literal sits in the source.
TOKEN = "".join(["gh", "p_", "W" * 12, "0123456789", "Z" * 14])
SHA = "d" * 40
NUL = chr(0)


def R(status, content=b"", headers=None, json=None):
    if json is not None:
        content = json_mod.dumps(json).encode()
    return httpx.Response(status, headers=headers or {}, stream=httpx.ByteStream(content))


def js(data, status=200, headers=None):
    return R(status, json=data, headers=headers)


class Recorder:
    """Fake transport handler: records each request and answers from a queue (or a function)."""

    def __init__(self, *responses):
        self.requests = []
        self.responses = list(responses)

    def __call__(self, request):
        request.read()
        self.requests.append(request)
        nxt = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return nxt(request) if callable(nxt) else nxt

    def body(self, i=0):
        return json_mod.loads(self.requests[i].content)


def api(rec, **kw):
    return GitHubApi(TOKEN, transport=httpx.MockTransport(rec), **kw)


def chain(exc):
    seen, stack = [], [exc]
    while stack:
        e = stack.pop()
        if e is None or any(e is x for x in seen):
            continue
        seen.append(e)
        stack += [e.__cause__, e.__context__]
    return seen


def assert_write_headers(req):
    assert req.url.scheme == "https" and req.url.host == "api.github.com"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert req.headers["accept"] == "application/vnd.github+json"
    assert req.headers["x-github-api-version"] == "2022-11-28"
    assert req.headers["accept-encoding"] == "identity"
    assert req.headers["content-type"] == "application/json"


# Recorded-style response shapes (trimmed).
ISSUE_COMMENT_CREATED = {
    "id": 1001,
    "node_id": "IC_x",
    "html_url": "https://github.com/o/r/pull/7#issuecomment-1001",
    "body": "hello",
    "user": {"login": "codeguard-owner", "id": 5, "type": "User"},
}
REVIEW_CREATED = {
    "id": 80,
    "node_id": "PRR_x",
    "user": {"login": "codeguard-owner"},
    "body": "",
    "state": "COMMENTED",
    "commit_id": SHA,
    "html_url": "https://github.com/o/r/pull/7#pullrequestreview-80",
    "pull_request_url": "https://api.github.com/repos/o/r/pulls/7",
}


def review_comment(cid, path="a.py", line=3):
    return {
        "id": cid,
        "pull_request_review_id": 80,
        "path": path,
        "line": line,
        "side": "RIGHT",
        "commit_id": SHA,
        "body": "x",
        "user": {"login": "codeguard-owner"},
    }


# ---- settings ----


def test_plan3a_settings_defaults():
    s = Settings(_env_file=None)
    assert s.github_write_enabled is False
    assert s.post_max_inline == 20
    assert s.summary_max_chars == 60000


@pytest.mark.parametrize("field,ok,bad", [
    ("post_max_inline", (1, 50), (0, 51, -1)),
    ("summary_max_chars", (1000, 65000), (999, 65001, 0)),
])
def test_plan3a_settings_bounds(field, ok, bad, monkeypatch):
    from pydantic import ValidationError

    for v in ok:
        assert getattr(Settings(_env_file=None, **{field: v}), field) == v
    for v in bad:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: v})
        monkeypatch.setenv(field.upper(), str(v))
        with pytest.raises(ValidationError):
            Settings(_env_file=None)
    monkeypatch.setenv(field.upper(), str(ok[1]))
    assert getattr(Settings(_env_file=None), field) == ok[1]


# ---- exceptions ----


def test_exception_hierarchy():
    assert issubclass(GitHubRejected, IngestError)
    assert not issubclass(GitHubRejected, GitHubNotFound)
    assert issubclass(GitHubPermissionDenied, GitHubAuthError)
    import app.review.github_api as mod

    for name in ("GitHubRejected", "GitHubPermissionDenied", "InlineComment", "IssueComment"):
        assert name in mod.__all__


# ---- create_issue_comment ----


def test_create_issue_comment_request_and_id():
    rec = Recorder(js(ISSUE_COMMENT_CREATED, status=201))
    assert api(rec).create_issue_comment("o/r", 7, "hello") == 1001
    (req,) = rec.requests
    assert req.method == "POST"
    assert req.url.raw_path == b"/repos/o/r/issues/7/comments"
    assert rec.body() == {"body": "hello"}
    assert_write_headers(req)


@pytest.mark.parametrize("data", [{}, {"id": "1"}, {"id": True}, {"id": 0}, {"id": -4}, [1], None])
def test_create_issue_comment_bad_shape(data):
    with pytest.raises(GitHubUnavailable):
        api(Recorder(js(data, status=201))).create_issue_comment("o/r", 7, "hello")


# ---- update_issue_comment ----


def test_update_issue_comment_request():
    rec = Recorder(js(dict(ISSUE_COMMENT_CREATED, body="new")))
    assert api(rec).update_issue_comment("o/r", 1001, "new") is None
    (req,) = rec.requests
    assert req.method == "PATCH"
    assert req.url.raw_path == b"/repos/o/r/issues/comments/1001"
    assert rec.body() == {"body": "new"}
    assert_write_headers(req)


# ---- create_pull_comment ----


def test_create_pull_comment_request_and_id():
    rec = Recorder(js(review_comment(555, "src/m.py", 12), status=201))
    cid = api(rec).create_pull_comment("o/r", 7, SHA, InlineComment("src/m.py", 12, "fix this"))
    assert cid == 555
    (req,) = rec.requests
    assert req.method == "POST"
    assert req.url.raw_path == b"/repos/o/r/pulls/7/comments"
    assert rec.body() == {"body": "fix this", "commit_id": SHA, "path": "src/m.py", "line": 12, "side": "RIGHT"}
    assert_write_headers(req)


def test_create_pull_comment_bad_shape():
    with pytest.raises(GitHubUnavailable):
        api(Recorder(js({"id": "x"}, status=201))).create_pull_comment("o/r", 7, SHA, InlineComment("a", 1, "b"))


# ---- create_pull_review ----


def test_create_pull_review_request_and_ids():
    rec = Recorder(
        js(REVIEW_CREATED),
        js([review_comment(901, "a.py", 3), review_comment(902, "b/c.py", 40)]),
    )
    comments = [InlineComment("a.py", 3, "first"), InlineComment("b/c.py", 40, "second")]
    ids = api(rec).create_pull_review("o/r", 7, SHA, comments)
    assert ids == [901, 902]
    post, get = rec.requests
    assert post.method == "POST"
    assert post.url.raw_path == b"/repos/o/r/pulls/7/reviews"
    assert rec.body(0) == {
        "commit_id": SHA,
        "event": "COMMENT",
        "body": "CodeGuard inline findings (automated evidence, not an approval).",
        "comments": [
            {"path": "a.py", "line": 3, "side": "RIGHT", "body": "first"},
            {"path": "b/c.py", "line": 40, "side": "RIGHT", "body": "second"},
        ],
    }
    assert rec.body(0)["event"] == "COMMENT"
    assert all(c["side"] == "RIGHT" for c in rec.body(0)["comments"])
    assert_write_headers(post)
    assert get.method == "GET"
    assert get.url.path == "/repos/o/r/pulls/7/reviews/80/comments"
    assert get.url.params.get("per_page") == "100"
    assert get.headers["authorization"] == f"Bearer {TOKEN}"


def test_create_pull_review_follow_up_paginates_and_skips_bad_items():
    link = {"link": '<https://api.github.com/repos/o/r/pulls/7/reviews/80/comments?per_page=100&page=2>; rel="next"'}
    rec = Recorder(
        js(REVIEW_CREATED),
        js([review_comment(1), {"id": "bad"}, "x", review_comment(2)], headers=link),
        js([review_comment(3)]),
    )
    ids = api(rec).create_pull_review("o/r", 7, SHA, [InlineComment("a.py", 1, "b")] * 3)
    assert ids == [1, 2, 3]
    assert len(rec.requests) == 3


@pytest.mark.parametrize(
    "follow_up",
    [
        R(500),
        R(404),
        R(403, headers={"x-ratelimit-remaining": "0"}),
        R(401),
        R(200, content=b"nope"),
        js({"not": "a list"}),
        js([], headers={"link": '<https://evil.example/x>; rel="next"'}),
    ],
)
def test_create_pull_review_follow_up_failure_returns_empty(follow_up):
    # Ruling: the review was created; losing the ids only costs idempotency tracking.
    rec = Recorder(js(REVIEW_CREATED), follow_up)
    assert api(rec).create_pull_review("o/r", 7, SHA, [InlineComment("a.py", 1, "b")]) == []
    assert len(rec.requests) == 2


def test_create_pull_review_follow_up_page_cap():
    loop = {"link": '<https://api.github.com/repos/o/r/pulls/7/reviews/80/comments?page=2>; rel="next"'}
    rec = Recorder(js(REVIEW_CREATED), lambda r: js([review_comment(1)], headers=loop))
    ids = api(rec).create_pull_review("o/r", 7, SHA, [InlineComment("a.py", 1, "b")])
    assert len(rec.requests) == 3
    assert ids == [1, 1]


@pytest.mark.parametrize("data", [{}, {"id": "80"}, {"id": False}, {"id": 0}, []])
def test_create_pull_review_missing_review_id_returns_empty(data):
    rec = Recorder(js(data))
    assert api(rec).create_pull_review("o/r", 7, SHA, [InlineComment("a.py", 1, "b")]) == []
    assert len(rec.requests) == 1


def test_create_pull_review_comment_count_limits():
    rec = Recorder(js(REVIEW_CREATED), js([]))
    a = api(rec)
    with pytest.raises(ValueError):
        a.create_pull_review("o/r", 7, SHA, [])
    with pytest.raises(ValueError):
        a.create_pull_review("o/r", 7, SHA, [InlineComment("a.py", 1, "b")] * 51)
    assert rec.requests == []
    a.create_pull_review("o/r", 7, SHA, [InlineComment("a.py", 1, "b")] * 50)
    assert len(rec.body(0)["comments"]) == 50


# ---- get_authenticated_login ----


def test_get_authenticated_login_cached():
    rec = Recorder(js({"login": "codeguard-owner", "id": 5, "type": "User"}))
    a = api(rec)
    assert a.get_authenticated_login() == "codeguard-owner"
    assert a.get_authenticated_login() == "codeguard-owner"
    (req,) = rec.requests
    assert req.method == "GET" and req.url.raw_path == b"/user"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("data", [{}, {"login": ""}, {"login": 5}, {"login": "x" * 101}, [], None])
def test_get_authenticated_login_bad_shape(data):
    with pytest.raises(GitHubUnavailable):
        api(Recorder(js(data))).get_authenticated_login()


def test_get_authenticated_login_401():
    with pytest.raises(GitHubAuthError):
        api(Recorder(R(401))).get_authenticated_login()


# ---- list_issue_comments ----


def issue_comment(cid, login="alice", body="hi"):
    return {"id": cid, "user": {"login": login}, "body": body, "html_url": f"https://github.com/o/r/pull/7#issuecomment-{cid}"}


def test_list_issue_comments_parses_and_paginates():
    def h(r):
        page = int(r.url.params.get("page", "1"))
        if page == 1:
            data = [issue_comment(1), issue_comment(2, login="bob", body="yo")]
            return js(data, headers={"link": '<https://api.github.com/repositories/1/issues/7/comments?per_page=100&page=2>; rel="next"'})
        return js([issue_comment(3, body=None), {"id": 4, "user": None, "body": 9}])

    rec = Recorder(h)
    got = api(rec).list_issue_comments("o/r", 7)
    assert got == [
        IssueComment(1, "alice", "hi"),
        IssueComment(2, "bob", "yo"),
        IssueComment(3, "alice", ""),
        IssueComment(4, "", ""),
    ]
    first = rec.requests[0]
    assert first.method == "GET"
    assert first.url.path == "/repos/o/r/issues/7/comments"
    assert first.url.params.get("per_page") == "100"
    assert len(rec.requests) == 2


def test_list_issue_comments_skips_bad_items():
    data = [issue_comment(1), "x", None, {"id": "2"}, {"id": True}, {"id": 0}, {"user": {"login": "a"}}, issue_comment(5)]
    got = api(Recorder(js(data))).list_issue_comments("o/r", 7)
    assert [c.id for c in got] == [1, 5]


def test_list_issue_comments_stops_at_max_pages():
    rec = Recorder(
        lambda r: js(
            [issue_comment(int(r.url.params.get("page", "1")))],
            headers={"link": f'<https://api.github.com/repos/o/r/issues/7/comments?page={int(r.url.params.get("page", "1")) + 1}>; rel="next"'},
        )
    )
    got = api(rec).list_issue_comments("o/r", 7, max_pages=3)
    assert len(rec.requests) == 3
    assert [c.id for c in got] == [1, 2, 3]


def test_list_issue_comments_bad_link_and_shape():
    with pytest.raises(GitHubUnavailable):
        api(Recorder(js([], headers={"link": '<https://evil.example/x>; rel="next"'}))).list_issue_comments("o/r", 7)
    with pytest.raises(GitHubUnavailable):
        api(Recorder(js({"a": 1}))).list_issue_comments("o/r", 7)


# ---- status mapping ----

STATUS_TABLE = [
    (lambda: R(401), GitHubAuthError),
    (lambda: R(403), GitHubPermissionDenied),
    (lambda: R(403, headers={"x-ratelimit-remaining": "0"}), GitHubRateLimited),
    (lambda: R(403, headers={"retry-after": "60"}), GitHubRateLimited),
    (lambda: R(429), GitHubRateLimited),
    # Secondary rate limit without rate-limit headers: classified from the body.
    (lambda: R(403, json={"message": "You have exceeded a secondary rate limit. Please wait a few minutes before you try again."}), GitHubRateLimited),
    (lambda: R(403, json={"message": "You have triggered an abuse detection mechanism."}), GitHubRateLimited),
    (lambda: R(403, json={"message": "Resource not accessible by integration"}), GitHubPermissionDenied),
    (lambda: R(404), GitHubNotFound),
    (lambda: R(422, json={"message": "Validation Failed", "errors": [{"field": "line"}]}), GitHubRejected),
    (lambda: R(500), GitHubUnavailable),
    (lambda: R(502), GitHubUnavailable),
    (lambda: R(301, headers={"location": "https://evil.example/"}), GitHubUnavailable),
    (lambda: R(201, content=b"not json"), GitHubUnavailable),
]


def write_calls(a):
    return {
        "create_issue_comment": lambda: a.create_issue_comment("o/r", 7, "b"),
        "update_issue_comment": lambda: a.update_issue_comment("o/r", 9, "b"),
        "create_pull_review": lambda: a.create_pull_review("o/r", 7, SHA, [InlineComment("a.py", 1, "b")]),
        "create_pull_comment": lambda: a.create_pull_comment("o/r", 7, SHA, InlineComment("a.py", 1, "b")),
    }


@pytest.mark.parametrize("make,exc", STATUS_TABLE)
def test_write_status_mapping(make, exc):
    # A fresh response per request: a 403 body may be read once to classify it.
    for name, call in write_calls(api(Recorder(lambda r: make()))).items():
        with pytest.raises(exc) as ei:
            call()
        assert type(ei.value) is exc, name
        assert ei.value.__context__ is None and ei.value.__cause__ is None


def test_plain_401_is_not_permission_denied():
    with pytest.raises(GitHubAuthError) as ei:
        api(Recorder(R(401))).create_issue_comment("o/r", 7, "b")
    assert not isinstance(ei.value, GitHubPermissionDenied)


def test_403_text_says_write_permission_missing():
    with pytest.raises(GitHubPermissionDenied) as ei:
        api(Recorder(R(403))).create_issue_comment("o/r", 7, "b")
    assert "write permission missing" in str(ei.value)


class CountingStream(httpx.SyncByteStream):
    """Yields ``chunks`` and records how many bytes were handed out."""

    def __init__(self, chunks, fail_after=None, request=None):
        self.chunks = chunks
        self.sent = 0
        self.fail_after = fail_after
        self.request = request

    def __iter__(self):
        for i, c in enumerate(self.chunks):
            if self.fail_after is not None and i == self.fail_after:
                raise httpx.ReadError("cut " + TOKEN, request=self.request)
            self.sent += len(c)
            yield c


def test_secondary_rate_limit_text_matches_case_insensitively():
    resp = R(403, content=b'{"message": "API RATE LIMIT exceeded"}')
    with pytest.raises(GitHubRateLimited) as ei:
        api(Recorder(resp)).create_issue_comment("o/r", 7, "b")
    assert str(ei.value) == "GitHub rate limit hit (403)"
    assert ei.value.__context__ is None and ei.value.__cause__ is None


def test_403_body_read_is_bounded():
    # The marker sits past the first 4 KiB: not seen, so a plain permission error.
    late = R(403, content=b"x" * 5000 + b"secondary rate limit")
    with pytest.raises(GitHubPermissionDenied):
        api(Recorder(late)).create_issue_comment("o/r", 7, "b")
    stream = CountingStream([b"y" * 1024] * 64)
    huge = httpx.Response(403, stream=stream)
    with pytest.raises(GitHubPermissionDenied):
        api(Recorder(huge)).create_issue_comment("o/r", 7, "b")
    assert stream.sent <= 5 * 1024


def test_403_body_stream_error_falls_back_to_permission_denied():
    def h(r):
        return httpx.Response(403, stream=CountingStream([b"{", b"rate limit"], fail_after=1, request=r))

    with pytest.raises(GitHubPermissionDenied) as ei:
        api(Recorder(h)).create_issue_comment("o/r", 7, "b")
    assert str(ei.value) == "GitHub denied the write: write permission missing (403)"
    assert ei.value.__context__ is None and ei.value.__cause__ is None
    for e in chain(ei.value):
        assert TOKEN not in str(e) and TOKEN not in repr(e)


def test_403_exception_never_carries_the_body():
    body = b'{"message": "secondary rate limit BODY-MARKER"}'
    with pytest.raises(GitHubRateLimited) as ei:
        api(Recorder(R(403, content=body))).create_issue_comment("o/r", 7, "b")
    assert "BODY-MARKER" not in str(ei.value) and "BODY-MARKER" not in repr(ei.value.args)
    assert vars(ei.value) == {}


@pytest.mark.parametrize("url", ["https://evil.example/x", "evil.example/x", "//evil.example/x", "", None])
def test_send_refuses_non_relative_urls(url):
    rec = Recorder(js(ISSUE_COMMENT_CREATED, status=201))
    with pytest.raises(ValueError):
        api(rec)._send("POST", url, {"body": "b"})
    assert rec.requests == []


def test_422_text_is_fixed_not_the_body():
    with pytest.raises(GitHubRejected) as ei:
        api(Recorder(R(422, json={"message": "SECRET-BODY-TEXT"}))).create_issue_comment("o/r", 7, "b")
    assert "SECRET-BODY-TEXT" not in str(ei.value) and "422" in str(ei.value)


def test_read_path_unchanged_for_422():
    # The read path still maps 422 to GitHubNotFound as before.
    with pytest.raises(GitHubNotFound):
        api(Recorder(R(422))).get_pull("o/r", 7)


def test_write_body_cap():
    big = R(201, content=b'{"id": 1, "pad": "' + b"x" * 5000 + b'"}')
    with pytest.raises(GitHubUnavailable):
        api(Recorder(big), max_body_bytes=1000).create_issue_comment("o/r", 7, "b")
    lying = R(201, content=b'{"id": 1}', headers={"content-length": "999999"})
    with pytest.raises(GitHubUnavailable):
        api(Recorder(lying), max_body_bytes=1000).create_issue_comment("o/r", 7, "b")


def test_write_rejects_compressed_response():
    import gzip

    resp = R(201, content=gzip.compress(b'{"id": 1}'), headers={"content-encoding": "gzip"})
    with pytest.raises(GitHubUnavailable):
        api(Recorder(resp)).create_issue_comment("o/r", 7, "b")


# ---- token never leaks ----


def _network(r):
    raise httpx.ConnectError("boom " + TOKEN, request=r)


def _midstream(r):
    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield b"{"
            raise httpx.ReadError("cut " + TOKEN, request=r)

    return httpx.Response(201, stream=Broken())


LEAK_CASES = {
    "401": lambda r: R(401),
    "403": lambda r: R(403),
    "422": lambda r: R(422, json={"message": TOKEN}),
    "403-secondary": lambda r: R(403, json={"message": "secondary rate limit " + TOKEN}),
    "403-body": lambda r: R(403, json={"message": "denied " + TOKEN}),
    "429": lambda r: R(429),
    "404": lambda r: R(404),
    "500": lambda r: R(500, content=TOKEN.encode()),
    "redirect": lambda r: R(307, headers={"location": "https://evil.example/" + TOKEN}),
    "network": _network,
    "midstream": _midstream,
    "badjson": lambda r: R(201, content=b"nope"),
}


@pytest.mark.parametrize("case", sorted(LEAK_CASES))
def test_token_never_in_write_exceptions(case):
    a = api(Recorder(LEAK_CASES[case]))
    for name, call in write_calls(a).items():
        with pytest.raises(Exception) as ei:
            call()
        for e in chain(ei.value):
            assert TOKEN not in str(e) and TOKEN not in repr(e) and TOKEN not in repr(e.args), name
            assert getattr(e, "_request", None) is None
        if case in ("network", "midstream"):
            assert isinstance(ei.value, GitHubUnavailable)
            assert ei.value.__context__ is None and ei.value.__cause__ is None


def test_token_not_in_reprs():
    a = api(Recorder(js(ISSUE_COMMENT_CREATED)))
    assert TOKEN not in repr(a)
    c = InlineComment("a.py", 1, "b")
    assert TOKEN not in repr(c) and TOKEN not in repr(IssueComment(1, "a", "b"))


# ---- input validation: ValueError and no request ----

GOOD = InlineComment("src/a.py", 3, "body")
BAD_REPOS = ["bad repo", "a/../b", "", "x", None]
BAD_INTS = [0, -1, True, False, "1", 1.5, None]
BAD_BODIES = ["", None, 5, b"x", "a" + NUL + "b", "x" * 65537]
BAD_SHAS = ["D" * 40, "d" * 39, "d" * 41, "main", "", None, "g" * 40]
BAD_COMMENTS = [
    InlineComment("", 1, "b"),
    InlineComment("a" * 1025, 1, "b"),
    InlineComment("a" + NUL + ".py", 1, "b"),
    InlineComment("../x.py", 1, "b"),
    InlineComment("a/../b.py", 1, "b"),
    InlineComment("a/..", 1, "b"),
    InlineComment("/etc/passwd", 1, "b"),
    InlineComment(None, 1, "b"),
    InlineComment("a.py", 0, "b"),
    InlineComment("a.py", -2, "b"),
    InlineComment("a.py", True, "b"),
    InlineComment("a.py", "3", "b"),
    InlineComment("a.py", 1, ""),
    InlineComment("a.py", 1, None),
    InlineComment("a.py", 1, "x" * 65537),
    InlineComment("a.py", 1, "a" + NUL),
    ("a.py", 1, "b"),
    {"path": "a.py", "line": 1, "body": "b"},
    None,
]


def test_body_limit_boundary_is_inclusive():
    rec = Recorder(js(ISSUE_COMMENT_CREATED, status=201))
    api(rec).create_issue_comment("o/r", 7, "x" * 65536)
    assert rec.body()["body"] == "x" * 65536


def test_invalid_write_inputs_make_no_request():
    rec = Recorder(js(ISSUE_COMMENT_CREATED, status=201))
    a = api(rec)
    cases = []
    for repo in BAD_REPOS:
        cases += [
            lambda repo=repo: a.create_issue_comment(repo, 7, "b"),
            lambda repo=repo: a.update_issue_comment(repo, 7, "b"),
            lambda repo=repo: a.create_pull_review(repo, 7, SHA, [GOOD]),
            lambda repo=repo: a.create_pull_comment(repo, 7, SHA, GOOD),
            lambda repo=repo: a.list_issue_comments(repo, 7),
        ]
    for n in BAD_INTS:
        cases += [
            lambda n=n: a.create_issue_comment("o/r", n, "b"),
            lambda n=n: a.update_issue_comment("o/r", n, "b"),
            lambda n=n: a.create_pull_review("o/r", n, SHA, [GOOD]),
            lambda n=n: a.create_pull_comment("o/r", n, SHA, GOOD),
            lambda n=n: a.list_issue_comments("o/r", n),
            lambda n=n: a.list_issue_comments("o/r", 7, max_pages=n),
        ]
    for body in BAD_BODIES:
        cases += [
            lambda body=body: a.create_issue_comment("o/r", 7, body),
            lambda body=body: a.update_issue_comment("o/r", 7, body),
        ]
    for sha in BAD_SHAS:
        cases += [
            lambda sha=sha: a.create_pull_review("o/r", 7, sha, [GOOD]),
            lambda sha=sha: a.create_pull_comment("o/r", 7, sha, GOOD),
        ]
    for c in BAD_COMMENTS:
        cases += [
            lambda c=c: a.create_pull_review("o/r", 7, SHA, [GOOD, c]),
            lambda c=c: a.create_pull_comment("o/r", 7, SHA, c),
        ]
    cases += [
        lambda: a.create_pull_review("o/r", 7, SHA, None),
        lambda: a.create_pull_review("o/r", 7, SHA, "abc"),
        lambda: a.create_pull_review("o/r", 7, SHA, (GOOD,)),
    ]
    for call in cases:
        with pytest.raises(ValueError) as ei:
            call()
        assert TOKEN not in str(ei.value)
    assert rec.requests == []


def test_review_body_is_a_fixed_short_non_empty_constant():
    from app.review import github_api

    assert github_api.REVIEW_BODY == (
        "CodeGuard inline findings (automated evidence, not an approval).")
    assert 0 < len(github_api.REVIEW_BODY) <= 100
    for word in ("@", "<", "codeguard:", "LGTM", "approved"):
        assert word not in github_api.REVIEW_BODY
