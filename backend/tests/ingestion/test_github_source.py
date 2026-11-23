import gzip
import io
import os
import tarfile
import tracemalloc
from types import SimpleNamespace

import httpx
import pytest

from app.ingestion import github_source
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


def make_tar(members, top=TOP):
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
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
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
    return gzip.compress(buf.getvalue())


def files(*items, top=TOP):
    return make_tar([(f"{top}/{n}", "file", d) for n, d in items], top=top)


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def ok(body):
    return client_for(lambda req: httpx.Response(200, content=body))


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
        return httpx.Response(200, content=files(("a", b"1")))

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
        return httpx.Response(200, content=files(("a", b"1")))

    fetch(client_for(handler))
    assert seen[0].url.raw_path == b"/repos/owner/repo/tarball"


def test_redirect_to_https_followed_without_token():
    seen = []

    def handler(req):
        seen.append(req)
        if req.url.host == "api.github.com":
            return httpx.Response(302, headers={"location": "https://codeload.github.com/o/r/legacy.tar.gz/x"})
        return httpx.Response(200, content=files(("a", b"1")))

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
        raise httpx.ConnectError(f"boom {TOKEN}")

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
    client = client_for(lambda req: httpx.Response(200, headers={"content-length": "999999"}, content=b"x" * 999999))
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


def _error_cases(monkeypatch):
    """Yield (name, callable) triggering every error path."""
    def err_client(exc):
        def handler(req):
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
    }


@pytest.mark.parametrize(
    "case",
    ["401", "404", "403rl", "403", "429", "5xx", "network", "timeout", "http_redirect", "traversal", "dup",
     "non_gzip", "badsha", "too_many", "too_large", "bad_repo", "bad_ref"],
)
def test_token_never_in_exception_text(case, monkeypatch):
    run = _error_cases(monkeypatch)[case]
    with pytest.raises((IngestError, ValueError)) as ei:
        run()
    assert TOKEN not in str(ei.value)
    assert TOKEN not in repr(ei.value)
    assert TOKEN not in repr(ei.value.args)


def test_token_not_in_result_repr():
    res = fetch(ok(files(("a", b"1"))))
    assert TOKEN not in repr(res)
