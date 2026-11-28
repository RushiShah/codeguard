"""Opt-in live verification of the AI review stage: the real ``get_provider`` factory, the
real ``AnthropicProvider`` and the real Anthropic API, over a tiny pull request built with
real DB rows and a real ``LocalSnapshotStore`` snapshot.

Skipped unless ``CG_LIVE_AI=1``. The first two tests also need ``ANTHROPIC_API_KEY`` to be
configured (read through ``Settings``, for example from ``backend/.env``; it is never
printed or asserted on). The third test makes one real request with a deliberately invalid
key: it needs network but no valid key.

Run: CG_LIVE_AI=1 .venv/Scripts/python -W error -m pytest -q tests/review/ai/test_live_ai.py

Cost: the first test is one model call over a ~10 line patch, so a small number of tokens.

The suite-wide autouse guard (``tests/conftest.py``) replaces
``app.review.ai.provider.get_provider`` with a function that raises. These tests leave the
guard alone: the real factory is captured at import time, before any guard runs, and is
passed to ``review_revision`` explicitly as ``provider_factory``. Every other test stays
protected. Collection imports only modules (no network, no key read); ``Settings`` is built
inside fixtures and tests at run time.

The fake credential is assembled at runtime so no key-shaped literal sits in the source.
"""

import json
import os
import uuid
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from app.config import Settings
from app.ingestion.builder import build_snapshot
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.models import (
    Finding,
    LlmUsage,
    Organization,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Review,
    RevisionAnalysis,
    ToolRun,
)
from app.review.ai import provider as provider_mod
from app.review.ai.anthropic_provider import AnthropicProvider
from app.review.ai.prompt import build_system_prompt
from app.review.ai.types import LLMAuthError, LLMRequest, LLMResponse
from app.review.reviewer import review_revision
from app.review.tools.runner import SECRET_LINE_MARKER

pytestmark = pytest.mark.skipif(
    os.environ.get("CG_LIVE_AI") != "1",
    reason="live AI tests: set CG_LIVE_AI=1 (and ANTHROPIC_API_KEY for the review tests)",
)

# The real factory, captured at import (collection) time, before the autouse guard patches
# the module attribute for each test.
REAL_GET_PROVIDER = provider_mod.get_provider

HEAD = "a" * 40
BASE = "b" * 40
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
FAKE_KEY = "AKIA" + "Z7Q2X4R6T8V3W5Y9"

APP_LINES = [
    "import os",                                  # 1
    "",                                           # 2
    "",                                           # 3
    "def run():",                                 # 4
    "    result = eval(input())",                 # 5  semgrep (in diff)
    "    return result",                          # 6
    "",                                           # 7
    "",                                           # 8
    f'AWS_ACCESS_KEY_ID = "{FAKE_KEY}"',          # 9  gitleaks (in diff)
    "REGION = os.environ.get('REGION', 'eu')",    # 10
]
EVAL_LINE, KEY_LINE = 5, 9


def api_key_configured() -> bool:
    """Whether Settings yields a non-blank key. Never returns or prints the key."""
    try:
        return bool((Settings().anthropic_api_key or "").strip())
    except Exception:  # Settings cannot be built here (for example an invalid .env)
        return False


@pytest.fixture
def need_key():
    if not api_key_configured():
        pytest.skip("no ANTHROPIC_API_KEY configured (set it in backend/.env)")


class RecordingProvider:
    """Records each request, then delegates to the real provider."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self.requests: list[LLMRequest] = []

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        return self.inner.complete_json(request)


class RealFactory:
    """A ``provider_factory`` that builds the REAL provider and wraps it."""

    def __init__(self):
        self.calls = 0
        self.wrapper: RecordingProvider | None = None

    def __call__(self, settings: Settings) -> RecordingProvider:
        self.calls += 1
        self.wrapper = RecordingProvider(REAL_GET_PROVIDER(settings))
        return self.wrapper


def make_world(session, store, privacy):
    org = Organization(name=f"live-{uuid.uuid4()}")
    session.add(org)
    session.flush()
    proj = Project(
        organization_id=org.id, name="p", source_type="github", github_repo="base/repo",
        privacy_mode=privacy,
    )
    session.add(proj)
    session.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=proj.id, number=7, title="Add run helper",
        author="dev", state="open", draft=False, base_ref="main", head_ref="feat",
        head_repo="fork/repo", html_url="https://github.com/base/repo/pull/7",
        latest_head_sha=HEAD,
    )
    session.add(pr)
    session.flush()
    data = ("\n".join(APP_LINES) + "\n").encode()
    snap = build_snapshot(session, store, proj, "pr:7", [RawFile("app.py", data)])
    rev = PullRequestRevision(
        organization_id=org.id, pull_request_id=pr.id, head_sha=HEAD, base_sha=BASE,
        status="ready", snapshot_id=snap.id,
    )
    session.add(rev)
    session.flush()
    n = len(APP_LINES)
    patch = "\n".join([f"@@ -0,0 +1,{n} @@", *("+" + x for x in APP_LINES)])
    session.add(PullRequestFile(
        organization_id=org.id, revision_id=rev.id, path="app.py", previous_path=None,
        status="added", additions=n, deletions=0, patch=patch, patch_available=True,
        changed_ranges=[[1, n]],
    ))
    for tool in ("semgrep", "gitleaks", "ruff"):
        session.add(ToolRun(
            organization_id=org.id, revision_id=rev.id, tool=tool, status="ok", version=None,
            duration_ms=5, findings_total=0, findings_stored=0, error=None,
        ))
    session.add(RevisionAnalysis(
        organization_id=org.id, revision_id=rev.id, status="ready", error=None,
        risk_level="medium", risk_reasons=["adds code that executes input"],
        changed_symbols=[], impacts=[], stats={},
    ))
    for i, (tool, rule, line, snippet) in enumerate([
        ("semgrep", "codeguard.python.eval-exec", EVAL_LINE, "    result = eval(input())"),
        ("gitleaks", "aws-access-token", KEY_LINE, SECRET_LINE_MARKER),
    ]):
        session.add(Finding(
            organization_id=org.id, revision_id=rev.id, tool=tool, rule_id=rule,
            severity="high", confidence="high", source="tool_confirmed",
            title=f"{tool} {rule}", description="planted", path="app.py", start_line=line,
            end_line=line, snippet=snippet, why="planted", suggested_fix=None,
            in_diff=True, fingerprint=f"live-fp-{i}",
        ))
    session.flush()
    return rev


def rows_dump(session, rev) -> str:
    """Every column of every Review/Finding/LlmUsage row of the revision's organization."""
    out = []
    for model in (Review, Finding, LlmUsage):
        q = sa.select(model).where(model.organization_id == rev.organization_id)
        for row in session.scalars(q):
            out.append([getattr(row, c.key) for c in row.__table__.columns])
    return json.dumps(out, default=str, ensure_ascii=False)


