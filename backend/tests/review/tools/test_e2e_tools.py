"""End-to-end deterministic tools: API -> poll -> ingest -> run_tools (fake GitHub, fake
containers) -> findings and tool-runs API.

The fake GitHub and in-memory fetcher follow test_e2e_analysis.py. No container is started:
``app.worker.run_tools`` is wrapped so the real runner gets a fake ``run`` that answers each
tool's image with the recorded report in samples/ (gitleaks, semgrep, ruff). The head
snapshot holds every file those reports point at, with enough lines for each finding.
"""
import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import worker
from app.auth import create_token
from app.config import Settings, get_settings
from app.db import Base, get_session
from app.ingestion.github_source import FetchResult
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.main import app
from app.models import Finding, Job, PullRequestRevision, ToolRun
from app.review.github_api import GitHubApi
from app.review.tools.runner import run_tools as real_run_tools
from app.review.tools.types import ContainerResult

TOKEN = "ghp_E2ETOOLS" + "Mn4Bv6Cx" * 4
HEAD = "1" * 40
BASE = "9" * 40
REPO = "octo/repo"
NL = chr(10)
SAMPLES = Path(__file__).parent / "samples"
# Stands in for a committed credential; the recorded gitleaks report is already redacted.
SECRET_VALUE = "placeholder-credential-e2e-0042"


def lines(*items):
    return NL.join([*items, ""])


HEAD_FILES = {
    "app/settings.py": lines(
        "import os", f'AWS_KEY = "{SECRET_VALUE}"', f'aws_secret_access_key = "{SECRET_VALUE}"',
        "DEBUG = False",
    ),
    "vuln/js_innerhtml.js": lines("function show(el, name) {",
                                  '  el.innerHTML = "<b>" + name + "</b>";', "}"),
    "vuln/php_unserialize.php": lines("<?php", "$a = unserialize($_GET['data']);"),
    "vuln/py_eval.py": lines("def run(expr):", "    return eval(expr)"),
    "vuln/py_pickle.py": lines("import pickle", "", "", "def load(blob):",
                               "    return pickle.loads(blob)"),
    "pkg/badutf8.py": lines("x = 1"),
    "pkg/f63.py": lines("if x is 1:", "    pass"),
    "pkg/f7.py": lines("x = 1", "", "", "return x"),
    "pkg/noqa.py": lines("y = undefined_noqa  # noqa"),
    "pkg/syntax.py": lines("def f(:", "    pass"),
    "pkg/undef.py": lines("def f():", "    return undefined_name"),
    "nb/n.ipynb": "{}" + NL,
}
CHANGED = [
    {
        "filename": "app/settings.py", "status": "modified", "additions": 2, "deletions": 0,
        "patch": NL.join(["@@ -1,2 +1,4 @@", " import os", '+AWS_KEY = "x"',
                          '+aws_secret_access_key = "x"', " DEBUG = False"]),
    },
    {"filename": "vuln/py_eval.py", "status": "added", "additions": 2, "deletions": 0},
    {
        "filename": "pkg/undef.py", "status": "modified", "additions": 1, "deletions": 1,
        "patch": NL.join(["@@ -1,2 +1,2 @@", " def f():", "-    return 1",
                          "+    return undefined_name"]),
    },
]
PULL = {
    "number": 5, "title": "Add settings", "user": {"login": "dev"},
    "state": "open", "draft": False, "merged_at": None,
    "html_url": f"https://github.com/{REPO}/pull/5",
    "base": {"ref": "main", "sha": BASE},
    "head": {"ref": "feature", "sha": HEAD, "repo": {"full_name": REPO}},
}


