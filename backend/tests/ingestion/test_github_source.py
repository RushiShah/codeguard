import gzip
import io
import os
import tarfile
import tracemalloc
from types import SimpleNamespace

import httpx
import pytest

from app.ingestion import github_source
from app.ingestion.collisions import show
from app.ingestion.errors import (
    IngestError,
    InvalidArchive,
    UnsafeArchive,
    ZipTooLarge,
    ZipTooManyEntries,
)
from app.ingestion.github_source import (
    FetchResult,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
    fetch_repo,
)

TOKEN = "ghp_SECRETTOKEN1234567890"
SHA = "0123456789abcdef0123456789abcdef01234567"
TOP = f"owner-repo-{SHA[:7]}"


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    monkeypatch.setattr(
        github_source,
        "get_settings",
        lambda: SimpleNamespace(max_zip_bytes=10**7, max_zip_entries=1000),
    )


def set_limits(monkeypatch, max_bytes, max_entries=1000):
    monkeypatch.setattr(
        github_source,
        "get_settings",
        lambda: SimpleNamespace(max_zip_bytes=max_bytes, max_zip_entries=max_entries),
    )


def make_tar_raw(members, top=TOP, global_sha=None):
    """members: (name, kind, payload); kind in file/dir/sym/hard/chr/blk/fifo."""
    buf = io.BytesIO()
    kinds = {
        "dir": tarfile.DIRTYPE,
        "sym": tarfile.SYMTYPE,
        "hard": tarfile.LNKTYPE,
        "chr": tarfile.CHRTYPE,
        "blk": tarfile.BLKTYPE,
        "fifo": tarfile.FIFOTYPE,
    }
    pax = {"comment": global_sha} if global_sha else None
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT, pax_headers=pax) as tf:
        if top is not None:
            ti = tarfile.TarInfo(top)
            ti.type = tarfile.DIRTYPE
            tf.addfile(ti)
        for name, kind, payload in members:
            ti = tarfile.TarInfo(name)
            if kind == "file":
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            else:
                ti.type = kinds[kind]
                if kind in ("sym", "hard"):
                    ti.linkname = payload
                tf.addfile(ti)
    return buf.getvalue()


def make_tar(members, top=TOP, global_sha=None):
    return gzip.compress(make_tar_raw(members, top, global_sha))


def files(*items, top=TOP):
    return make_tar([(f"{top}/{n}", "file", d) for n, d in items], top=top)


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


class _Body(httpx.SyncByteStream):
    def __init__(self, body):
        self.body = body

    def __iter__(self):
        yield self.body


def resp200(body, headers=None):
    # stream= (not content=) so the response is not pre-read and iter_raw works.
    return httpx.Response(200, headers=headers or {}, stream=_Body(body))


def ok(body, headers=None):
    return client_for(lambda req: resp200(body, headers))


def status(code, headers=None):
    return client_for(lambda req: httpx.Response(code, headers=headers or {}, content=b"nope"))


def fetch(client, repo="owner/repo", ref=None):
    return fetch_repo(repo, ref, TOKEN, client=client)


def test_fetch_returns_sha_and_files():
    res = fetch(ok(files(("a.py", b"print(1)"), ("src/b.py", b"x"))))
    assert isinstance(res, FetchResult)
    sha, got, skipped = res
    assert sha == SHA[:7]
    assert {f.path: f.data for f in got} == {"a.py": b"print(1)", "src/b.py": b"x"}
    assert skipped == []


def test_request_shape_and_headers():
    seen = []

    def handler(req):
        seen.append(req)
        return resp200(files(("a", b"1")))

    fetch(client_for(handler), ref="feature/x#y")
    req = seen[0]
    assert req.url.scheme == "https"
    assert req.url.host == "api.github.com"
    assert req.url.raw_path == b"/repos/owner/repo/tarball/feature/x%23y"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert req.headers["accept"] == "application/vnd.github+json"
    assert req.headers["x-github-api-version"] == "2022-11-28"
    assert TOKEN not in str(req.url)