@pytest.fixture
def store(tmp_path):
    return LocalSnapshotStore(tmp_path / "snaps")


def test_live_review_end_to_end(session, store, need_key):
    settings = Settings(ai_provider="anthropic")
    rev = make_world(session, store, "full_ai")
    factory = RealFactory()

    out = review_revision(
        session, store, rev, settings, provider_factory=factory, now=lambda: NOW
    )

    assert out.status == "done"
    review = session.scalars(sa.select(Review).where(Review.revision_id == rev.id)).one()
    assert review.ai_status == "done", f"ai_status={review.ai_status} ai_error={review.ai_error}"
    assert review.input_tokens > 0 and review.output_tokens > 0
    # Rule-computed from the planted high in-diff finding; independent of the model.
    assert review.recommendation == "request_changes"

    assert factory.calls == 1 and len(factory.wrapper.requests) == 1
    req = factory.wrapper.requests[0]
    assert req.system == build_system_prompt(settings.ai_max_ai_findings)
    sent = FAKE_KEY in req.system or FAKE_KEY in req.user or FAKE_KEY in json.dumps(req.schema)
    assert not sent, "the fake key was sent to the provider"
    assert SECRET_LINE_MARKER in req.user

    ai_rows = session.scalars(sa.select(Finding).where(
        Finding.revision_id == rev.id, Finding.source == "ai_suspected"
    )).all()
    for f in ai_rows:
        assert f.path == "app.py"
        assert 1 <= f.start_line <= f.end_line <= len(APP_LINES)

    leaked = FAKE_KEY in rows_dump(session, rev)
    assert not leaked, "the fake key was stored in a Review/Finding/LlmUsage column"

    statuses = [u.status for u in session.scalars(
        sa.select(LlmUsage).where(LlmUsage.revision_id == rev.id)
    )]
    assert "ok" in statuses


def test_live_privacy_gate(session, store, need_key):
    settings = Settings(ai_provider="anthropic")
    rev = make_world(session, store, "tools_only")
    factory = RealFactory()

    out = review_revision(
        session, store, rev, settings, provider_factory=factory, now=lambda: NOW
    )

    assert out.status == "done"
    # The factory was never called, so no provider was built and none could be invoked.
    assert factory.calls == 0 and factory.wrapper is None
    review = session.scalars(sa.select(Review).where(Review.revision_id == rev.id)).one()
    assert review.ai_status == "skipped_privacy"
    assert review.recommendation == "request_changes"
    assert (review.input_tokens, review.output_tokens) == (0, 0)
    usage = session.scalars(sa.select(LlmUsage).where(LlmUsage.revision_id == rev.id)).all()
    assert usage == []


def test_live_provider_error_mapping():
    """One real request with an obviously invalid key: the API answers 401, which must map
    to ``LLMAuthError``. Needs network, not a valid key."""
    bad_key = "sk-ant-invalid-" + uuid.uuid4().hex
    base = Settings(_env_file=None)
    provider = AnthropicProvider(
        api_key=bad_key, model=base.ai_model, effort=base.ai_effort, timeout=60,
        max_retries=0,
    )
    request = LLMRequest(
        system="Reply with a JSON object.",
        user='Return {"ok": true}.',
        schema={
            "type": "object", "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"], "additionalProperties": False,
        },
        max_tokens=50,
    )
    with pytest.raises(LLMAuthError) as info:
        provider.complete_json(request)
    assert info.value.category == "auth"
    assert str(info.value) == "auth"
    assert bad_key not in repr(info.value) and bad_key not in str(info.value.__cause__)
