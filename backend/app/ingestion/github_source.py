import re
import tarfile
import zlib
from collections.abc import Iterator
from typing import NamedTuple
from urllib.parse import quote

import httpx

from app.config import get_settings
from app.ingestion.collisions import PathRegistry, show
from app.ingestion.errors import (
    IngestError,
    InvalidArchive,
    UnsafeArchive,
    ZipTooLarge,
    ZipTooManyEntries,
)
from app.ingestion.paths import safe_path
from app.ingestion.types import RawFile

__all__ = [
    "FetchResult",
    "GitHubAuthError",
    "GitHubNotFound",
    "GitHubRateLimited",
    "GitHubUnavailable",
    "fetch_repo",
]

API_ROOT = "https://api.github.com"
_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0)
_MAX_REDIRECTS = 5
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")
_MAX_REF_LEN = 255


class GitHubAuthError(IngestError):
    pass


class GitHubNotFound(IngestError):
    pass


class GitHubRateLimited(IngestError):
    pass


class GitHubUnavailable(IngestError):
    pass


class FetchResult(NamedTuple):
    commit_sha: str
    files: list[RawFile]
    skipped: list[dict]


def _validate(repo: str, ref: str | None, token: str) -> None:
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo) or any(p in (".", "..") for p in repo.split("/")):
        raise ValueError("repo must look like 'owner/name'")
    if ref is not None:
        if (
            not isinstance(ref, str)
            or not 0 < len(ref) <= _MAX_REF_LEN
            or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in ref)
            or ".." in ref
            or ref.startswith("-")
        ):
            raise ValueError("invalid ref")
    if not isinstance(token, str) or not token or any(not 0x21 <= ord(c) <= 0x7E for c in token):
        raise ValueError("invalid token format")


class _GzipReader:
    """File-like over a stream of gzip chunks with hard compressed and decompressed caps.

    Decompression is bounded per read (max_length), so a gzip bomb is stopped at the cap
    instead of being inflated in memory.
    """

    def __init__(self, chunks: Iterator[bytes], max_bytes: int) -> None:
        self._it = chunks
        self._max = max_bytes
        self._compressed = 0
        self._decompressed = 0
        self._d = zlib.decompressobj(31)
        self._in = b""
        self._started = False

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = 1 << 16
        if n == 0:
            return b""
        while True:
            if self._in:
                if self._d.eof:
                    self._d = zlib.decompressobj(31)  # concatenated gzip member
                try:
                    out = self._d.decompress(self._in, n)
                except zlib.error:
                    raise InvalidArchive("invalid gzip stream") from None
                self._in = self._d.unused_data if self._d.eof else self._d.unconsumed_tail
                if out:
                    self._decompressed += len(out)
                    if self._decompressed > self._max:
                        raise ZipTooLarge(f"archive exceeds {self._max} bytes when decompressed")
                    return out
                continue
            chunk = next(self._it, None)
            if chunk is None:
                if self._started and not self._d.eof:
                    raise InvalidArchive("truncated gzip stream")
                return b""
            self._started = True
            self._compressed += len(chunk)
            if self._compressed > self._max:
                raise ZipTooLarge(f"download exceeds {self._max} bytes")
            self._in = chunk


def _rate_limited(resp: httpx.Response) -> bool:
    return resp.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in resp.headers


def _raise_for_status(resp: httpx.Response) -> None:
    code = resp.status_code
    if 200 <= code < 300:
        return
    if code == 401:
        raise GitHubAuthError("GitHub rejected the credentials (401)")
    if code == 429 or (code == 403 and _rate_limited(resp)):
        raise GitHubRateLimited(f"GitHub rate limit hit ({code})")
    if code == 403:
        raise GitHubAuthError("GitHub denied access (403)")
    if code in (404, 422):
        raise GitHubNotFound(f"repository or ref not found ({code})")
    raise GitHubUnavailable(f"GitHub returned status {code}")