def test_no_ref_requests_default_branch():
    seen = []

    def handler(req):
        seen.append(req)
        return resp200(files(("a", b"1")))

    fetch(client_for(handler))
    assert seen[0].url.raw_path == b"/repos/owner/repo/tarball"


def test_redirect_to_https_followed_without_token():
    seen = []

    def handler(req):
        seen.append(req)
        if req.url.host == "api.github.com":
            return httpx.Response(302, headers={"location": "https://codeload.github.com/o/r/legacy.tar.gz/x"})
        return resp200(files(("a", b"1")))

    sha, got, _ = fetch(client_for(handler))
    assert [f.path for f in got] == ["a"]
    assert seen[1].url.host == "codeload.github.com"
    assert "authorization" not in seen[1].headers


def test_redirect_to_http_refused():
    def handler(req):
        return httpx.Response(302, headers={"location": "http://evil.example/x.tar.gz"})

    with pytest.raises(GitHubUnavailable):
        fetch(client_for(handler))


def test_redirect_loop_refused():
    def handler(req):
        return httpx.Response(302, headers={"location": "https://codeload.github.com/loop"})

    with pytest.raises(GitHubUnavailable):
        fetch(client_for(handler))


def test_401_raises_auth_error():
    with pytest.raises(GitHubAuthError):
        fetch(status(401))


def test_404_raises_not_found():
    with pytest.raises(GitHubNotFound):
        fetch(status(404))


def test_403_with_rate_limit_header_raises_rate_limited():
    with pytest.raises(GitHubRateLimited):
        fetch(status(403, {"x-ratelimit-remaining": "0"}))


def test_403_with_retry_after_raises_rate_limited():
    with pytest.raises(GitHubRateLimited):
        fetch(status(403, {"retry-after": "30"}))


def test_429_raises_rate_limited():
    with pytest.raises(GitHubRateLimited):
        fetch(status(429))


def test_403_without_rate_limit_is_auth_error():
    with pytest.raises(GitHubAuthError):
        fetch(status(403, {"x-ratelimit-remaining": "42"}))


def test_5xx_raises_unavailable():
    with pytest.raises(GitHubUnavailable):
        fetch(status(503))


def test_network_error_raises_unavailable():
    def handler(req):
        raise httpx.ConnectError(f"boom {TOKEN}", request=req)

    with pytest.raises(GitHubUnavailable):
        fetch(client_for(handler))


def test_all_are_ingest_errors():
    for cls in (GitHubAuthError, GitHubNotFound, GitHubRateLimited, GitHubUnavailable):
        assert issubclass(cls, IngestError)


def test_traversal_member_is_rejected():
    body = make_tar([(f"{TOP}/../../etc/passwd", "file", b"x")])
    with pytest.raises(UnsafeArchive):
        fetch(ok(body))


def test_absolute_member_is_rejected():
    body = make_tar([("/etc/passwd", "file", b"x")])
    with pytest.raises(UnsafeArchive):
        fetch(ok(body))


def test_symlink_hardlink_and_special_files_skipped_and_recorded():
    body = make_tar(
        [
            (f"{TOP}/real.py", "file", b"ok"),
            (f"{TOP}/link", "sym", "../../etc/passwd"),
            (f"{TOP}/hard", "hard", f"{TOP}/real.py"),
            (f"{TOP}/dev", "chr", None),
            (f"{TOP}/blk", "blk", None),
            (f"{TOP}/pipe", "fifo", None),
            (f"{TOP}/sub", "dir", None),
        ]
    )
    sha, got, skipped = fetch(ok(body))
    assert [f.path for f in got] == ["real.py"]
    by_path = {s["path"]: s["reason"] for s in skipped}
    assert by_path == {
        "link": "symlink",
        "hard": "hardlink",
        "dev": "special_file",
        "blk": "special_file",
        "pipe": "special_file",
    }


