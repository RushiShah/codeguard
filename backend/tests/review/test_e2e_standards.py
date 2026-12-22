"""End-to-end standards: API (adopt, override) -> poll -> ingest -> analyze/run_tools ->
review_revision (fake GitHub, fake Semgrep container, fake LLM) -> review and findings API.

Follows tests/review/ai/test_e2e_review.py. Nothing leaves the process: ``run_tools`` gets a
fake container ``run`` that reads the standards directory while the "container" runs (the
directory is removed afterwards) and reports a ``standards.<key>`` finding; the reviewer gets
a ``FakeProvider``. Project A is reviewed before any pack is adopted (the pipeline must behave
as before); project B after adopting ``python-core`` and overriding two rules.
"""
import json
import secrets
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import sqlalchemy as sa
import yaml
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
from app.review.ai.types import LLMResponse
from app.review.github_api import GitHubApi
from app.review.reviewer import review_revision as real_review_revision
from app.review.tools.runner import _with_standards
from app.review.tools.runner import run_tools as real_run_tools
from app.review.tools.types import ContainerResult
from app.standards.packs import PACKS

from .ai.conftest import FakeProvider

TOKEN = "ghp_E2ESTANDARDS" + "Zx3Cv5Bn" * 4
HEAD = "5" * 40
BASE = "7" * 40
REPO_A = "octo/plain"
REPO_B = "octo/standards"
NL = chr(10)

APP_LINES = [
    'print("boot")',                # 1  outside the diff (a standards finding, not in_diff)
    "",                             # 2
    "def load(path):",              # 3
    "    try:",                     # 4
    "        return open(path).read()",  # 5
    "    except OSError:",          # 6  AI finding (standard)
    "        pass",                 # 7
    "",                             # 8
    "def show(x):",                 # 9
    "    print(x)",                 # 10 standards finding, in the diff
]
CHANGED = [{
    "filename": "app.py", "status": "modified", "additions": 8, "deletions": 0,
    "patch": NL.join(["@@ -2,0 +3,8 @@", *("+" + x for x in APP_LINES[2:])]),
}]
PRINT_RULE = "no-print-statements"
GUIDANCE_ON = "errors-are-not-swallowed"
GUIDANCE_OFF = "public-functions-have-type-hints"
AI_REPLY = LLMResponse(
    {
        "summary": "Adds load() and show().",
        "change_request": "Handle the OSError in load().",
        "triage": [],
        "findings": [{
            "path": "app.py", "start_line": 6, "end_line": 7, "severity": "high",
            "confidence": "medium", "title": "Error swallowed",
            "description": "the OSError is ignored", "why": "failures vanish silently",
            "suggested_fix": "log it", "evidence": "except OSError:",
            "standard": GUIDANCE_ON,
        }],
    },
    "claude-e2e-model", 900, 120,
)


def pull(repo):
    return {
        "number": 3, "title": "Add load", "user": {"login": "dev"},
        "state": "open", "draft": False, "merged_at": None,
        "html_url": f"https://github.com/{repo}/pull/3",
        "base": {"ref": "main", "sha": BASE},
        "head": {"ref": "feature", "sha": HEAD, "repo": {"full_name": repo}},
    }


