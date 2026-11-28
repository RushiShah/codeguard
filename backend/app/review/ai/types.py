"""Provider-agnostic value types and failures for the AI review stage."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class LLMRequest:
    """One JSON-producing completion: ``schema`` is the JSON Schema the reply must match."""

    system: str
    user: str
    schema: dict
    max_tokens: int


@dataclass(frozen=True)
class LLMResponse:
    """A parsed JSON object reply. ``model`` is the model that actually served it."""

    data: dict
    model: str
    input_tokens: int
    output_tokens: int


@runtime_checkable
class LLMProvider(Protocol):
    name: str

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        """The reply as a JSON object; raises an ``LLMError`` subclass on any failure."""
        ...


class LLMError(Exception):
    """An AI failure. ``category`` is a fixed class-level string and the only text ever
    stored or shown for the failure; the message is always the category, never response
    bodies, headers or credentials."""

    category: str = "error"

    def __init__(self) -> None:
        super().__init__(self.category)

    def __str__(self) -> str:
        return self.category


class LLMNotConfigured(LLMError):
    category = "not_configured"


class LLMAuthError(LLMError):
    category = "auth"


class LLMRateLimited(LLMError):
    category = "rate_limited"


class LLMUnavailable(LLMError):
    """Network, timeout, 5xx/overloaded, or another non-shape API status (402/409/413/...)."""

    category = "unavailable"


class LLMRejected(LLMError):
    """The API rejected the request's shape (400/404/422: e.g. a beta flag, the output
    schema or the model name), as opposed to an outage."""

    category = "rejected"


class LLMRefused(LLMError):
    category = "refused"


class LLMTruncated(LLMError):
    """The reply was cut off (``max_tokens`` or the context window)."""

    category = "truncated"


class LLMBadOutput(LLMError):
    """No text block, invalid JSON, or JSON that is not an object."""

    category = "bad_output"
