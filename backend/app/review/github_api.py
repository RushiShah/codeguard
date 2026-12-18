"""Minimal GitHub pull request API client: reads, plus the few writes that post a review.

Security notes: the token is only ever sent in the Authorization header of requests to
api.github.com (redirects are never followed and Link URLs are strictly validated). The
token is kept off every repr, and exceptions are raised outside any ``except`` block so
neither ``__context__`` nor ``__cause__`` can carry httpx's request (and its headers).
Exception texts are fixed strings: never a response body, header or the token.

Writes (Plan 3A) go through ``_send`` and validate every input before any request. Their
status mapping is ``_raise_for_write_status``; the read path keeps ``_raise_for_status``
unchanged. Tests can never reach a real write: ``tests/conftest.py`` replaces every write
method with a guard unless a test asks for ``real_github_writes``.
"""

import base64
import binascii
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import httpx

from app.ingestion.errors import IngestError
from app.ingestion.github_source import (
    _REPO_RE,
    _TIMEOUT,
    API_ROOT,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
    _raise_for_status,
    _rate_limited,
    _validate,
)

__all__ = [
    "ChangedFile",
    "GitHubApi",
    "GitHubAuthError",
    "GitHubNotFound",
    "GitHubPermissionDenied",
    "GitHubRateLimited",
    "GitHubRejected",
    "GitHubUnavailable",
    "InlineComment",
    "IssueComment",
    "PullSummary",
    "PullsPage",
]


class GitHubRejected(IngestError):
    """GitHub answered 422 to a write (validation: a line outside the diff, a stale commit)."""


class GitHubPermissionDenied(GitHubAuthError):
    """GitHub answered a plain (not rate-limited) 403 to a write: write permission missing."""


