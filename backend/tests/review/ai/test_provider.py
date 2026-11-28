import json

import anthropic
import httpx2
import pydantic
import pytest
from anthropic.types.beta import BetaMessage

from app.config import Settings
from app.review.ai import anthropic_provider as ap_mod
from app.review.ai import provider as provider_mod
from app.review.ai.anthropic_provider import AnthropicProvider
# Bound at import time, before the autouse guard in tests/conftest.py replaces the module
# attribute, so these tests exercise the real factory.
from app.review.ai.provider import get_provider
from app.review.ai.types import (
    LLMAuthError,
    LLMBadOutput,
    LLMError,
    LLMNotConfigured,
    LLMProvider,
    LLMRateLimited,
    LLMRefused,
    LLMRejected,
    LLMRequest,
    LLMResponse,
    LLMTruncated,
    LLMUnavailable,
)

KEY = "sk-ant-SECRETKEY-123"
BODY_TEXT = "LEAKY-RESPONSE-BODY"
SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
REQ = LLMRequest(system="sys prompt", user="user prompt", schema=SCHEMA, max_tokens=1234)
FORBIDDEN = {"temperature", "top_p", "top_k", "thinking", "tool_choice", "budget_tokens"}


def message(content, stop_reason="end_turn", model="claude-opus-5-5", usage=(11, 22)):
    return BetaMessage.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
        }
    )


def text(t):
    return {"type": "text", "text": t}


class FakeMessages:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class FakeBeta:
    def __init__(self, messages):
        self.messages = messages


class FakeClient:
    """Exposes only ``beta.messages``: any use of ``client.messages`` fails."""

    def __init__(self, result):
        self.beta = FakeBeta(FakeMessages(result))

    @property
    def calls(self):
        return self.beta.messages.calls


def make(result, **kw):
    client = FakeClient(result)
    p = AnthropicProvider(
        api_key=KEY, model="claude-opus-5-5", effort="high", timeout=300, max_retries=1,
        client=client, **kw,
    )
    return p, client


def _req():
    return httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _resp(status):
    return httpx2.Response(
        status, request=_req(), headers={"x-api-key": KEY}, text=BODY_TEXT
    )


def _status_err(cls, status):
    return cls(f"{BODY_TEXT} {KEY}", response=_resp(status), body={"error": BODY_TEXT})


# ---- request shape -------------------------------------------------------------------


def test_request_kwargs_exact():
    p, client = make(message([text('{"ok": true}')]))
    p.complete_json(REQ)
    assert len(client.calls) == 1
    kw = client.calls[0]
    assert kw == {
        "model": "claude-opus-5-5",
        "max_tokens": 1234,
        "system": "sys prompt",
        "messages": [{"role": "user", "content": "user prompt"}],
        "output_config": {
            "effort": "high",
            "format": {"type": "json_schema", "schema": SCHEMA},
        },
        "betas": ["server-side-fallback-2026-07-01"],
        "fallbacks": "default",
    }
    assert not FORBIDDEN & set(kw)
    # No assistant prefill: the only message is the user turn.
    assert [m["role"] for m in kw["messages"]] == ["user"]


def test_satisfies_protocol_and_name():
    p, _ = make(message([text("{}")]))
    assert p.name == "anthropic"
    assert isinstance(p, LLMProvider)


# ---- success ----------------------------------------------------------------------------


def test_normal_response_returns_data_and_usage():
    p, _ = make(message([text('{"ok": true}')], usage=(101, 202)))
    r = p.complete_json(REQ)
    assert r == LLMResponse(data={"ok": True}, model="claude-opus-5-5", input_tokens=101,
                            output_tokens=202)


def test_skips_thinking_and_fallback_blocks_and_reports_served_model():
    content = [
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "fallback", "from": {"model": "claude-opus-5-5"},
         "to": {"model": "claude-opus-5"}, "trigger": {"type": "refusal"}},
        text('{"ok": false}'),
        text('["second block ignored"]'),
    ]
    p, _ = make(message(content, model="claude-opus-5"))
    r = p.complete_json(REQ)
    assert r.data == {"ok": False}
    assert r.model == "claude-opus-5"


def test_dataclasses_are_frozen():
    with pytest.raises(AttributeError):
        REQ.max_tokens = 1  # type: ignore[misc]
    r = LLMResponse(data={}, model="m", input_tokens=0, output_tokens=0)
    with pytest.raises(AttributeError):
        r.model = "x"  # type: ignore[misc]


# ---- failure mapping ---------------------------------------------------------------------