def R(status, data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else b""
    return httpx.Response(status, headers=headers or {}, stream=httpx.ByteStream(body))


def fake_github(request: httpx.Request) -> httpx.Response:
    assert request.headers["authorization"] == "Bearer " + TOKEN
    path = request.url.path
    if path == f"/repos/{REPO}/pulls":
        return R(200, [PULL], {"etag": '"e1"'})
    if path == f"/repos/{REPO}/pulls/5":
        return R(200, PULL)
    if path == f"/repos/{REPO}/pulls/5/files":
        return R(200, CHANGED)
    return R(404, {"message": "Not Found"})  # base contents: not needed here


class SampleRun:
    """Fake container run: the recorded report for each tool image."""

    def __init__(self, settings: Settings):
        self.by_image = {
            settings.gitleaks_image: ContainerResult(
                "ok", 1, (SAMPLES / "gitleaks.json").read_bytes(), 11),
            settings.semgrep_image: ContainerResult(
                "ok", 0, (SAMPLES / "semgrep.json").read_bytes(), 22),
            settings.ruff_image: ContainerResult(
                "ok", 1, (SAMPLES / "ruff.json").read_bytes(), 33),
        }
        self.specs = []

    def __call__(self, spec, settings):
        self.specs.append(spec)
        return self.by_image[spec.image]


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
    settings = Settings(github_token=TOKEN)
    fake_run = SampleRun(settings)

    def tools(session, store, revision, cfg):
        real_run_tools(session, store, revision, cfg, run=fake_run)

    monkeypatch.setattr(worker, "run_tools", tools)

    def _override():
        with sf() as session:
            yield session

    app.dependency_overrides[get_session] = _override
    store = LocalSnapshotStore(tmp_path / "snaps")

    def fetcher(repo, ref, token):
        assert (repo, ref) == (REPO, HEAD)
        return FetchResult(ref, [RawFile(p, d.encode()) for p, d in HEAD_FILES.items()], [])

    def make_api(token):
        return GitHubApi(token, transport=httpx.MockTransport(fake_github))

    def drain():
        with sf() as session:
            worker.schedule_polls(session)
            session.commit()
        n = 0
        # Claim a minute ahead so the review_revision job (due 20 s after ingest) runs too.
        now = datetime.now(timezone.utc) + timedelta(seconds=60)
        while worker.run_one(sf, store, make_api, fetcher, now=now, settings=settings):
            n += 1
            assert n < 20

    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {create_token()}"
        yield client, drain, sf, fake_run, store
    app.dependency_overrides.clear()


IN_DIFF = [
    ("gitleaks", "generic-api-key", "app/settings.py", 3),
    ("gitleaks", "aws-access-token", "app/settings.py", 2),
    ("semgrep", "codeguard.python.eval-exec", "vuln/py_eval.py", 2),
    ("ruff", "ruff:F821", "pkg/undef.py", 2),
]


def test_e2e_tools_findings_and_tool_runs(env):
    client, drain, sf, fake_run, store = env
    r = client.post(
        "/projects", json={"name": "demo", "source_type": "github", "github_repo": REPO}
    )
    pid = r.json()["id"]
    assert client.patch(f"/projects/{pid}", json={"review_enabled": True}).status_code == 200
    assert client.post(f"/projects/{pid}/poll").json() == {"queued": True}
    drain()

    with sf() as s:
        jobs = {j.kind: j for j in s.scalars(sa.select(Job))}
        # review_revision runs too (conftest stub: no provider, stores nothing).
        assert set(jobs) == {
            "poll_project", "ingest_revision", "analyze_revision", "run_tools",
            "review_revision",
        }
        assert {j.status for j in jobs.values()} == {"done"}
        rows = list(s.scalars(sa.select(Finding)))
        runs = {t.tool: t for t in s.scalars(sa.select(ToolRun))}
    assert sorted(spec.image for spec in fake_run.specs) == sorted(fake_run.by_image)
    [rev_id] = {f.revision_id for f in rows}
    with sf() as s:
        snapshot_id = s.get(PullRequestRevision, rev_id).snapshot_id
    assert {spec.src_dir for spec in fake_run.specs} == {store.path_for(snapshot_id)}

    # Stored findings: notebook rows dropped, all others on real lines of the snapshot.
    assert len(rows) == 13
    assert {(f.tool, f.rule_id, f.path, f.start_line) for f in rows if f.in_diff} == set(IN_DIFF)
    assert sum(not f.in_diff for f in rows) == 9
    assert not any(f.path.endswith(".ipynb") for f in rows)
    for f in rows:
        for col in f.__table__.columns:
            assert SECRET_VALUE not in str(getattr(f, col.key))
    assert {t: (r.status, r.findings_total, r.findings_stored, r.duration_ms, r.error)
            for t, r in runs.items()} == {
        "gitleaks": ("ok", 2, 2, 11, None),
        "semgrep": ("ok", 4, 4, 22, None),
        "ruff": ("ok", 7, 7, 33, None),
    }

    # The API: in-diff findings by default, ordered by severity, path and line.
    pull = client.get(f"/projects/{pid}/pulls").json()[0]
    rev = client.get(f"/pulls/{pull['id']}").json()["revisions"][0]
    assert rev["id"] == str(rev_id)
    r = client.get(f"/revisions/{rev['id']}/findings")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 4
    assert [(i["tool"], i["path"], i["start_line"], i["severity"]) for i in body["items"]] == [
        ("gitleaks", "app/settings.py", 2, "high"),
        ("gitleaks", "app/settings.py", 3, "high"),
        ("semgrep", "vuln/py_eval.py", 2, "high"),
        ("ruff", "pkg/undef.py", 2, "medium"),
    ]
    assert all(i["in_diff"] is True and i["source"] == "tool_confirmed" for i in body["items"])
    assert "***REDACTED***" in body["items"][1]["snippet"]
    assert body["items"][2]["snippet"] == "    return eval(expr)"

    every = client.get(f"/revisions/{rev['id']}/findings?in_diff=all").json()
    assert every["total"] == 13 and len(every["items"]) == 13
    flags = [i["in_diff"] for i in every["items"]]
    assert flags == [True] * 4 + [False] * 9
    legacy = client.get(f"/revisions/{rev['id']}/findings?in_diff=false&tool=semgrep").json()
    assert [(i["path"], i["severity"]) for i in legacy["items"]] == [
        ("vuln/php_unserialize.php", "critical"),
        ("vuln/js_innerhtml.js", "medium"),
        ("vuln/py_pickle.py", "medium"),
    ]

    r = client.get(f"/revisions/{rev['id']}/tool-runs")
    assert r.status_code == 200
    assert r.json() == [
        {"tool": "gitleaks", "status": "ok", "duration_ms": 11, "findings_total": 2,
         "findings_stored": 2, "error": None},
        {"tool": "ruff", "status": "ok", "duration_ms": 33, "findings_total": 7,
         "findings_stored": 7, "error": None},
        {"tool": "semgrep", "status": "ok", "duration_ms": 22, "findings_total": 4,
         "findings_stored": 4, "error": None},
    ]
    for text in (r.text, json.dumps(every)):
        assert TOKEN not in text and SECRET_VALUE not in text
