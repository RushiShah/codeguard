"""End-to-end PR intake: API -> poll -> worker (fake GitHub) -> API, for a fork PR.

The fake GitHub is an httpx.MockTransport behind the real GitHubApi. The tarball fetch is
replaced by an in-memory fetcher (the real fetch_repo would redirect to codeload, a second
host, which the fake would only have to emulate); it receives the base repo and head SHA.
"""
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.auth import create_token
from app.config import Settings, get_settings
from app.db import Base, get_session
from app.ingestion.github_source import FetchResult
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.main import app
from app.models import Job
from app.review.github_api import GitHubApi
from app.worker import _configure_logging, run_one, schedule_polls

TOKEN = "ghp_E2ESECRET" + "Zy9X8w7V" * 4
SHA1 = "1" * 40
SHA2 = "2" * 40
BASE = "9" * 40
NL = chr(10)
REPO = "octo/repo"
FILES = {
    "requirements.txt": b"fastapi" + NL.encode(),
    "app/main.py": NL.join(["a", "b", "c", "d", ""]).encode(),
    "lib/new.py": NL.join(["x", "z", ""]).encode(),
    "docs/big.md": NL.join(["p", "q", "r", ""]).encode(),
}
CHANGED = [
    {
        "filename": "app/main.py", "status": "modified", "additions": 2, "deletions": 0,
        "patch": NL.join(["@@ -1,2 +1,4 @@", " a", "+b", "+c", " d"]),
    },
    {
        "filename": "lib/new.py", "previous_filename": "lib/old.py", "status": "renamed",
        "additions": 1, "deletions": 1,
        "patch": NL.join(["@@ -1,2 +1,2 @@", " x", "-y", "+z"]),
    },
    {"filename": "docs/big.md", "status": "added", "additions": 3, "deletions": 0},
]


def R(status, data=None, headers=None):
    # Raw stream (not json=) so iter_raw works like on a real response.
    body = json.dumps(data).encode() if data is not None else b""
    return httpx.Response(status, headers=headers or {}, stream=httpx.ByteStream(body))


class FakeGitHub:
    def __init__(self):
        self.sha = SHA1
        self.hosts: list[str] = []
        self.calls: list[tuple[str, int]] = []

    @property
    def etag(self):
        return '"etag-' + self.sha[:4] + '"'

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.hosts.append(request.url.host)
        assert request.headers["authorization"] == "Bearer " + TOKEN
        path = request.url.path
        if path == f"/repos/{REPO}/pulls":
            if request.headers.get("if-none-match") == self.etag:
                self.calls.append(("pulls", 304))
                return R(304, headers={"etag": self.etag})
            self.calls.append(("pulls", 200))
            pull = {
                "number": 5, "title": "Fix things", "user": {"login": "forker"},
                "state": "open", "draft": False, "merged_at": None,
                "html_url": f"https://github.com/{REPO}/pull/5",
                "base": {"ref": "main", "sha": BASE},
                "head": {
                    "ref": "feature", "sha": self.sha,
                    "repo": {"full_name": "forker/repo-fork"},
                },
            }
            return R(200, [pull], {"etag": self.etag})
        if path == f"/repos/{REPO}/pulls/5":
            self.calls.append(("pull", 200))
            return R(200, {
                "number": 5, "title": "Fix things", "user": {"login": "forker"},
                "state": "open", "draft": False, "merged_at": None,
                "html_url": f"https://github.com/{REPO}/pull/5",
                "base": {"ref": "main", "sha": BASE},
                "head": {
                    "ref": "feature", "sha": self.sha,
                    "repo": {"full_name": "forker/repo-fork"},
                },
            })
        if path == f"/repos/{REPO}/pulls/5/files":
            return R(200, CHANGED)
        return R(404, {"message": "Not Found"})


@pytest.fixture
def sf(engine):
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    with engine.begin() as c:
        for t in reversed(Base.metadata.sorted_tables):
            c.execute(t.delete())


@pytest.fixture
def env(sf, tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "jwt_secret", secrets.token_hex(32))
    monkeypatch.setattr(s, "github_token", TOKEN)

    def _override():
        with sf() as session:
            yield session

    app.dependency_overrides[get_session] = _override
    fake = FakeGitHub()
    store = LocalSnapshotStore(tmp_path / "snaps")
    fetched: list[tuple[str, str]] = []

    def fetcher(repo, ref, token):
        fetched.append((repo, ref))
        return FetchResult(ref, [RawFile(p, d) for p, d in FILES.items()], [])

    def make_api(token):
        return GitHubApi(token, transport=httpx.MockTransport(fake))

    def drain():
        with sf() as session:
            schedule_polls(session)
            session.commit()
        n = 0
        # Claim a minute ahead so the review_revision job (due 20 s after ingest) runs too.
        now = datetime.now(timezone.utc) + timedelta(seconds=60)
        while run_one(sf, store, make_api, fetcher, now=now,
                      settings=Settings(github_token=TOKEN)):
            n += 1
            assert n < 20

    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {create_token()}"
        yield client, fake, drain, fetched, sf
    app.dependency_overrides.clear()