def test_duplicate_names_rejected():
    body = make_tar([(f"{TOP}/a.py", "file", b"1"), (f"{TOP}/a.py", "file", b"2")])
    with pytest.raises(UnsafeArchive):
        fetch(ok(body))


def test_case_colliding_names_rejected():
    body = make_tar([(f"{TOP}/a.py", "file", b"1"), (f"{TOP}/A.py", "file", b"2")])
    with pytest.raises(UnsafeArchive):
        fetch(ok(body))


def test_file_directory_clash_rejected():
    body = make_tar([(f"{TOP}/a", "file", b"1"), (f"{TOP}/a/b.py", "file", b"2")])
    with pytest.raises(UnsafeArchive):
        fetch(ok(body))


def test_file_at_top_level_name_rejected():
    body = make_tar([(TOP, "file", b"1")], top=None)
    with pytest.raises(UnsafeArchive):
        fetch(ok(body))


def test_multiple_top_folders_rejected():
    body = make_tar([(f"{TOP}/a", "file", b"1"), ("other-repo-abcdef1/b", "file", b"2")])
    with pytest.raises(InvalidArchive):
        fetch(ok(body))


def test_bad_sha_in_top_folder_rejected():
    for top in ("owner-repo-xyz", "norepo", "owner-repo-abc12"):
        with pytest.raises(InvalidArchive):
            fetch(ok(files(("a", b"1"), top=top)))


def test_empty_repo_returns_no_files():
    sha, got, skipped = fetch(ok(make_tar([])))
    assert sha == SHA[:7]
    assert got == [] and skipped == []


def test_empty_tar_without_members_rejected():
    with pytest.raises(InvalidArchive):
        fetch(ok(gzip.compress(b"")))


def test_non_gzip_body_rejected():
    with pytest.raises(InvalidArchive):
        fetch(ok(b"this is not gzip at all" * 100))


def test_gzip_of_non_tar_rejected():
    with pytest.raises(InvalidArchive):
        fetch(ok(gzip.compress(b"hello world, not a tarball" * 100)))