def R(status, data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else b""
    return httpx.Response(status, headers=headers or {}, stream=httpx.ByteStream(body))


def fake_github(request: httpx.Request) -> httpx.Response:
    assert request.headers["authorization"] == "Bearer " + TOKEN
    path = request.url.path
    for repo in (REPO_A, REPO_B):
        if path == f"/repos/{repo}/pulls":
            return R(200, [pull(repo)], {"etag": '"e1"'})
        if path == f"/repos/{repo}/pulls/3":
            return R(200, pull(repo))
        if path == f"/repos/{repo}/pulls/3/files":
            return R(200, CHANGED)
    return R(404, {"message": "Not Found"})


class SemgrepRun:
    """Fake container run for semgrep. Records what the sandbox would have mounted at
    /standards and reports ``standards.<key>`` findings for the print rule."""

    def __init__(self, settings: Settings):
        self.image = settings.semgrep_image
        self.calls: list[dict] = []

    def __call__(self, spec, settings):
        files = {}
        if spec.standards_dir is not None:
            files = {p.name: p.read_text(encoding="ascii") for p in spec.standards_dir.iterdir()}
        self.calls.append({"args": list(spec.args), "dir": spec.standards_dir, "files": files})
        results = []
        for text in files.values():
            rule = yaml.safe_load(text)["rules"][0]
            if rule["id"] != "standards." + PRINT_RULE:
                continue
            for line in (1, 10):
                results.append({
                    "check_id": "standards." + rule["id"], "path": "/src/app.py",
                    "start": {"line": line, "col": 1, "offset": 0},
                    "end": {"line": line, "col": 6, "offset": 5},
                    "extra": {
                        "message": rule["message"], "severity": "ERROR", "lines": "requires login",
                        "metadata": rule["metadata"],
                    },
                })
        report = json.dumps({"results": results, "errors": [], "paths": {}}).encode()
        return ContainerResult("ok", 1 if results else 0, report, 9)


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
    settings = Settings(
        github_token=TOKEN, ai_provider="anthropic", tools_enabled=["semgrep"],
        standards_tmp_dir=str(tmp_path / "std-tmp"),
    )
    fake_run = SemgrepRun(settings)
    fake = FakeProvider(AI_REPLY)

    def tools(session, store, revision, cfg):
        real_run_tools(session, store, revision, cfg, run=fake_run)

    def review(session, store, revision, cfg):
        return real_review_revision(session, store, revision, cfg, provider_factory=fake.factory)

    monkeypatch.setattr(worker, "run_tools", tools)
    monkeypatch.setattr(worker, "review_revision", review)
    t0 = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=5)
    clock = {"t": t0}
    monkeypatch.setattr(worker, "_utcnow", lambda: clock["t"])

    def _override():
        with sf() as session:
            yield session

    app.dependency_overrides[get_session] = _override
    store = LocalSnapshotStore(tmp_path / "snaps")

    def fetcher(repo, ref, token):
        assert repo in (REPO_A, REPO_B) and ref == HEAD
        return FetchResult(ref, [RawFile("app.py", (NL.join(APP_LINES) + NL).encode())], [])

    def make_api(token):
        return GitHubApi(token, transport=httpx.MockTransport(fake_github))

    state = {"after": 0}

    def drain() -> None:
        """Run the due jobs, then those due 30 s later (the review job waits 20 s)."""
        for step in (0, 30):
            state["after"] += 60 if step == 0 else 30
            now = t0 + timedelta(seconds=state["after"])
            clock["t"] = now
            n = 0
            while worker.run_one(sf, store, make_api, fetcher, now=now, settings=settings):
                n += 1
                assert n < 30

    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {create_token()}"
        yield client, drain, fake, fake_run
    app.dependency_overrides.clear()


def new_project(client, repo):
    r = client.post("/projects", json={
        "name": repo, "source_type": "github", "github_repo": repo, "privacy_mode": "full_ai",
    })
    assert r.status_code == 201
    pid = r.json()["id"]
    assert client.patch(f"/projects/{pid}", json={"review_enabled": True}).status_code == 200
    return pid


def review_project(client, drain, pid):
    assert client.post(f"/projects/{pid}/poll").json() == {"queued": True}
    drain()
    p = client.get(f"/projects/{pid}/pulls").json()[0]
    return client.get(f"/pulls/{p['id']}").json()["revisions"][0]["id"]


