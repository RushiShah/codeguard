"""Anthropic Messages API implementation of ``LLMProvider``.

Request shape (anthropic SDK 2.x, beta Messages endpoint): structured outputs through
``output_config.format`` (``json_schema``), depth through ``output_config.effort``, and
server-side refusal fallbacks through ``fallbacks="default"`` under the
``server-side-fallback-2026-07-01`` beta. Nothing else is sent: no sampling parameters,
no ``thinking`` (always adaptive on claude-opus-5-5), no ``tool_choice``, no prefill.
"""

import json

import anthropic

from app.review.ai.types import (
    LLMAuthError,
    LLMBadOutput,
    LLMError,
    LLMRateLimited,
    LLMRefused,
    LLMRejected,
    LLMRequest,
    LLMResponse,
    LLMTruncated,
    LLMUnavailable,
)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_TRUNCATED = frozenset({"max_tokens", "model_context_window_exceeded"})
_BILLED_ITERATIONS = frozenset({"message", "fallback_message"})


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        model: str,
        effort: str,
        timeout: float,
        max_retries: int,
        *,
        client=None,
    ) -> None:
        self.model = model
        self.effort = effort
        # The key goes only to the SDK client; it is never kept on this object.
        if client is None:
            client = anthropic.Anthropic(
                api_key=api_key, timeout=float(timeout), max_retries=max_retries
            )
        self._client = client

    def __repr__(self) -> str:
        return f"AnthropicProvider(model={self.model!r}, effort={self.effort!r})"

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        # The mapped failure is raised after the except block so that neither __cause__
        # nor __context__ references the SDK exception (its body and request headers).
        failure: LLMError | None = None
        try:
            msg = self._client.beta.messages.create(
                model=self.model,
                max_tokens=request.max_tokens,
                system=request.system,
                messages=[{"role": "user", "content": request.user}],
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": request.schema},
                },
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        # Typed SDK classes only.
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
            failure = LLMAuthError()
        except anthropic.RateLimitError:
            failure = LLMRateLimited()
        except (anthropic.BadRequestError, anthropic.NotFoundError,
                anthropic.UnprocessableEntityError):
            # 400/404/422: the request's shape was refused (beta flag, schema, model).
            failure = LLMRejected()
        except anthropic.AnthropicError:
            # Connection/timeout, 5xx/overloaded, and any other status (402/409/413/...).
            failure = LLMUnavailable()
        if failure is not None:
            raise failure

        # Branch on stop_reason before reading content (refusals can carry partial output).
        if msg.stop_reason == "refusal":
            raise LLMRefused()
        if msg.stop_reason in _TRUNCATED:
            raise LLMTruncated()
        if msg.stop_reason != "end_turn":
            # pause_turn, tool_use, stop_sequence, compaction, None or unknown: not a
            # complete structured reply.
            raise LLMBadOutput()
        raw = next((b.text for b in msg.content if b.type == "text"), None)
        if raw is None:
            raise LLMBadOutput()
        data = _parse_json(raw)
        if not isinstance(data, dict):
            raise LLMBadOutput()
        input_tokens, output_tokens = _token_usage(msg.usage)
        return LLMResponse(
            data=data, model=msg.model, input_tokens=input_tokens, output_tokens=output_tokens
        )


_INVALID = object()


def _parse_json(raw: str):
    """Parsed JSON, or ``LLMBadOutput`` raised outside the except block (no chained
    decoder error carrying the reply text)."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = _INVALID
    if data is _INVALID:
        raise LLMBadOutput()
    return data


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _token_usage(usage) -> tuple[int, int]:
    """(input, output) tokens. With server-side fallbacks the top-level usage covers only
    the attempt that produced the reply; ``usage.iterations`` has one ``message`` entry per
    requested-model attempt (a refused one included) and one ``fallback_message`` per
    fallback attempt. Sum those, ignoring malformed entries, and never report less than
    the top-level figure."""
    top_in = _count(getattr(usage, "input_tokens", 0))
    top_out = _count(getattr(usage, "output_tokens", 0))
    iterations = getattr(usage, "iterations", None)
    if not isinstance(iterations, (list, tuple)):
        return top_in, top_out
    sum_in = sum_out = 0
    for entry in iterations:
        if getattr(entry, "type", None) not in _BILLED_ITERATIONS:
            continue
        sum_in += _count(getattr(entry, "input_tokens", 0))
        sum_out += _count(getattr(entry, "output_tokens", 0))
    return max(top_in, sum_in), max(top_out, sum_out)
