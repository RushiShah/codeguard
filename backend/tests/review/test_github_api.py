import gzip
import dataclasses
import json
import json as json_mod

import httpx
import pytest

from app.ingestion.github_source import (
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
)
from app.review.github_api import GitHubApi, PullSummary

TOKEN = "ghp_SECRETTOKEN1234567890"
CRLF = chr(13) + chr(10)


def pr_json(number=7, **over):
    d = {
        "number": number,
        "title": "Add thing",
        "user": {"login": "alice"},
        "state": "open",
        "merged_at": None,
        "draft": False,
        "html_url": f"https://github.com/o/r/pull/{number}",
        "base": {"ref": "main", "sha": "b" * 40, "repo": {"full_name": "o/r"}},
        "head": {"ref": "feat", "sha": "a" * 40, "repo": {"full_name": "fork/r"}},
    }
    d.update(over)
    return d


def api(handler, **kw):
    return GitHubApi(TOKEN, transport=httpx.MockTransport(handler), **kw)


def R(status, content=b"", headers=None, json=None):
    # Built on a raw stream (not content=) so iter_raw works like on a real response.
    if json is not None:
        content = globals()["json_mod"].dumps(json).encode()
    return httpx.Response(status, headers=headers or {}, stream=httpx.ByteStream(content))


def js(data, status=200, headers=None):
    return R(status, json=data, headers=headers)


def chain(exc):
    seen, stack = [], [exc]
    while stack:
        e = stack.pop()
        if e is None or any(e is x for x in seen):
            continue
        seen.append(e)
        stack += [e.__cause__, e.__context__]
    return seen


def test_parse_fork_pr():
    a = api(lambda r: js(pr_json()))
    p = a.get_pull("o/r", 7)
    assert p == PullSummary(7, "Add thing", "alice", "open", False, "main", "feat", "fork/r",
                            "https://github.com/o/r/pull/7", "a" * 40, "b" * 40)


def test_deleted_fork_head_repo_blank():
    d = pr_json()
    d["head"]["repo"] = None
    assert api(lambda r: js(d)).get_pull("o/r", 7).head_repo == ""


def test_merged_state_and_draft():
    d = pr_json(state="closed", merged_at="2024-01-01T00:00:00Z", draft=True)
    p = api(lambda r: js(d)).get_pull("o/r", 7)
    assert p.state == "merged" and p.draft is True
    d = pr_json(state="closed")
    assert api(lambda r: js(d)).get_pull("o/r", 7).state == "closed"


def test_missing_optional_strings_blank():
    d = pr_json(title=None, user=None, html_url=None)
    p = api(lambda r: js(d)).get_pull("o/r", 7)
    assert p.title == "" and p.author == "" and p.html_url == ""


def test_list_pulls_pagination_and_auth_only_to_github():
    seen = []

    def h(r):
        seen.append(r)
        if "page=2" not in str(r.url):
            return js([pr_json(1)], headers={"link": '<https://api.github.com/repositories/1/pulls?page=2>; rel="next", <https://api.github.com/x?page=9>; rel="last"'})
        return js([pr_json(2)], headers={"etag": 'W/"zzz"'})

    page = api(h).list_open_pulls("o/r")
    assert [p.number for p in page.pulls] == [1, 2]
    assert not page.not_modified
    assert len(seen) == 2
    assert "state=open" in str(seen[0].url) and "per_page=100" in str(seen[0].url)
    for r in seen:
        assert r.url.host == "api.github.com" and r.url.scheme == "https"
        assert r.headers["authorization"] == f"Bearer {TOKEN}"
        assert r.headers["accept"] == "application/vnd.github+json"
        assert r.headers["x-github-api-version"] == "2022-11-28"


def test_etag_round_trip_and_304():
    seen = []

    def h(r):
        seen.append(r)
        if r.headers.get("if-none-match") == '"abc"':
            return R(304)
        return js([pr_json()], headers={"etag": '"abc"'})

    a = api(h)
    first = a.list_open_pulls("o/r")
    assert first.etag == '"abc"'
    assert "if-none-match" not in seen[0].headers
    second = a.list_open_pulls("o/r", etag=first.etag)
    assert second.not_modified and second.pulls == [] and second.etag == '"abc"'