SDK_CASES = [
    (lambda: _status_err(anthropic.AuthenticationError, 401), LLMAuthError, "auth"),
    (lambda: _status_err(anthropic.PermissionDeniedError, 403), LLMAuthError, "auth"),
    (lambda: _status_err(anthropic.RateLimitError, 429), LLMRateLimited, "rate_limited"),
    (lambda: anthropic.APIConnectionError(message=f"{BODY_TEXT} {KEY}", request=_req()),
     LLMUnavailable, "unavailable"),
    (lambda: anthropic.APITimeoutError(request=_req()), LLMUnavailable, "unavailable"),
    (lambda: _status_err(anthropic.InternalServerError, 500), LLMUnavailable, "unavailable"),
    (lambda: _status_err(anthropic.InternalServerError, 503), LLMUnavailable, "unavailable"),
    (lambda: _status_err(anthropic.OverloadedError, 529), LLMUnavailable, "unavailable"),
    # Request-shape rejections (beta flag, schema, model name): their own category.
    (lambda: _status_err(anthropic.BadRequestError, 400), LLMRejected, "rejected"),
    (lambda: _status_err(anthropic.NotFoundError, 404), LLMRejected, "rejected"),
    (lambda: _status_err(anthropic.UnprocessableEntityError, 422), LLMRejected, "rejected"),
    (lambda: _status_err(anthropic.ConflictError, 409), LLMUnavailable, "unavailable"),
    (lambda: _status_err(anthropic.RequestTooLargeError, 413), LLMUnavailable, "unavailable"),
    (lambda: _status_err(anthropic.APIStatusError, 402), LLMUnavailable, "unavailable"),
]


def _assert_clean(exc: LLMError, category: str):
    assert exc.category == category
    assert str(exc) == category
    for leaked in (BODY_TEXT, KEY):
        assert leaked not in str(exc)
        assert leaked not in repr(exc)
        assert all(leaked not in str(a) for a in exc.args)
    # The SDK exception (which carries the body and request headers) is not reachable at all.
    assert exc.__context__ is None
    assert exc.__cause__ is None


@pytest.mark.parametrize("make_exc,expected,category", SDK_CASES)
def test_sdk_exception_mapping(make_exc, expected, category):
    p, _ = make(make_exc())
    with pytest.raises(expected) as ei:
        p.complete_json(REQ)
    _assert_clean(ei.value, category)


RESPONSE_CASES = [
    (message([], stop_reason="refusal"), LLMRefused, "refused"),
    (message([text(f'{{"partial": "{BODY_TEXT}')], stop_reason="refusal"), LLMRefused,
     "refused"),
    (message([text('{"ok": tr')], stop_reason="max_tokens"), LLMTruncated, "truncated"),
    (message([text('{"ok": tr')], stop_reason="model_context_window_exceeded"),
     LLMTruncated, "truncated"),
    (message([]), LLMBadOutput, "bad_output"),
    (message([{"type": "thinking", "thinking": "", "signature": "s"}]), LLMBadOutput,
     "bad_output"),
    (message([text(f"not json {BODY_TEXT}")]), LLMBadOutput, "bad_output"),
    (message([text(f'["{BODY_TEXT}"]')]), LLMBadOutput, "bad_output"),
    (message([text('"just a string"')]), LLMBadOutput, "bad_output"),
]


@pytest.mark.parametrize("resp,expected,category", RESPONSE_CASES)
def test_response_mapping(resp, expected, category):
    p, _ = make(resp)
    with pytest.raises(expected) as ei:
        p.complete_json(REQ)
    exc = ei.value
    assert exc.category == category
    assert str(exc) == category
    assert BODY_TEXT not in repr(exc)
    assert exc.__cause__ is None
    assert exc.__context__ is None


@pytest.mark.parametrize(
    "stop_reason", ["pause_turn", "tool_use", "stop_sequence", "compaction", None]
)
def test_only_end_turn_is_success(stop_reason):
    p, _ = make(message([text('{"ok": true}')], stop_reason=stop_reason))
    with pytest.raises(LLMBadOutput) as ei:
        p.complete_json(REQ)
    assert ei.value.__context__ is None


def test_unknown_stop_reason_is_bad_output():
    msg = message([text('{"ok": true}')]).model_copy(update={"stop_reason": "brand_new"})
    p, _ = make(msg)
    with pytest.raises(LLMBadOutput):
        p.complete_json(REQ)


# ---- token accounting with usage.iterations ----------------------------------------------


def _iter(type_, inp, out, model="claude-opus-5-5"):
    entry = {"type": type_, "input_tokens": inp, "output_tokens": out,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
             "cache_creation": None}
    if type_ != "compaction":
        entry["model"] = model
    return entry