_PER_PAGE = 100
_MAX_PULL_PAGES = 50
_GITHUB_FILE_CAP = 3000
_LINK_ITEM_RE = re.compile(r"<([^>]*)>([^<]*)")
_ETAG_RE = re.compile(r"[\x20-\x7E]{1,255}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_MAX_PATH = 1024
_BAD_SHAPE = "unexpected response shape from GitHub"
_MAX_BODY_CHARS = 65_536
_MAX_REVIEW_COMMENTS = 50
# A review holds at most 50 comments, so one page of 100 is enough; one more is slack.
_MAX_REVIEW_COMMENT_PAGES = 2
_MAX_LOGIN = 100
# The fixed body of every inline review: GitHub requires a body for a COMMENT review.
# No untrusted text ever goes into it.
REVIEW_BODY = "CodeGuard inline findings (automated evidence, not an approval)."
# How much of a write 403's body is read to tell a secondary rate limit from a denial.
_SNIFF_BYTES = 4096


@dataclass(frozen=True)
class IssueComment:
    id: int
    user_login: str
    body: str


@dataclass(frozen=True)
class InlineComment:
    path: str
    line: int
    body: str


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


def _check_sha(value: object, name: str) -> None:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise ValueError(f"{name} must be a 40-character lowercase hex sha")


def _check_body(body: object) -> None:
    if not isinstance(body, str) or not body or len(body) > _MAX_BODY_CHARS or "\x00" in body:
        raise ValueError(f"body must be a non-empty string of at most {_MAX_BODY_CHARS} characters without NUL")


def _check_inline(comment: object) -> None:
    if not isinstance(comment, InlineComment):
        raise ValueError("comment must be an InlineComment")
    path = comment.path
    if (
        not isinstance(path, str)
        or not path
        or len(path) > _MAX_PATH
        or "\x00" in path
        or path.startswith("/")
        or ".." in path.split("/")
    ):
        raise ValueError("invalid comment path")
    _check_positive(comment.line, "line")
    _check_body(comment.body)


def _positive_id(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _secondary_rate_limited(resp: httpx.Response) -> bool:
    """True if a header-less 403 is GitHub's secondary rate limit, judged from the first
    ``_SNIFF_BYTES`` of the body. Only this boolean is kept: the bytes are never stored,
    logged or put in an exception. A stream error while reading means "not rate limited"."""
    buf = bytearray()
    try:
        for chunk in resp.iter_raw():
            buf += chunk[: _SNIFF_BYTES - len(buf)]
            if len(buf) >= _SNIFF_BYTES:
                break
    except (httpx.HTTPError, httpx.StreamError):
        return False
    head = bytes(buf).lower()
    return b"rate limit" in head or b"abuse" in head


def _raise_for_write_status(resp: httpx.Response) -> None:
    code = resp.status_code
    if 200 <= code < 300:
        return
    if code == 401:
        raise GitHubAuthError("GitHub rejected the credentials (401)")
    if code == 429 or (code == 403 and _rate_limited(resp)):
        raise GitHubRateLimited(f"GitHub rate limit hit ({code})")
    if code == 403 and _secondary_rate_limited(resp):
        raise GitHubRateLimited(f"GitHub rate limit hit ({code})")
    if code == 403:
        raise GitHubPermissionDenied("GitHub denied the write: write permission missing (403)")
    if code == 404:
        raise GitHubNotFound("pull request or comment not found (404)")
    if code == 422:
        raise GitHubRejected("GitHub rejected the write as invalid (422)")
    raise GitHubUnavailable(f"GitHub returned status {code}")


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
        self._login: str | None = None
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
        return self._request("GET", url, etag=etag)

    def _send(self, method: str, url: str, json_body: dict) -> object:
        """Send one write request with a JSON body and return the parsed JSON response.

        Same transport rules as reads (api.github.com only, no redirects, size-capped,
        identity encoding); statuses map through ``_raise_for_write_status``.
        """
        # A path relative to api.github.com only, so the token can never go to another host.
        if (
            method not in ("POST", "PATCH")
            or not isinstance(json_body, dict)
            or not isinstance(url, str)
            or not url.startswith("/")
            or url.startswith("//")
        ):
            raise ValueError("invalid write request")
        _, _, data = self._request(method, url, json_body=json_body, check=_raise_for_write_status)
        return data

    def _request(
        self,
        method: str,
        url: str,
        *,
        etag: str | None = None,
        json_body: dict | None = None,
        check: Callable[[httpx.Response], None] = _raise_for_status,
    ) -> tuple[int, httpx.Headers, object]:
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
            # json=None sends no body, exactly as before for reads.
            with self._client.stream(method, url, headers=headers, json=json_body) as resp:
                if resp.status_code == 304 and etag is not None:
                    result = (304, resp.headers, b"")
                else:
                    check(resp)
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

    # ---- Plan 3A: identity, comments and writes ----

    def get_authenticated_login(self) -> str:
        """``GET /user`` -> ``login`` of the token's owner; cached on this instance."""
        if self._login is not None:
            return self._login
        _, _, data = self._get("/user")
        login = _opt_dict(data).get("login")
        if not isinstance(login, str) or not login or len(login) > _MAX_LOGIN:
            raise GitHubUnavailable(_BAD_SHAPE)
        self._login = login
        return login

    def list_issue_comments(self, repo: str, number: int, max_pages: int = 10) -> list[IssueComment]:
        """Comments on the PR conversation, oldest first, up to ``max_pages`` pages of 100.

        Reaching ``max_pages`` stops and returns what was read (no error). Items without a
        positive integer ``id`` are skipped; a missing login or body reads as "".
        """
        _check_repo(repo)
        _check_positive(number, "number")
        _check_positive(max_pages, "max_pages")
        url: str | None = f"/repos/{repo}/issues/{number}/comments?per_page={_PER_PAGE}"
        comments: list[IssueComment] = []
        for _ in range(max_pages):
            assert url is not None
            _, headers, data = self._get(url)
            if not isinstance(data, list):
                raise GitHubUnavailable(_BAD_SHAPE)
            for item in data:
                d = _opt_dict(item)
                cid = _positive_id(d.get("id"))
                if cid is None:
                    continue
                comments.append(IssueComment(cid, _s(_opt_dict(d.get("user")).get("login")), _s(d.get("body"))))
            url = _next_link(headers.get("link"))
            if url is None:
                break
        return comments

    def create_issue_comment(self, repo: str, number: int, body: str) -> int:
        """``POST /repos/{repo}/issues/{number}/comments`` -> the new comment's id."""
        _check_repo(repo)
        _check_positive(number, "number")
        _check_body(body)
        data = self._send("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})
        cid = _positive_id(_opt_dict(data).get("id"))
        if cid is None:
            raise GitHubUnavailable(_BAD_SHAPE)
        return cid

    def update_issue_comment(self, repo: str, comment_id: int, body: str) -> None:
        """``PATCH /repos/{repo}/issues/comments/{comment_id}``."""
        _check_repo(repo)
        _check_positive(comment_id, "comment_id")
        _check_body(body)
        self._send("PATCH", f"/repos/{repo}/issues/comments/{comment_id}", {"body": body})

    def create_pull_review(
        self, repo: str, number: int, commit_id: str, comments: list[InlineComment]
    ) -> list[int]:
        """Post one ``COMMENT`` review holding 1..50 inline comments on the RIGHT side.

        ``POST /repos/{repo}/pulls/{number}/reviews`` answers with the review object, which
        does not list its comments, so the ids come from a follow-up
        ``GET /repos/{repo}/pulls/{number}/reviews/{review_id}/comments``. The ids come in
        GitHub's order, not necessarily the order of ``comments``: callers must not match
        them to the input by index.

        Ruling: once the POST succeeded the review exists, so a follow-up that fails (any
        GitHub error, bad shape, bad Link), or a review response without a usable ``id``,
        returns ``[]`` instead of raising. Callers read ``[]`` as "created, ids unknown".
        Errors of the POST itself raise as for every write.
        """
        _check_repo(repo)
        _check_positive(number, "number")
        _check_sha(commit_id, "commit_id")
        if not isinstance(comments, list) or not 1 <= len(comments) <= _MAX_REVIEW_COMMENTS:
            raise ValueError(f"comments must be a list of 1 to {_MAX_REVIEW_COMMENTS} InlineComment")
        for c in comments:
            _check_inline(c)
        payload = {
            "commit_id": commit_id,
            "event": "COMMENT",
            "body": REVIEW_BODY,
            "comments": [{"path": c.path, "line": c.line, "side": "RIGHT", "body": c.body} for c in comments],
        }
        data = self._send("POST", f"/repos/{repo}/pulls/{number}/reviews", payload)
        review_id = _positive_id(_opt_dict(data).get("id"))
        if review_id is None:
            return []
        ids: list[int] = []
        failed = False
        try:
            ids = self._review_comment_ids(repo, number, review_id)
        except IngestError:
            failed = True
        return [] if failed else ids

    def _review_comment_ids(self, repo: str, number: int, review_id: int) -> list[int]:
        url: str | None = f"/repos/{repo}/pulls/{number}/reviews/{review_id}/comments?per_page={_PER_PAGE}"
        ids: list[int] = []
        for _ in range(_MAX_REVIEW_COMMENT_PAGES):
            assert url is not None
            _, headers, data = self._get(url)
            if not isinstance(data, list):
                raise GitHubUnavailable(_BAD_SHAPE)
            for item in data:
                cid = _positive_id(_opt_dict(item).get("id"))
                if cid is not None:
                    ids.append(cid)
            url = _next_link(headers.get("link"))
            if url is None:
                break
        return ids

    def create_pull_comment(self, repo: str, number: int, commit_id: str, comment: InlineComment) -> int:
        """Single inline comment (fallback): ``POST /repos/{repo}/pulls/{number}/comments`` -> id."""
        _check_repo(repo)
        _check_positive(number, "number")
        _check_sha(commit_id, "commit_id")
        _check_inline(comment)
        payload = {
            "body": comment.body,
            "commit_id": commit_id,
            "path": comment.path,
            "line": comment.line,
            "side": "RIGHT",
        }
        data = self._send("POST", f"/repos/{repo}/pulls/{number}/comments", payload)
        cid = _positive_id(_opt_dict(data).get("id"))
        if cid is None:
            raise GitHubUnavailable(_BAD_SHAPE)
        return cid