def test_e2e_standards_adopt_override_review(env):
    client, drain, fake, fake_run = env

    # --- Project A, before any pack is adopted: the pipeline is exactly as before.
    rid_a = review_project(client, drain, new_project(client, REPO_A))
    [call_a] = fake_run.calls
    assert call_a["dir"] is None and call_a["files"] == {}
    assert "/standards" not in call_a["args"]  # no standards config, mount or path
    [req_a] = fake.requests
    assert "Project standards" not in req_a.system
    findings_a = client.get(f"/revisions/{rid_a}/findings").json()
    # The model named a standard that was never offered: ignored, finding kept as plain AI.
    assert [(f["source"], f["rule_id"]) for f in findings_a["items"]] == [
        ("ai_suspected", "ai:review")
    ]
    assert client.get(f"/revisions/{rid_a}/review").json()["recommendation"] == "review_carefully"

    # --- Adopt the pack through the API, then override two rules for project B.
    r = client.post("/standards/packs/python-core/adopt")
    assert r.status_code == 200
    assert r.json() == {"created": len(PACKS["python-core"].rules), "skipped": 0}
    pid_b = new_project(client, REPO_B)
    over = f"/projects/{pid_b}/standards/override"
    assert client.post(over, json={"key": PRINT_RULE, "severity": "high"}).status_code == 200
    assert client.post(over, json={"key": "no-mutable-default-args",
                                   "enabled": False}).status_code == 200
    assert client.post(over, json={"key": GUIDANCE_OFF, "enabled": False}).status_code == 200
    eff = client.get(f"/standards?project_id={pid_b}&include=effective").json()
    assert {x["key"]: x["severity"] for x in eff if x["kind"] == "executable"} == {
        "no-bare-except": "medium", PRINT_RULE: "high",
    }
    fake.requests.clear()
    fake_run.calls.clear()

    rid_b = review_project(client, drain, pid_b)

    # The Semgrep spec carried a standards directory with exactly the effective rules.
    [call] = fake_run.calls
    assert call["dir"] is not None and not call["dir"].exists()  # removed after the run
    assert set(call["files"]) == {"no-bare-except.yml", PRINT_RULE + ".yml"}
    # The run's args are project A's plus exactly the standards config, before "/src".
    assert call["args"] == _with_standards(call_a["args"], ("--config", "/standards"))
    printed = yaml.safe_load(call["files"][PRINT_RULE + ".yml"])["rules"][0]
    assert printed["metadata"]["severity"] == "high"  # the project's override, canonical file

    # The AI prompt lists the active guidance rules and not the disabled one.
    [req] = fake.requests
    assert "Project standards" in req.system
    for key in ("functions-have-single-purpose", GUIDANCE_ON, "no-secrets-in-code"):
        assert f"- {key} [" in req.system
    assert GUIDANCE_OFF not in req.system
    assert "no-print-statements" not in req.system  # executable rules are not prompt text

    # The default view lists changed lines only; the legacy print on line 1 needs in_diff=all.
    default = client.get(f"/revisions/{rid_b}/findings").json()["items"]
    assert [f["start_line"] for f in default if f["source"] == "tool_confirmed"] == [10]
    items = client.get(f"/revisions/{rid_b}/findings?in_diff=all").json()["items"]
    tool = sorted((f for f in items if f["source"] == "tool_confirmed"),
                  key=lambda f: f["start_line"])
    assert [(f["tool"], f["rule_id"], f["severity"], f["start_line"], f["in_diff"])
            for f in tool] == [
        ("semgrep", "standards." + PRINT_RULE, "high", 1, False),
        ("semgrep", "standards." + PRINT_RULE, "high", 10, True),
    ]
    [ai] = [f for f in items if f["source"] == "ai_suspected"]
    # The model said "high"; the rule is medium, so the finding is clamped to it.
    assert (ai["rule_id"], ai["severity"], ai["start_line"]) == ("standard:" + GUIDANCE_ON,
                                                                 "medium", 6)

    review = client.get(f"/revisions/{rid_b}/review").json()
    assert review["recommendation"] == "request_changes"  # a tool-confirmed high, in the diff
    assert "semgrep: 1 high in changed lines" in review["recommendation_reasons"]
    assert review["counts"]["tool_in_diff"]["high"] == 1
    assert review["counts"]["ai_suspected"]["medium"] == 1
