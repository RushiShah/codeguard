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
    LLMRateLimited,
    LLMRefused,
    LLMRequest,
    LLMResponse,
    LLMTruncated,
    LLMUnavailable,
)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_TRUNCATED = frozenset({"max_tokens", "model_context_window_exceeded"})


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
        # Typed SDK classes only; the SDK exception (body, headers) is never chained.
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
            raise LLMAuthError() from None
        except anthropic.RateLimitError:
            raise LLMRateLimited() from None
        except anthropic.AnthropicError:
            # Connection/timeout, 5xx/overloaded, and any other status (400/404/422/...).
            raise LLMUnavailable() from None

        # Branch on stop_reason before reading content (refusals can carry partial output).
        if msg.stop_reason == "refusal":
            raise LLMRefused()
        if msg.stop_reason in _TRUNCATED:
            raise LLMTruncated()
        raw = next((b.text for b in msg.content if b.type == "text"), None)
        if raw is None:
            raise LLMBadOutput()
        try:
            data = json.loads(raw)
        except ValueError:
            raise LLMBadOutput() from None
        if not isinstance(data, dict):
            raise LLMBadOutput()
        return LLMResponse(
            data=data,
            model=msg.model,
            input_tokens=msg.usage.input_tokens,
            output_tokens=msg.usage.output_tokens,
        )
