"""End-to-end regression risk: API -> poll -> ingest -> analyze (fake GitHub) -> API.

The PR deletes ``helper`` from lib.py while app.py still calls it, so the stored analysis must
be high risk. The fake GitHub is an httpx.MockTransport behind the real GitHubApi (it also
serves the base version of lib.py through the contents API); the head tarball fetch is an
in-memory fetcher, as in test_e2e_pr_intake.py.
"""
import base64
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
from app.models import Job, RevisionAnalysis
from app.review.github_api import GitHubApi
from app.worker import _configure_logging, run_one, schedule_polls

TOKEN = "ghp_E2EANALYSIS" + "Qw3Er5Ty" * 4
HEAD = "1" * 40
BASE = "9" * 40
REPO = "octo/repo"
NL = chr(10)
LIB_BASE = NL.join(["def helper(x):", "    return x + 1", "", "", "def other():", "    return 2", ""])
LIB_HEAD = NL.join(["def other():", "    return 2", ""])
APP = NL.join(["from lib import other", "", "", "def run_app():", "    return helper(1)", ""])
HEAD_FILES = {"lib.py": LIB_HEAD, "app.py": APP}
CHANGED = [{
    "filename": "lib.py", "status": "modified", "additions": 0, "deletions": 4,
    "patch": NL.join([
        "@@ -1,6 +1,2 @@", "-def helper(x):", "-    return x + 1", "-", "-",
        " def other():", "     return 2",
    ]),
}]
PULL = {
    "number": 5, "title": "Drop helper", "user": {"login": "dev"},
    "state": "open", "draft": False, "merged_at": None,
    "html_url": f"https://github.com/{REPO}/pull/5",
    "base": {"ref": "main", "sha": BASE},
    "head": {"ref": "feature", "sha": HEAD, "repo": {"full_name": REPO}},
}


def R(status, data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else b""
    return httpx.Response(status, headers=headers or {}, stream=httpx.ByteStream(body))


class FakeGitHub:
    def __init__(self):
        self.contents: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer " + TOKEN
        path = request.url.path
        if path == f"/repos/{REPO}/pulls":
            return R(200, [PULL], {"etag": '"e1"'})
        if path == f"/repos/{REPO}/pulls/5":
            return R(200, PULL)
        if path == f"/repos/{REPO}/pulls/5/files":
            return R(200, CHANGED)
        prefix = f"/repos/{REPO}/contents/"
        if path.startswith(prefix):
            file_path, ref = path[len(prefix):], request.url.params.get("ref")
            self.contents.append((file_path, ref))
            if file_path == "lib.py" and ref == BASE:
                raw = LIB_BASE.encode()
                return R(200, {
                    "type": "file", "size": len(raw), "encoding": "base64",
                    "content": base64.b64encode(raw).decode(),
                })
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

    def fetcher(repo, ref, token):
        assert (repo, ref) == (REPO, HEAD)
        return FetchResult(ref, [RawFile(p, d.encode()) for p, d in HEAD_FILES.items()], [])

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
        yield client, fake, drain, sf
    app.dependency_overrides.clear()


def test_e2e_removed_function_with_caller_is_high_risk(env, caplog):
    client, fake, drain, sf = env
    caplog.set_level(logging.DEBUG)
    saved = {n: logging.getLogger(n).level for n in ("httpx", "httpcore")}
    _configure_logging()
    try:
        r = client.post(
            "/projects", json={"name": "demo", "source_type": "github", "github_repo": REPO}
        )
        pid = r.json()["id"]
        assert client.patch(f"/projects/{pid}", json={"review_enabled": True}).status_code == 200
        assert client.post(f"/projects/{pid}/poll").json() == {"queued": True}
        drain()

        with sf() as s:
            jobs = {j.kind: j for j in s.scalars(sa.select(Job))}
            # run_tools runs too (conftest stub: Docker unavailable) and still ends done, and
            # so does review_revision (conftest stub: no provider, stores nothing).
            assert set(jobs) == {
                "poll_project", "ingest_revision", "analyze_revision", "run_tools",
                "review_revision",
            }
            assert {j.status for j in jobs.values()} == {"done"}
            for j in jobs.values():
                assert TOKEN not in json.dumps([j.last_error, j.payload])
            [analysis] = s.scalars(sa.select(RevisionAnalysis)).all()
            assert analysis.risk_level == "high"
        assert fake.contents == [("lib.py", BASE)]

        pull = client.get(f"/projects/{pid}/pulls").json()[0]
        rev = client.get(f"/pulls/{pull['id']}").json()["revisions"][0]
        assert rev["status"] == "ready"
        r = client.get(f"/revisions/{rev['id']}/analysis")
        assert r.status_code == 200
        body = r.json()
        assert body["revision_id"] == rev["id"] and body["status"] == "ready"
        assert body["risk_level"] == "high"
        assert any("helper" in reason and "lib.py" in reason for reason in body["risk_reasons"])
        removed = [c for c in body["changed_symbols"] if c["change"] == "removed"]
        assert [c["qualname"] for c in removed] == ["helper"]
        [impact] = body["impacts"]
        assert impact["symbol"]["qualname"] == "helper" and impact["caller_count"] == 1
        assert [(c["path"], c["line"], c["caller"]) for c in impact["callers"]] == [
            ("app.py", 5, "run_app")
        ]
        assert TOKEN not in r.text
        assert TOKEN not in caplog.text
    finally:
        for n, lvl in saved.items():
            logging.getLogger(n).setLevel(lvl)
