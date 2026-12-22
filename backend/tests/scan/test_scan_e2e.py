"""End to end: ZIP upload -> POST /scans -> worker (scan_tools, scan_report) -> scan API.

No container, network or provider is real: ``app.worker.run_scan_tools`` gets a fake ``run``
that answers with the recorded Semgrep report, and the AI provider is a fake registered
through ``app.review.ai.provider.get_provider``.
"""
import io
import secrets
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import worker
from app.api.projects import get_store
from app.auth import create_token
from app.config import Settings, get_settings
from app.db import Base, get_session
from app.ingestion.store import LocalSnapshotStore
from app.main import app
from app.models import Job, Scan
from app.review.ai import provider as ai_provider
from app.review.ai.types import LLMResponse
from app.review.tools.types import ContainerResult
from app.scan.tools_stage import run_scan_tools as real_run_scan_tools

SAMPLE = Path(__file__).parent.parent / "review" / "tools" / "samples" / "semgrep.json"
TOKEN = "ghp_E2ESCAN" + "Mn4Bv6Cx" * 4
NOW = datetime(2031, 5, 5, tzinfo=timezone.utc)
AUTH = (
    "import os\n\ndef login(user, pw):\n"
    "    query = 'select * from u where n=' + user\n"
    "    return db.execute(query)\n"
)
FILES = {
    "vuln/js_innerhtml.js": 'function show(el, name) {\n  el.innerHTML = "<b>" + name;\n}\n',
    "vuln/php_unserialize.php": "<?php\n$a = unserialize($_GET['data']);\n",
    "vuln/py_eval.py": "def run(expr):\n    return eval(expr)\n",
    "vuln/py_pickle.py": "import pickle\n\n\ndef load(blob):\n    return pickle.loads(blob)\n",
    "src/auth.py": AUTH,
}


class Provider:
    name = "fake"

    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def complete_json(self, request):
        self.calls += 1
        assert not self.fail, "the provider must not be called"
        return LLMResponse(
            data={
                "summary": "Two risky areas.",
                "triage": [{"ref": "F1", "verdict": "likely_false_positive", "note": "test"}],
                "findings": [{
                    "title": "SQL injection", "severity": "high", "confidence": "medium",
                    "path": "src/auth.py", "start_line": 4, "end_line": 5,
                    "evidence": "'select * from u where n=' + user", "why": "user input in SQL",
                    "description": "Concatenated query.", "suggested_fix": "Use parameters.",
                }],
            },
            model="m-1", input_tokens=10, output_tokens=5,
        )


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
    settings = Settings(
        github_token=TOKEN, ai_provider="anthropic", ai_model="m", tools_enabled=["semgrep", "gitleaks"]
    )
    store = LocalSnapshotStore(tmp_path / "snaps")

    def stage(session, store_, scan, cfg):
        real_run_scan_tools(
            session, store_, scan, cfg,
            run=lambda spec, st: ContainerResult(
                "ok", 0, b"[]" if "gitleaks" in spec.image else SAMPLE.read_bytes(), 7),
        )

    monkeypatch.setattr(worker, "run_scan_tools", stage)
    provider = Provider()
    monkeypatch.setattr(ai_provider, "get_provider", lambda cfg: provider)

    def override():
        with sf() as session:
            yield session

    app.dependency_overrides[get_session] = override
    app.dependency_overrides[get_store] = lambda: store

    def drain():
        n = 0
        while worker.run_one(sf, store, lambda t: None, None, now=NOW, settings=settings):
            n += 1
            assert n < 10
        return n

    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {create_token()}"
        yield client, drain, sf, provider
    app.dependency_overrides.clear()


def zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in FILES.items():
            zf.writestr(name, data)
    return buf.getvalue()