def test_truncated_gzip_rejected():
    body = files(("a.py", os.urandom(5000)))
    with pytest.raises(InvalidArchive):
        fetch(ok(body[: len(body) // 2]))


def test_gzip_bomb_stops_at_cap(monkeypatch):
    set_limits(monkeypatch, 10**6)
    body = files(("big.bin", bytes(60 * 10**6)))
    assert len(body) < 200_000  # small on the wire
    client = ok(body)
    tracemalloc.start()
    try:
        with pytest.raises(ZipTooLarge):
            fetch(client)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 10**6


def test_compressed_size_cap_on_streamed_body(monkeypatch):
    set_limits(monkeypatch, 5000)
    body = files(("r.bin", os.urandom(40_000)))
    chunk = 500
    consumed = []

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            for i in range(0, len(body), chunk):
                consumed.append(i)
                yield body[i : i + chunk]

    client = client_for(lambda req: httpx.Response(200, stream=Stream()))
    with pytest.raises(ZipTooLarge):
        fetch(client)
    assert len(consumed) < len(body) // chunk


def test_declared_content_length_over_cap_rejected_early(monkeypatch):
    set_limits(monkeypatch, 5000)
    client = client_for(lambda req: resp200(b"x" * 999999, {"content-length": "999999"}))
    with pytest.raises(ZipTooLarge):
        fetch(client)


def test_entry_count_cap(monkeypatch):
    set_limits(monkeypatch, 10**7, max_entries=5)
    body = files(*[(f"f{i}.txt", b"x") for i in range(10)])
    with pytest.raises(ZipTooManyEntries):
        fetch(ok(body))


@pytest.mark.parametrize(
    "repo",
    ["a b", "../x", "x", "a/b/c", "", "./x", "a/..", "../..", "a/.", "o/r\n", "o/r?x", "o\\r/x"],
)
def test_repo_must_match_owner_slash_name(repo):
    def handler(req):
        raise AssertionError("network must not be touched")

    with pytest.raises(ValueError):
        fetch_repo(repo, None, TOKEN, client=client_for(handler))


@pytest.mark.parametrize(
    "ref",
    ["", "a" * 256, "a b", "a..b", "-x", "a\nb", "a\x00b", "a\tb", "a" + chr(0x7F)],
)
def test_invalid_ref_rejected_before_network(ref):
    def handler(req):
        raise AssertionError("network must not be touched")

    with pytest.raises(ValueError):
        fetch_repo("o/r", ref, TOKEN, client=client_for(handler))


@pytest.mark.parametrize("token", ["", "has space", "line" + chr(10) + "break", "tab" + chr(9)])
def test_invalid_token_rejected_without_echo(token):
    with pytest.raises(ValueError) as ei:
        fetch_repo("o/r", None, token, client=ok(b""))
    assert token.strip() == "" or token not in str(ei.value)


def _midstream_handler(req):
    body = files(("a.bin", os.urandom(30_000)))

    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield body[:2000]
            err = httpx.ReadError(f"connection reset {TOKEN}")
            err._request = req
            raise err

    return httpx.Response(200, stream=Broken())


def _error_cases(monkeypatch):
    """Yield (name, callable) triggering every error path."""
    def err_client(exc):
        def handler(req):
            exc._request = req
            raise exc

        return client_for(handler)

    return {
        "401": lambda: fetch(status(401)),
        "404": lambda: fetch(status(404)),
        "403rl": lambda: fetch(status(403, {"x-ratelimit-remaining": "0"})),
        "403": lambda: fetch(status(403)),
        "429": lambda: fetch(status(429)),
        "5xx": lambda: fetch(status(500)),
        "network": lambda: fetch(err_client(httpx.ConnectError(f"boom {TOKEN}"))),
        "timeout": lambda: fetch(err_client(httpx.ReadTimeout(f"slow {TOKEN}"))),
        "http_redirect": lambda: fetch(client_for(lambda r: httpx.Response(302, headers={"location": "http://x.example/"}))),
        "traversal": lambda: fetch(ok(make_tar([(f"{TOP}/../x", "file", b"1")]))),
        "dup": lambda: fetch(ok(make_tar([(f"{TOP}/a", "file", b"1"), (f"{TOP}/a", "file", b"2")]))),
        "non_gzip": lambda: fetch(ok(b"nope" * 50)),
        "badsha": lambda: fetch(ok(files(("a", b"1"), top="zzz"))),
        "too_many": lambda: (set_limits(monkeypatch, 10**7, 2), fetch(ok(files(*[(f"f{i}", b"x") for i in range(9)]))))[1],
        "too_large": lambda: (set_limits(monkeypatch, 100), fetch(ok(files(("a", bytes(5000))))))[1],
        "bad_repo": lambda: fetch(ok(b""), repo="a b"),
        "bad_ref": lambda: fetch(ok(b""), ref="a..b"),
        "bad_redirect": lambda: fetch(client_for(lambda r: httpx.Response(302, headers={"location": "https://evil.example/x"}))),
        "many_redirects": lambda: fetch(client_for(lambda r: httpx.Response(302, headers={"location": "https://codeload.github.com/x"}))),
        "content_encoding": lambda: fetch(ok(files(("a", b"1")), {"content-encoding": "gzip"})),
        "midstream": lambda: fetch(client_for(_midstream_handler)),
    }


def _chain(exc):
    seen, stack = [], [exc]
    while stack:
        e = stack.pop()
        if e is None or any(e is x for x in seen):
            continue
        seen.append(e)
        stack += [e.__cause__, e.__context__]
    return seen


@pytest.mark.parametrize(
    "case",
    ["401", "404", "403rl", "403", "429", "5xx", "network", "timeout", "http_redirect", "traversal", "dup",
     "non_gzip", "badsha", "too_many", "too_large", "bad_repo", "bad_ref", "bad_redirect",
     "many_redirects", "content_encoding", "midstream"],
)
def test_token_never_in_exception_text(case, monkeypatch):
    run = _error_cases(monkeypatch)[case]
    with pytest.raises((IngestError, ValueError)) as ei:
        run()
    for e in _chain(ei.value):
        assert TOKEN not in str(e)
        assert TOKEN not in repr(e)
        assert TOKEN not in repr(e.args)
        req = getattr(e, "_request", None)
        if req is not None:
            assert TOKEN not in repr(dict(req.headers))


@pytest.mark.parametrize("case", ["network", "timeout", "midstream"])
def test_network_errors_leave_no_context(case, monkeypatch):
    with pytest.raises(GitHubUnavailable) as ei:
        _error_cases(monkeypatch)[case]()
    assert ei.value.__context__ is None and ei.value.__cause__ is None


def test_token_not_in_result_repr():
    res = fetch(ok(files(("a", b"1"))))
    assert TOKEN not in repr(res)


# ---- fix round 1 -----------------------------------------------------------

BS = chr(92)


def _peak(fn):
    tracemalloc.start()
    try:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            err = exc
        else:
            err = None
        return err, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("encoding", ["gzip", "gzip, gzip", "deflate", "br"])
def test_content_encoding_rejected_without_decoding(encoding, monkeypatch):
    set_limits(monkeypatch, 10**9)
    inner = gzip.compress(bytes(100 * 10**6))
    body = gzip.compress(inner) if "," in encoding else inner
    assert len(body) < 400_000
    client = ok(body, {"content-encoding": encoding})
    err, peak = _peak(lambda: fetch(client))
    assert isinstance(err, GitHubUnavailable)
    assert peak < 3 * 10**6


def test_identity_content_encoding_is_fine():
    assert fetch(ok(files(("a", b"1")), {"content-encoding": "identity"})).files[0].path == "a"


def test_many_tiny_files_do_not_preallocate_the_cap(monkeypatch):
    set_limits(monkeypatch, 200 * 1024 * 1024, 5000)
    body = files(*[(f"f{i}.txt", b"x") for i in range(300)])
    client = ok(body)
    err, peak = _peak(lambda: fetch(client))
    assert err is None
    assert peak < 4 * 10**6


@pytest.mark.parametrize(
    "name",
    ["aux.py", "con.txt", "a:b", "x/trailing.", "x/trailing ", "dir" + BS + "f.py", "q?.py", "NUL"],
)
def test_unportable_names_skipped_not_fatal(name):
    body = make_tar([(f"{TOP}/{name}", "file", b"1"), (f"{TOP}/ok.py", "file", b"2")])
    res = fetch(ok(body))
    assert [f.path for f in res.files] == ["ok.py"]
    assert res.skipped == [{"path": name, "reason": "unsupported_name"}]


def test_unportable_names_are_not_registered_for_collisions():
    body = make_tar([(f"{TOP}/aux", "file", b"1"), (f"{TOP}/aux/b.py", "file", b"2")])
    res = fetch(ok(body))
    assert [f.path for f in res.files] == []
    assert len(res.skipped) == 2


def test_traversal_still_fatal_even_with_unportable_part():
    for name in (f"{TOP}/aux/../x", f"{TOP}/../x", f"{TOP}/a/./b", f"{TOP}//b"):
        with pytest.raises(UnsafeArchive):
            fetch(ok(make_tar([(name, "file", b"1")])))


def test_unportable_top_folder_is_fatal():
    with pytest.raises(UnsafeArchive):
        fetch(ok(files(("a", b"1"), top="ow:ner-repo-0123456")))


def _redirect_client(target, seen):
    def handler(req):
        seen.append(req)
        if len(seen) == 1:
            return httpx.Response(302, headers={"location": target})
        return resp200(files(("a", b"1")))

    return client_for(handler)


def test_redirect_to_other_port_followed_without_token():
    seen = []
    fetch(_redirect_client("https://api.github.com:8443/x", seen))
    assert len(seen) == 2 and "authorization" not in seen[1].headers


def test_redirect_to_same_origin_keeps_token():
    seen = []
    fetch(_redirect_client("https://api.github.com/other", seen))
    assert seen[1].headers["authorization"] == f"Bearer {TOKEN}"


def test_redirect_to_github_subdomain_allowed():
    seen = []
    fetch(_redirect_client("https://codeload.github.com/x", seen))
    assert len(seen) == 2


@pytest.mark.parametrize(
    "target",
    [
        "http://api.github.com/x",
        "https://evil.example/x",
        "https://evilgithub.com/x",
        "https://github.com.evil.example/x",
        "https://user:pw@codeload.github.com/x",
    ],
)
def test_redirect_to_disallowed_target_refused(target):
    seen = []
    with pytest.raises(GitHubUnavailable):
        fetch(_redirect_client(target, seen))
    assert len(seen) == 1


def _three_files_raw():
    return make_tar_raw([(f"{TOP}/{n}", "file", b"x") for n in "abc"])


def test_corrupt_mid_archive_header_is_not_silent_partial():
    raw = bytearray(_three_files_raw())
    raw[raw.find(f"{TOP}/b".encode()) + 148] ^= 0x55
    with pytest.raises(InvalidArchive):
        fetch(ok(gzip.compress(bytes(raw))))


def test_truncated_gzip_after_tar_end_rejected():
    with pytest.raises(InvalidArchive):
        fetch(ok(gzip.compress(_three_files_raw())[:-8]))


def test_bad_gzip_crc_rejected():
    gz = bytearray(gzip.compress(_three_files_raw()))
    gz[-8] ^= 0xFF
    with pytest.raises(InvalidArchive):
        fetch(ok(bytes(gz)))


def test_trailing_garbage_after_tar_end_rejected():
    with pytest.raises(InvalidArchive):
        fetch(ok(gzip.compress(_three_files_raw() + b"X" * 600)))


def test_trailing_garbage_after_gzip_member_rejected():
    with pytest.raises(InvalidArchive):
        fetch(ok(gzip.compress(_three_files_raw()) + b"GARBAGE" * 50))


def test_trailing_nuls_are_accepted():
    res = fetch(ok(gzip.compress(_three_files_raw() + bytes(50_000))))
    assert [f.path for f in res.files] == ["a", "b", "c"]


FULL = "fedcba9876543210fedcba9876543210fedcba98"


def test_sha_prefers_pax_global_comment():
    res = fetch(ok(make_tar([(f"{TOP}/a", "file", b"1")], global_sha=FULL)))
    assert res.commit_sha == FULL


def test_sha_falls_back_to_folder_when_comment_not_full_sha():
    for bad in ("abc", "z" * 40, FULL + "0"):
        res = fetch(ok(make_tar([(f"{TOP}/a", "file", b"1")], global_sha=bad)))
        assert res.commit_sha == SHA[:7]


def test_drain_fails_closed_if_tarfile_internals_change(monkeypatch):
    orig_next = tarfile.TarFile.next

    def nxt(self):
        member = orig_next(self)
        if member is None:  # tar iteration over: simulate the read-ahead attribute being gone
            self.fileobj.__dict__.pop("buf", None)
        return member

    monkeypatch.setattr(tarfile.TarFile, "next", nxt)
    with pytest.raises(InvalidArchive, match="unsupported tarfile internals"):
        fetch(ok(files(("a", b"1"))))


def test_400_char_path_fetched():
    path = "/".join(["d" * 100] * 3 + ["f" * 96])
    sha, got, skipped = fetch(ok(files((path, b"deep"))))
    assert [f.path for f in got] == [path] and skipped == []


def test_1025_char_path_rejected():
    path = "/".join(["d" * 200] * 5 + ["e" * 20])
    assert len(path) == 1025
    with pytest.raises(UnsafeArchive):
        fetch(ok(files((path, b"x"))))