def _with_iterations(iterations, usage=(100, 30), model="claude-opus-5"):
    base = message([text('{"ok": true}')], model=model, usage=usage).model_dump(by_alias=True)
    base["usage"]["iterations"] = iterations
    return BetaMessage.model_validate(base)


def test_refused_attempt_plus_fallback_counts_both():
    msg = _with_iterations([
        _iter("message", 100, 5, "claude-opus-5-5"),
        _iter("fallback_message", 100, 30, "claude-opus-5"),
    ])
    p, _ = make(msg)
    r = p.complete_json(REQ)
    assert (r.input_tokens, r.output_tokens) == (200, 35)
    assert r.model == "claude-opus-5"


def test_iterations_absent_or_empty_uses_top_level():
    for its in (None, []):
        p, _ = make(_with_iterations(its, usage=(7, 9)))
        r = p.complete_json(REQ)
        assert (r.input_tokens, r.output_tokens) == (7, 9)


def test_iterations_ignore_other_types_and_never_go_below_top_level():
    msg = _with_iterations([
        _iter("compaction", 5000, 5000),
        _iter("advisor_message", 5000, 5000),
        _iter("message", 3, 4),
    ], usage=(50, 60))
    p, _ = make(msg)
    r = p.complete_json(REQ)
    assert (r.input_tokens, r.output_tokens) == (50, 60)


def test_iterations_tolerate_odd_entries():
    class Odd:
        type = "message"
        input_tokens = None
        output_tokens = "x"

    msg = _with_iterations(None, usage=(10, 20))
    odd_usage = msg.usage.model_copy(update={"iterations": [
        Odd(), object(), None, {"type": "message"},
        BetaMessage.model_validate(
            {**message([]).model_dump(), "usage": {"input_tokens": 0, "output_tokens": 0,
                                                   "iterations": [_iter("message", 15, 1)]}}
        ).usage.iterations[0],
    ]})
    p, _ = make(msg.model_copy(update={"usage": odd_usage}))
    r = p.complete_json(REQ)
    # Only the one well-formed entry counts: 15 > 10 input; 1 < 20 output.
    assert (r.input_tokens, r.output_tokens) == (15, 20)


def test_categories_fixed_on_classes():
    assert {c: c.category for c in (
        LLMNotConfigured, LLMAuthError, LLMRateLimited, LLMUnavailable, LLMRejected,
        LLMRefused, LLMTruncated, LLMBadOutput,
    )} == {
        LLMNotConfigured: "not_configured",
        LLMAuthError: "auth",
        LLMRateLimited: "rate_limited",
        LLMUnavailable: "unavailable",
        LLMRejected: "rejected",
        LLMRefused: "refused",
        LLMTruncated: "truncated",
        LLMBadOutput: "bad_output",
    }
    for c in (LLMNotConfigured, LLMAuthError, LLMRateLimited, LLMUnavailable, LLMRejected,
              LLMRefused, LLMTruncated, LLMBadOutput):
        assert issubclass(c, LLMError)
        assert str(c()) == c.category


# ---- repr / client construction ---------------------------------------------------------


def test_repr_does_not_leak_key():
    p, _ = make(message([text("{}")]))
    assert KEY not in repr(p)
    assert KEY not in str(p)
    assert "claude-opus-5-5" in repr(p)


class RecordingAnthropic:
    instances: list[dict] = []

    def __init__(self, **kwargs):
        RecordingAnthropic.instances.append(kwargs)


@pytest.fixture
def recorder(monkeypatch):
    RecordingAnthropic.instances = []
    monkeypatch.setattr(ap_mod.anthropic, "Anthropic", RecordingAnthropic)
    return RecordingAnthropic.instances


def test_builds_sdk_client_when_not_injected(recorder):
    p = AnthropicProvider(api_key=KEY, model="m", effort="low", timeout=42, max_retries=3)
    assert recorder == [{"api_key": KEY, "timeout": 42.0, "max_retries": 3}]
    assert KEY not in repr(p)


def test_injected_client_builds_no_sdk_client(recorder):
    make(message([text("{}")]))
    assert recorder == []


# ---- wire shape through the real SDK client (local mock transport, no network) -------------