def _extract(chunks: Iterator[bytes], max_bytes: int, max_entries: int) -> FetchResult:
    reader = _GzipReader(chunks, max_bytes)
    files: list[RawFile] = []
    skipped: list[dict] = []
    registry = PathRegistry()
    top_name: str | None = None
    count = 0
    remaining = max_bytes
    try:
        with tarfile.open(fileobj=reader, mode="r|") as tf:  # type: ignore[call-overload]
            for m in tf:
                count += 1
                if count > max_entries:
                    raise ZipTooManyEntries(f"archive has more than {max_entries} entries")
                is_dir = m.isdir()
                path = safe_path(m.name.rstrip("/") if is_dir else m.name)
                if path is None:
                    raise UnsafeArchive(f"unsafe entry name: {show(m.name)}")
                top, _, rest = path.partition("/")
                if top_name is None:
                    top_name = top
                elif top != top_name:
                    raise InvalidArchive("archive has more than one top-level folder")
                if not rest:
                    if not is_dir:
                        raise UnsafeArchive(f"entry has no path below the top folder: {show(m.name)}")
                    continue
                registry.add(rest, is_dir)
                if is_dir:
                    continue
                if m.issym():
                    skipped.append({"path": rest, "reason": "symlink"})
                elif m.islnk():
                    skipped.append({"path": rest, "reason": "hardlink"})
                elif m.issparse() or not m.isreg():
                    skipped.append({"path": rest, "reason": "special_file"})
                else:
                    fh = tf.extractfile(m)
                    if fh is None:  # pragma: no cover - isreg guarantees a file object
                        raise InvalidArchive("unreadable tar member")
                    # Never trust m.size: cap on bytes actually read.
                    data = fh.read(remaining + 1)
                    if len(data) > remaining:
                        raise ZipTooLarge(f"archive exceeds {max_bytes} bytes when extracted")
                    remaining -= len(data)
                    files.append(RawFile(path=rest, data=data))
    except IngestError:
        raise
    except (tarfile.TarError, EOFError, OSError, ValueError, zlib.error) as exc:
        raise InvalidArchive(f"invalid tar archive: {type(exc).__name__}") from None
    registry.check()
    if top_name is None:
        raise InvalidArchive("archive is empty")
    sha = top_name.rsplit("-", 1)[-1]
    if "-" not in top_name or not _SHA_RE.fullmatch(sha):
        raise InvalidArchive(f"cannot read commit sha from top folder: {show(top_name)}")
    return FetchResult(sha.lower(), files, skipped)


def _download(client: httpx.Client, url: str, token: str, max_bytes: int, max_entries: int) -> FetchResult:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Accept-Encoding": "identity",
    }
    for _ in range(_MAX_REDIRECTS + 1):
        with client.stream("GET", url, headers=headers, timeout=_TIMEOUT, follow_redirects=False) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise GitHubUnavailable("redirect without location")
                nxt = httpx.URL(url).join(location)
                if nxt.scheme != "https":
                    raise GitHubUnavailable("refusing non-https redirect")
                if nxt.host != httpx.URL(url).host:
                    headers = {k: v for k, v in headers.items() if k != "Authorization"}
                url = str(nxt)
                continue
            _raise_for_status(resp)
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise ZipTooLarge(f"download exceeds {max_bytes} bytes")
            return _extract(resp.iter_bytes(), max_bytes, max_entries)
    raise GitHubUnavailable("too many redirects")


def fetch_repo(repo: str, ref: str | None, token: str, client: httpx.Client | None = None) -> FetchResult:
    """Download a GitHub repo tarball and return (commit_sha, files, skipped).

    The token is sent only in the Authorization header (and dropped on cross-host redirects).
    """
    _validate(repo, ref, token)
    settings = get_settings()
    url = f"{API_ROOT}/repos/{repo}/tarball"
    if ref is not None:
        url += "/" + quote(ref, safe="/")
    owned = client is None
    http = client or httpx.Client()
    try:
        return _download(http, url, token, settings.max_zip_bytes, settings.max_zip_entries)
    except (httpx.HTTPError, httpx.StreamError, httpx.InvalidURL) as exc:
        raise GitHubUnavailable(f"network error talking to GitHub: {type(exc).__name__}") from None
    finally:
        if owned:
            http.close()