def _new_project(client):
    r = client.post("/projects", json={"name": "demo", "source_type": "github", "github_repo": REPO})
    assert r.status_code == 201
    pid = r.json()["id"]
    r = client.patch(f"/projects/{pid}", json={"review_enabled": True})
    assert r.status_code == 200 and r.json()["review_enabled"] is True
    return pid


def test_e2e_fork_pr_flow(env, caplog):
    client, fake, drain, fetched, sf = env
    bodies: list[str] = []

    def get(url):
        r = client.get(url)
        assert r.status_code == 200
        bodies.append(r.text)
        return r.json()

    caplog.set_level(logging.DEBUG)
    saved = {n: logging.getLogger(n).level for n in ("httpx", "httpcore")}
    _configure_logging()
    try:
        pid = _new_project(client)
        r = client.post(f"/projects/{pid}/poll")
        assert r.status_code == 202 and r.json() == {"queued": True}
        bodies.append(r.text)
        drain()

        pulls = get(f"/projects/{pid}/pulls")
        assert len(pulls) == 1
        pull = pulls[0]
        assert pull["number"] == 5 and pull["head_repo"] == "forker/repo-fork"
        assert pull["latest_head_sha"] == SHA1 and pull["latest_revision_status"] == "ready"
        detail = get(f"/pulls/{pull['id']}")
        assert [r["head_sha"] for r in detail["revisions"]] == [SHA1]
        rev1 = detail["revisions"][0]
        assert rev1["status"] == "ready" and rev1["files_total"] == 3
        assert rev1["base_sha"] == BASE and rev1["error"] is None
        assert fetched == [(REPO, SHA1)]

        snap = get(f"/snapshots/{rev1['snapshot_id']}")
        assert snap["status"] == "ready" and snap["file_count"] == 4
        assert snap["stack"]["ecosystems"] == ["python"]
        assert snap["stack"]["frameworks"] == ["fastapi"]

        files = {f["path"]: f for f in get(f"/revisions/{rev1['id']}/files")}
        assert set(files) == {"app/main.py", "lib/new.py", "docs/big.md"}
        assert files["app/main.py"]["changed_ranges"] == [[2, 3]]
        assert files["app/main.py"]["patch_available"] is True
        assert files["lib/new.py"]["previous_path"] == "lib/old.py"
        assert files["lib/new.py"]["status"] == "renamed"
        assert files["lib/new.py"]["changed_ranges"] == [[2, 2]]
        assert files["docs/big.md"]["patch_available"] is False
        assert files["docs/big.md"]["changed_ranges"] == [[1, 3]]
        assert files["docs/big.md"]["previous_path"] is None
        with_patch = {
            f["path"]: f for f in get(f"/revisions/{rev1['id']}/files?include_patch=true")
        }
        assert with_patch["docs/big.md"]["patch"] is None
        assert "+b" in with_patch["app/main.py"]["patch"]

        # Second identical poll: 304, nothing new.
        assert client.post(f"/projects/{pid}/poll").json() == {"queued": True}
        drain()
        assert [c for c in fake.calls if c[0] == "pulls"] == [("pulls", 200), ("pulls", 304)]
        assert len(get(f"/pulls/{pull['id']}")["revisions"]) == 1
        with sf() as s:
            kinds = sorted(s.scalars(sa.select(Job.kind)))
            assert kinds == [
                "analyze_revision", "ingest_revision", "poll_project", "poll_project",
                "review_revision", "run_tools",
            ]

        # Force-push: a new head SHA creates revision 2, revision 1 stays.
        fake.sha = SHA2
        assert client.post(f"/projects/{pid}/poll").json() == {"queued": True}
        drain()
        detail = get(f"/pulls/{pull['id']}")
        by_sha = {r["head_sha"]: r for r in detail["revisions"]}
        assert set(by_sha) == {SHA1, SHA2}
        assert by_sha[SHA1]["id"] == rev1["id"] and by_sha[SHA1]["status"] == "ready"
        assert by_sha[SHA2]["status"] == "ready"
        assert by_sha[SHA2]["snapshot_id"] not in (None, rev1["snapshot_id"])
        assert detail["latest_head_sha"] == SHA2 and detail["latest_revision_status"] == "ready"
        assert fetched == [(REPO, SHA1), (REPO, SHA2)]

        # The token is nowhere visible.
        for body in bodies:
            assert TOKEN not in body
        with sf() as s:
            for job in s.scalars(sa.select(Job)):
                assert job.status == "done"
                assert TOKEN not in json.dumps([job.last_error, job.payload])
        assert TOKEN not in caplog.text
        assert "job kind=" in caplog.text
    finally:
        for n, lvl in saved.items():
            logging.getLogger(n).setLevel(lvl)


def test_fork_pr_api_calls_only_hit_api_github(env):
    client, fake, drain, fetched, sf = env
    pid = _new_project(client)
    assert client.post(f"/projects/{pid}/poll").status_code == 202
    drain()
    pull = client.get(f"/projects/{pid}/pulls").json()[0]
    assert pull["head_repo"] == "forker/repo-fork" and pull["latest_revision_status"] == "ready"
    assert fake.hosts and set(fake.hosts) == {"api.github.com"}
    assert fetched == [(REPO, SHA1)]  # snapshot comes from the base repo by head SHA
