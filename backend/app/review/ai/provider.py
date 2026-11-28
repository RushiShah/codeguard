"""Provider factory for the AI review stage."""

from app.config import Settings
from app.review.ai.anthropic_provider import AnthropicProvider
from app.review.ai.types import LLMNotConfigured, LLMProvider


def get_provider(settings: Settings) -> LLMProvider:
    """The configured provider; ``LLMNotConfigured`` when the provider is not
    ``"anthropic"`` or the API key is missing or blank (no client is built then).

    Callers must look this up at call time (``provider.get_provider(...)`` via the module,
    not ``from ... import get_provider``) so the test suite's autouse guard, which replaces
    the module attribute, applies to them.
    """
    key = (settings.anthropic_api_key or "").strip()
    if settings.ai_provider != "anthropic" or not key:
        raise LLMNotConfigured()
    return AnthropicProvider(
        api_key=key,
        model=settings.ai_model,
        effort=settings.ai_effort,
        timeout=settings.ai_timeout_seconds,
        max_retries=settings.ai_max_retries,
    )