@pytest.mark.parametrize(
    "link",
    [
        '<https://evil.example/x>; rel="next"',
        '<http://api.github.com/x>; rel="next"',
        '<https://api.github.com.evil.example/x>; rel="next"',
        '<https://user@api.github.com/x>; rel="next"',
        '<https://api.github.com:8443/x>; rel="next"',
        '<https://api.github.com@evil.example/x>; rel="next"',
        '<//evil.example/x>; rel="next"',
        '</relative>; rel="next"',
    ],
)
def test_bad_next_link_refused(link):
    seen = []

    def h(r):
        seen.append(r)
        return js([pr_json()], headers={"link": link})

    with pytest.raises(GitHubUnavailable):
        api(h).list_open_pulls("o/r")
    assert len(seen) == 1


def test_looping_link_is_bounded():
    n = []

    def h(r):
        n.append(1)
        return js([pr_json()], headers={"link": '<https://api.github.com/repos/o/r/pulls?page=2>; rel="next"'})

    with pytest.raises(GitHubUnavailable):
        api(h).list_open_pulls("o/r")
    assert len(n) <= 50


def file_json(path="a.py", **over):
    d = {"filename": path, "status": "modified", "additions": 2, "deletions": 1, "patch": "@@ -1 +1 @@\n-a\n+b"}
    d.update(over)
    return d


def test_files_parse_and_missing_patch():
    data = [file_json(), file_json("b.png", patch=None, status="added"),
            file_json("new.py", status="renamed", previous_filename="old.py")]
    files, trunc = api(lambda r: js(data)).list_pull_files("o/r", 7, 100)
    assert trunc is False
    assert files[0].path == "a.py" and files[0].previous_path is None and files[0].additions == 2
    assert files[1].patch is None and files[1].status == "added"
    assert files[2].previous_path == "old.py"


def test_files_truncation_and_paging_stops():
    calls = []

    def h(r):
        calls.append(r)
        page = int(r.url.params.get("page", "1"))
        data = [file_json(f"f{page}_{i}.py") for i in range(100)]
        return js(data, headers={"link": f'<https://api.github.com/repos/o/r/pulls/7/files?per_page=100&page={page + 1}>; rel="next"'})

    files, trunc = api(h).list_pull_files("o/r", 7, 150)
    assert len(files) == 150 and trunc is True
    assert len(calls) == 2
    files, trunc = api(h).list_pull_files("o/r", 7, 100)
    assert len(files) == 100 and trunc is True


def test_files_exact_fit_not_truncated():
    files, trunc = api(lambda r: js([file_json(), file_json("b.py")])).list_pull_files("o/r", 7, 2)
    assert len(files) == 2 and trunc is False


@pytest.mark.parametrize(
    "resp,exc",
    [
        (R(401), GitHubAuthError),
        (R(403), GitHubAuthError),
        (R(403, headers={"x-ratelimit-remaining": "0"}), GitHubRateLimited),
        (R(403, headers={"retry-after": "30"}), GitHubRateLimited),
        (R(429), GitHubRateLimited),
        (R(404), GitHubNotFound),
        (R(500), GitHubUnavailable),
        (R(502), GitHubUnavailable),
        (R(302, headers={"location": "https://evil.example/"}), GitHubUnavailable),
        (R(200, content=b"not json"), GitHubUnavailable),
        (R(200, json={"a": 1}), GitHubUnavailable),
        (R(200, json=[1, 2]), GitHubUnavailable),
        (R(200, content=gzip.compress(b"{}"), headers={"content-encoding": "gzip"}), GitHubUnavailable),
    ],
)
def test_status_mapping_all_endpoints(resp, exc):
    a = api(lambda r: resp)
    for call in (
        lambda: a.get_pull("o/r", 7),
        lambda: a.list_open_pulls("o/r"),
        lambda: a.list_pull_files("o/r", 7, 10),
    ):
        with pytest.raises(exc):
            call()


@pytest.mark.parametrize(
    "bad",
    [
        {"number": "7"},
        {"number": True},
        {"head": None},
        {"head": "x"},
        {"base": []},
    ],
)
def test_wrong_shape_pull(bad):
    with pytest.raises(GitHubUnavailable):
        api(lambda r: js(pr_json(**bad))).get_pull("o/r", 7)


@pytest.mark.parametrize("data", [[{"filename": 3}], [None], [{"status": "added"}], {"x": 1}])
def test_wrong_shape_files(data):
    with pytest.raises(GitHubUnavailable):
        api(lambda r: js(data)).list_pull_files("o/r", 7, 10)


def test_wrong_shape_list_item():
    with pytest.raises(GitHubUnavailable):
        api(lambda r: js([pr_json(), "x"])).list_open_pulls("o/r")