def project_with_snapshot(client, privacy):
    pid = client.post(
        "/projects", json={"name": "demo", "source_type": "zip", "privacy_mode": privacy}
    ).json()["id"]
    r = client.post(
        f"/projects/{pid}/snapshots/zip", files={"file": ("a.zip", zip_bytes(), "application/zip")}
    )
    assert r.status_code == 201, r.text
    return pid


def test_full_chain_full_ai(env):
    client, drain, sf, provider = env
    pid = project_with_snapshot(client, "full_ai")
    r = client.post(f"/projects/{pid}/scans", json={})
    assert r.status_code == 201
    sid = r.json()["id"]
    assert client.post(f"/projects/{pid}/scans", json={}).status_code == 409
    assert drain() == 2  # scan_tools, scan_report
    assert provider.calls == 1
    with sf() as s:
        assert {j.kind: j.status for j in s.scalars(sa.select(Job))} == {
            "scan_tools": "done", "scan_report": "done"}
        assert s.get(Scan, sid).status == "ready"

    d = client.get(f"/scans/{sid}").json()
    assert d["status"] == "ready" and d["ai_status"] == "done" and d["ai_model"] == "m-1"
    assert d["project_name"] == "demo" and d["privacy_mode"] == "full_ai"
    assert d["snapshot_ref"].startswith("zip:")
    assert sorted(t["tool"] for t in d["tool_runs"]) == ["gitleaks", "semgrep"]
    assert d["counts"]["by_tool"].get("ai") == 1
    assert d["counts"]["by_source"] == {"tool_confirmed": 3, "ai_suspected": 1}
    assert d["likely_false_positive"] == 1  # F1 triaged; 4 tool findings in all
    assert d["ai_summary"] == "Two risky areas."
    assert {h["path"] for h in d["hotspots"]} >= {"src/auth.py"}

    top = client.get(f"/scans/{sid}/top").json()
    assert top and all(t["triage"] != "likely_false_positive" for t in top)
    assert not any(t["severity"] == "critical" for t in top)  # the critical one was triaged out
    assert (top[0]["severity"], top[0]["source"]) == ("high", "tool_confirmed")
    assert [t["source"] for t in top if t["severity"] == "high"] == [
        "tool_confirmed", "ai_suspected"]
    page = client.get(f"/scans/{sid}/findings").json()
    assert page["total"] == 4
    ai = client.get(f"/scans/{sid}/findings?source=ai_suspected").json()["items"]
    assert [i["path"] for i in ai] == ["src/auth.py"]
    assert client.get(f"/scans/{sid}/findings?include_false_positives=true").json()["total"] == 5
    assert client.get(f"/scans/{sid}/findings?q=PHP").json()["total"] == 0

    md = client.get(f"/scans/{sid}/export.md")
    assert md.status_code == 200 and md.headers["content-type"] == "text/markdown; charset=utf-8"
    assert "SQL injection" in md.text and "AI-suggested, untrusted" in md.text
    assert "src/auth.py:4-5" in md.text

    assert [s["id"] for s in client.get("/scans").json()] == [sid]
    assert client.get(f"/projects/{pid}/scans").json()[0]["id"] == sid
    # finished: a new scan of the same snapshot is allowed again
    assert client.post(f"/projects/{pid}/scans", json={}).status_code == 201


def test_tools_only_never_calls_the_provider(env):
    client, drain, sf, provider = env
    provider.fail = True
    pid = project_with_snapshot(client, "tools_only")
    sid = client.post(f"/projects/{pid}/scans", json={}).json()["id"]
    drain()
    assert provider.calls == 0
    d = client.get(f"/scans/{sid}").json()
    assert d["status"] == "ready" and d["ai_status"] == "skipped_privacy"
    assert d["counts"]["by_source"] == {"tool_confirmed": 4, "ai_suspected": 0}
    assert d["likely_false_positive"] == 0
    assert any(g["kind"] == "ai_not_run" for g in d["gaps"])
    md = client.get(f"/scans/{sid}/export.md").text
    assert "ai_not_run" in md
