"""Minimal read-only GitHub pull request API client.

Security notes: the token is only ever sent in the Authorization header of requests to
api.github.com (redirects are never followed and Link URLs are strictly validated). The
token is kept off every repr, and exceptions are raised outside any ``except`` block so
neither ``__context__`` nor ``__cause__`` can carry httpx's request (and its headers).
"""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import httpx

from app.ingestion.github_source import (
    _REPO_RE,
    _TIMEOUT,
    API_ROOT,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
    _raise_for_status,
    _validate,
)

__all__ = [
    "ChangedFile",
    "GitHubApi",
    "GitHubAuthError",
    "GitHubNotFound",
    "GitHubRateLimited",
    "GitHubUnavailable",
    "PullSummary",
    "PullsPage",
]

_PER_PAGE = 100
_MAX_PULL_PAGES = 50
_GITHUB_FILE_CAP = 3000
_LINK_ITEM_RE = re.compile(r"<([^>]*)>([^<]*)")
_ETAG_RE = re.compile(r"[\x20-\x7E]{1,255}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_MAX_PATH = 1024
_BAD_SHAPE = "unexpected response shape from GitHub"


@dataclass
class PullSummary:
    number: int
    title: str
    author: str
    state: str
    draft: bool
    base_ref: str
    head_ref: str
    head_repo: str
    html_url: str
    head_sha: str
    base_sha: str


@dataclass
class ChangedFile:
    path: str
    previous_path: str | None
    status: str
    additions: int
    deletions: int
    patch: str | None


@dataclass
class PullsPage:
    not_modified: bool
    pulls: list[PullSummary]
    etag: str | None


def _s(value: object) -> str:
    return value if isinstance(value, str) else ""


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _dict(value: object) -> dict:
    if not isinstance(value, dict):
        raise GitHubUnavailable(_BAD_SHAPE)
    return value


def _opt_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _parse_pull(data: object) -> PullSummary:
    d = _dict(data)
    number = d.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise GitHubUnavailable(_BAD_SHAPE)
    head = _dict(d.get("head"))
    base = _dict(d.get("base"))
    state = _s(d.get("state"))
    if state == "closed" and d.get("merged_at"):
        state = "merged"
    return PullSummary(
        number=number,
        title=_s(d.get("title")),
        author=_s(_opt_dict(d.get("user")).get("login")),
        state=state,
        draft=d.get("draft") is True,
        base_ref=_s(base.get("ref")),
        head_ref=_s(head.get("ref")),
        head_repo=_s(_opt_dict(head.get("repo")).get("full_name")),
        html_url=_s(d.get("html_url")),
        head_sha=_s(head.get("sha")),
        base_sha=_s(base.get("sha")),
    )


def _parse_file(data: object) -> ChangedFile:
    d = _dict(data)
    path = d.get("filename")
    if not isinstance(path, str) or not path:
        raise GitHubUnavailable(_BAD_SHAPE)
    prev = d.get("previous_filename")
    patch = d.get("patch")
    return ChangedFile(
        path=path,
        previous_path=prev if isinstance(prev, str) and prev else None,
        status=_s(d.get("status")),
        additions=_int(d.get("additions")),
        deletions=_int(d.get("deletions")),
        patch=patch if isinstance(patch, str) else None,
    )


def _next_link(header: str | None) -> str | None:
    """Return the validated rel="next" URL, None if absent; refuse anything off api.github.com."""
    if not header:
        return None
    for url, params in _LINK_ITEM_RE.findall(header):
        rels = [p.strip().lower() for p in params.strip().rstrip(",").split(";")]
        if 'rel="next"' not in rels and "rel=next" not in rels:
            continue
        try:
            parts = urlsplit(url.strip())
            ok = (
                parts.scheme == "https"
                and parts.netloc.lower() == "api.github.com"
                and parts.hostname == "api.github.com"
                and parts.username is None
                and parts.port in (None, 443)
            )
        except ValueError:
            ok = False
        if not ok:
            raise GitHubUnavailable("refusing pagination link to an unexpected target")
        return url.strip()
    return None


def _check_repo(repo: str) -> None:
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo) or any(p in (".", "..") for p in repo.split("/")):
        raise ValueError("repo must look like 'owner/name'")