def test_body_cap():
    big = R(200, content=b"[" + b" " * 5000 + b"]")
    with pytest.raises(GitHubUnavailable):
        api(lambda r: big, max_body_bytes=1000).list_open_pulls("o/r")
    lying = R(200, content=b"[]", headers={"content-length": "999999"})
    with pytest.raises(GitHubUnavailable):
        api(lambda r: lying, max_body_bytes=1000).list_open_pulls("o/r")


def test_invalid_inputs_make_no_request():
    calls = []

    def h(r):
        calls.append(r)
        return js(pr_json())

    a = api(h)
    for bad in ("bad repo", "a/../b", "", "x"):
        with pytest.raises(ValueError):
            a.get_pull(bad, 1)
        with pytest.raises(ValueError):
            a.list_open_pulls(bad)
    for n in (0, -1, True, "1", 1.5, None):
        with pytest.raises(ValueError):
            a.get_pull("o/r", n)
        with pytest.raises(ValueError):
            a.list_pull_files("o/r", n, 10)
    for m in (0, -1, True, "1", None):
        with pytest.raises(ValueError):
            a.list_pull_files("o/r", 1, m)
    with pytest.raises(ValueError):
        a.list_open_pulls("o/r", etag="bad" + CRLF + "etag")
    with pytest.raises(ValueError):
        GitHubApi("bad token")
    assert calls == []


def _network(r):
    raise httpx.ConnectError("boom", request=r)


def _timeout(r):
    raise httpx.ReadTimeout("slow", request=r)


def _midstream(r):
    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield b"["
            raise httpx.ReadError("cut " + TOKEN, request=r)

    return httpx.Response(200, stream=Broken())