def _real_client(handler):
    return anthropic.Anthropic(
        api_key=KEY, max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


def test_wire_request_through_installed_sdk():
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["beta"] = req.headers.get("anthropic-beta")
        seen["body"] = json.loads(req.content)
        return httpx2.Response(200, json=message([text('{"ok": true}')]).model_dump(
            mode="json", by_alias=True))

    p = AnthropicProvider(api_key=KEY, model="claude-opus-5-5", effort="high", timeout=300,
                          max_retries=0, client=_real_client(handler))
    assert p.complete_json(REQ).data == {"ok": True}
    assert seen["url"].startswith("https://api.anthropic.com/v1/messages")
    assert seen["beta"] == "server-side-fallback-2026-07-01"
    assert seen["body"] == {
        "model": "claude-opus-5-5",
        "max_tokens": 1234,
        "system": "sys prompt",
        "messages": [{"role": "user", "content": "user prompt"}],
        "output_config": {"effort": "high",
                          "format": {"type": "json_schema", "schema": SCHEMA}},
        "fallbacks": "default",
    }


@pytest.mark.parametrize(
    "status,expected",
    [(401, LLMAuthError), (403, LLMAuthError), (429, LLMRateLimited),
     (400, LLMRejected), (404, LLMRejected), (422, LLMRejected), (409, LLMUnavailable),
     (413, LLMUnavailable), (500, LLMUnavailable), (529, LLMUnavailable)],
)
def test_wire_status_mapping_through_installed_sdk(status, expected):
    def handler(req):
        return httpx2.Response(status, json={"type": "error", "error": {
            "type": "x", "message": f"{BODY_TEXT} {KEY}"}})

    p = AnthropicProvider(api_key=KEY, model="m", effort="high", timeout=300,
                          max_retries=0, client=_real_client(handler))
    with pytest.raises(expected) as ei:
        p.complete_json(REQ)
    _assert_clean(ei.value, expected.category)


def test_wire_connection_error_through_installed_sdk():
    def handler(req):
        raise httpx2.ConnectError(f"{BODY_TEXT} {KEY}", request=req)

    p = AnthropicProvider(api_key=KEY, model="m", effort="high", timeout=300,
                          max_retries=0, client=_real_client(handler))
    with pytest.raises(LLMUnavailable) as ei:
        p.complete_json(REQ)
    _assert_clean(ei.value, "unavailable")


# ---- get_provider -------------------------------------------------------------------------


def _settings(**kw):
    return Settings(_env_file=None, **kw)


@pytest.mark.parametrize(
    "kw",
    [
        {"anthropic_api_key": None},
        {"anthropic_api_key": ""},
        {"anthropic_api_key": "   "},
        {"anthropic_api_key": KEY, "ai_provider": "openai"},
        {"anthropic_api_key": KEY, "ai_provider": ""},
        {"anthropic_api_key": KEY, "ai_provider": "Anthropic"},
    ],
)
def test_get_provider_not_configured(recorder, kw):
    with pytest.raises(LLMNotConfigured) as ei:
        get_provider(_settings(**kw))
    assert str(ei.value) == "not_configured"
    assert KEY not in repr(ei.value)
    assert recorder == []


def test_get_provider_builds_anthropic(recorder):
    s = _settings(anthropic_api_key=KEY, ai_model="claude-x", ai_effort="medium",
                  ai_timeout_seconds=77, ai_max_retries=4)
    p = get_provider(s)
    assert isinstance(p, AnthropicProvider)
    assert recorder == [{"api_key": KEY, "timeout": 77.0, "max_retries": 4}]
    assert p.model == "claude-x"
    assert p.effort == "medium"


def test_settings_defaults():
    s = _settings()
    assert s.ai_provider == "anthropic"
    assert s.ai_model == "claude-opus-5-5"
    assert s.ai_effort == "high"
    assert s.anthropic_api_key is None
    assert s.ai_max_output_tokens == 16000
    assert s.ai_timeout_seconds == 300
    assert s.ai_max_retries == 1
    assert s.ai_max_input_chars == 120_000
    assert s.ai_max_ai_findings == 15
    assert s.ai_monthly_token_cap == 5_000_000
    assert s.review_wait_seconds == 900


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_ai_effort_accepts_levels(effort):
    assert _settings(ai_effort=effort).ai_effort == effort


@pytest.mark.parametrize("effort", ["hihg", "HIGH", "", "none"])
def test_ai_effort_rejects_typos(effort, monkeypatch):
    with pytest.raises(pydantic.ValidationError):
        _settings(ai_effort=effort)
    monkeypatch.setenv("AI_EFFORT", effort)
    with pytest.raises(pydantic.ValidationError):
        _settings()


def test_anthropic_api_key_from_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    assert _settings().anthropic_api_key == KEY


# ---- autouse guard ------------------------------------------------------------------------


def test_guard_blocks_unoverridden_get_provider():
    with pytest.raises(AssertionError, match="real provider requested in a test"):
        provider_mod.get_provider(_settings(anthropic_api_key=KEY))


def test_guard_can_be_overridden(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(provider_mod, "get_provider", lambda settings: sentinel)
    assert provider_mod.get_provider(_settings()) is sentinel