def _check_positive(value: object, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


class GitHubApi:
    def __init__(
        self,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        max_body_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        _validate("o/r", None, token)
        _check_positive(max_body_bytes, "max_body_bytes")
        self._token = token
        self._max = max_body_bytes
        self._client = httpx.Client(
            base_url=API_ROOT,
            follow_redirects=False,
            timeout=_TIMEOUT,
            transport=transport,
        )

    def __repr__(self) -> str:
        return "GitHubApi()"

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "GitHubApi":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _get(self, url: str, etag: str | None = None) -> tuple[int, httpx.Headers, object]:
        # The request URL is always api.github.com (base_url or a validated Link), so the
        # Authorization header is only ever sent there.
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Accept-Encoding": "identity",
        }
        if etag is not None:
            headers["If-None-Match"] = etag
        failure: str | None = None
        result: tuple[int, httpx.Headers, bytes] | None = None
        try:
            with self._client.stream("GET", url, headers=headers) as resp:
                if resp.status_code == 304 and etag is not None:
                    result = (304, resp.headers, b"")
                else:
                    _raise_for_status(resp)
                    if resp.headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
                        raise GitHubUnavailable("unsupported content-encoding from GitHub")
                    declared = resp.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > self._max:
                        raise GitHubUnavailable("GitHub response too large")
                    buf = bytearray()
                    for chunk in resp.iter_raw():
                        buf += chunk
                        if len(buf) > self._max:
                            raise GitHubUnavailable("GitHub response too large")
                    result = (resp.status_code, resp.headers, bytes(buf))
        except (httpx.HTTPError, httpx.StreamError, httpx.InvalidURL) as exc:
            failure = type(exc).__name__
        if result is None:
            raise GitHubUnavailable(f"network error talking to GitHub: {failure}")
        status, resp_headers, body = result
        if status == 304:
            return status, resp_headers, None
        parsed: object = None
        bad = False
        try:
            parsed = json.loads(body)
        except (ValueError, RecursionError):
            bad = True
        if bad:
            raise GitHubUnavailable("GitHub returned invalid JSON")
        return status, resp_headers, parsed

    def list_open_pulls(self, repo: str, etag: str | None = None) -> PullsPage:
        _check_repo(repo)
        if etag is not None and (not isinstance(etag, str) or not _ETAG_RE.fullmatch(etag)):
            raise ValueError("invalid etag")
        url: str | None = f"/repos/{repo}/pulls?state=open&per_page={_PER_PAGE}"
        pulls: list[PullSummary] = []
        first_etag: str | None = None
        for page in range(_MAX_PULL_PAGES):
            assert url is not None
            status, headers, data = self._get(url, etag if page == 0 else None)
            if status == 304:
                return PullsPage(True, [], etag)
            if page == 0:
                raw_etag = headers.get("etag")
                first_etag = raw_etag if raw_etag and _ETAG_RE.fullmatch(raw_etag) else None
            if not isinstance(data, list):
                raise GitHubUnavailable(_BAD_SHAPE)
            pulls.extend(_parse_pull(item) for item in data)
            url = _next_link(headers.get("link"))
            if url is None:
                return PullsPage(False, pulls, first_etag)
        raise GitHubUnavailable("too many pages of pull requests")

    def get_pull(self, repo: str, number: int) -> PullSummary:
        _check_repo(repo)
        _check_positive(number, "number")
        _, _, data = self._get(f"/repos/{repo}/pulls/{number}")
        return _parse_pull(data)

    def list_pull_files(self, repo: str, number: int, max_files: int) -> tuple[list[ChangedFile], bool]:
        _check_repo(repo)
        _check_positive(number, "number")
        _check_positive(max_files, "max_files")
        max_pages = min(max_files, _GITHUB_FILE_CAP) // _PER_PAGE + 2
        url: str | None = f"/repos/{repo}/pulls/{number}/files?per_page={_PER_PAGE}"
        files: list[ChangedFile] = []
        for _ in range(max_pages):
            assert url is not None
            _, headers, data = self._get(url)
            if not isinstance(data, list):
                raise GitHubUnavailable(_BAD_SHAPE)
            files.extend(_parse_file(item) for item in data)
            url = _next_link(headers.get("link"))
            if len(files) >= max_files:
                truncated = len(files) > max_files or url is not None or len(files) >= _GITHUB_FILE_CAP
                return files[:max_files], truncated
            if url is None:
                # GitHub silently stops at its cap with no next link.
                return files, len(files) >= _GITHUB_FILE_CAP
        raise GitHubUnavailable("too many pages of changed files")

    def get_file(self, repo: str, path: str, ref: str, max_bytes: int) -> bytes | None:
        _check_repo(repo)
        _check_positive(max_bytes, "max_bytes")
        if not isinstance(ref, str) or not _SHA_RE.fullmatch(ref):
            raise ValueError("ref must be a 40-character lowercase hex sha")
        if (
            not isinstance(path, str)
            or not path
            or len(path) > _MAX_PATH
            or "\x00" in path
            or ".." in path.split("/")
        ):
            raise ValueError("invalid path")
        try:
            _, _, data = self._get(f"/repos/{repo}/contents/{quote(path, safe='/')}?ref={ref}")
        except GitHubNotFound:
            return None
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        size = data.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > max_bytes:
            return None
        content = data.get("content")
        if data.get("encoding") != "base64" or not isinstance(content, str):
            return None
        try:
            raw = base64.b64decode("".join(content.split()), validate=True)
        except (binascii.Error, ValueError):
            return None
        if len(raw) > max_bytes:
            return None
        return raw