CASES = {
    "401": lambda r: R(401),
    "403": lambda r: R(403),
    "429": lambda r: R(429),
    "404": lambda r: R(404),
    "500": lambda r: R(500),
    "redirect": lambda r: R(301, headers={"location": "https://evil.example/"}),
    "network": _network,
    "timeout": _timeout,
    "midstream": _midstream,
    "badjson": lambda r: R(200, content=b"nope"),
    "badlink": lambda r: js([], headers={"link": '<https://evil.example/>; rel="next"'}),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_token_never_in_exceptions(case):
    a = api(CASES[case])
    with pytest.raises(Exception) as ei:
        a.list_open_pulls("o/r")
    for e in chain(ei.value):
        assert TOKEN not in str(e) and TOKEN not in repr(e) and TOKEN not in repr(e.args)
        assert getattr(e, "_request", None) is None
    if case in ("network", "timeout", "midstream"):
        assert isinstance(ei.value, GitHubUnavailable)
        assert ei.value.__context__ is None and ei.value.__cause__ is None


def test_token_not_in_object_reprs():
    a = api(lambda r: js([pr_json()]))
    assert TOKEN not in repr(a) and TOKEN not in str(a)
    page = a.list_open_pulls("o/r")
    assert TOKEN not in repr(page) and TOKEN not in repr(page.pulls[0])
    f = api(lambda r: js([file_json()])).list_pull_files("o/r", 7, 5)
    assert TOKEN not in repr(f)
    assert TOKEN not in json.dumps([dataclasses.asdict(p) for p in page.pulls])


def test_deeply_nested_json_is_unavailable():
    body = b"[" * 200000 + b"]" * 200000
    a = api(lambda r: R(200, content=body))
    for call in (
        lambda: a.get_pull("o/r", 7),
        lambda: a.list_open_pulls("o/r"),
        lambda: a.list_pull_files("o/r", 7, 10),
    ):
        with pytest.raises(GitHubUnavailable) as ei:
            call()
        assert ei.value.__context__ is None


def test_invalid_response_etag_dropped():
    for bad in (('"' + "a" * 300 + '"').encode(), b"caf" + bytes([233])):
        a = api(lambda r, bad=bad: R(200, content=b"[]", headers={"etag": bad}))
        page = a.list_open_pulls("o/r")
        assert page.etag is None
        a.list_open_pulls("o/r", etag=page.etag)


def test_response_etag_length_limit_matches_column():
    for n, kept in ((255, True), (256, False)):
        tag = ("W/" + "a" * (n - 2)).encode()
        a = api(lambda r, tag=tag: R(200, content=b"[]", headers={"etag": tag}))
        page = a.list_open_pulls("o/r")
        assert (page.etag == tag.decode()) is kept
        assert (page.etag is None) is (not kept)


def test_github_file_cap_marks_truncated():
    def h(r):
        page = int(r.url.params.get("page", "1"))
        data = [file_json(f"f{page}_{i}.py") for i in range(100)]
        link = {"link": f'<https://api.github.com/repos/o/r/pulls/7/files?per_page=100&page={page + 1}>; rel="next"'} if page < 30 else {}
        return js(data, headers=link)

    files, trunc = api(h).list_pull_files("o/r", 7, 5000)
    assert len(files) == 3000 and trunc is True


# ---- get_file ----
import base64 as _b64

SHA40 = "c" * 40


def file_resp(data=b"print(1)\n", **over):
    enc = _b64.encodebytes(data).decode()  # embeds newlines like GitHub
    d = {"type": "file", "encoding": "base64", "size": len(data), "content": enc}
    d.update(over)
    return d


def test_get_file_decodes_base64_with_newlines():
    data = b"x = 1\n" * 50
    assert api(lambda r: js(file_resp(data))).get_file("o/r", "a.py", SHA40, 10000) == data


def test_get_file_url_quotes_path_and_ref():
    seen = []

    def h(r):
        seen.append(r)
        return js(file_resp())

    api(h).get_file("o/r", "dir/my file#1.py", SHA40, 1000)
    u = seen[0].url
    assert u.raw_path.decode().startswith("/repos/o/r/contents/dir/my%20file%231.py?")
    assert u.params.get("ref") == SHA40
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"


def test_get_file_404_none():
    assert api(lambda r: R(404)).get_file("o/r", "a.py", SHA40, 1000) is None


def test_get_file_list_response_none():
    assert api(lambda r: js([{"name": "x"}])).get_file("o/r", "d", SHA40, 1000) is None


def test_get_file_non_file_type_none():
    assert api(lambda r: js(file_resp(type="symlink"))).get_file("o/r", "a", SHA40, 1000) is None


def test_get_file_size_over_max_none():
    assert api(lambda r: js(file_resp(b"x" * 100))).get_file("o/r", "a", SHA40, 99) is None
    assert api(lambda r: js(file_resp(b"x" * 100))).get_file("o/r", "a", SHA40, 100) == b"x" * 100


def test_get_file_lying_size_decoded_over_max_none():
    assert api(lambda r: js(file_resp(b"x" * 100, size=1))).get_file("o/r", "a", SHA40, 50) is None


@pytest.mark.parametrize("enc", ["none", "", None, "utf-8"])
def test_get_file_non_base64_none(enc):
    assert api(lambda r: js(file_resp(encoding=enc, content=""))).get_file("o/r", "a", SHA40, 1000) is None


@pytest.mark.parametrize("content", ["!!!notbase64!!!", "abc", 5, None])
def test_get_file_bad_base64_none(content):
    assert api(lambda r: js(file_resp(content=content, size=3))).get_file("o/r", "a", SHA40, 1000) is None


@pytest.mark.parametrize("size", [None, "3", True, -1])
def test_get_file_bad_size_none(size):
    assert api(lambda r: js(file_resp(size=size))).get_file("o/r", "a", SHA40, 1000) is None


def test_get_file_rate_limited_propagates():
    a = api(lambda r: R(403, headers={"x-ratelimit-remaining": "0"}))
    with pytest.raises(GitHubRateLimited) as ei:
        a.get_file("o/r", "a.py", SHA40, 1000)
    assert TOKEN not in str(ei.value) and TOKEN not in repr(ei.value)


def test_get_file_bad_inputs_make_no_request():
    calls = []

    def h(r):
        calls.append(r)
        return js(file_resp())

    a = api(h)
    for repo, path, ref, mx in [
        ("bad repo", "a.py", SHA40, 10),
        ("o/r", "a.py", "main", 10),
        ("o/r", "a.py", "C" * 40, 10),
        ("o/r", "a.py", "c" * 39, 10),
        ("o/r", "a.py", "c" * 41 , 10),
        ("o/r", "a.py", None, 10),
        ("o/r", "", SHA40, 10),
        ("o/r", "a" + chr(0) + "b", SHA40, 10),
        ("o/r", "../etc/passwd", SHA40, 10),
        ("o/r", "a/../b", SHA40, 10),
        ("o/r", "a/..", SHA40, 10),
        ("o/r", "a" * 1025, SHA40, 10),
        ("o/r", None, SHA40, 10),
        ("o/r", "a.py", SHA40, 0),
        ("o/r", "a.py", SHA40, True),
    ]:
        with pytest.raises(ValueError) as ei:
            a.get_file(repo, path, ref, mx)
        assert TOKEN not in str(ei.value)
    assert calls == []
