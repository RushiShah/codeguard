"""Shared fakes for the AI review tests. No real provider is ever built here."""

import pytest

from app.review.ai.types import LLMRequest, LLMResponse


class FakeProvider:
    """Records every request; returns ``response`` or raises ``error`` (an exception
    instance, any type) on each call."""

    name = "fake"

    def __init__(self, response: LLMResponse | None = None, error: BaseException | None = None):
        self.response = response
        self.error = error
        self.requests: list[LLMRequest] = []
        self.factory_calls = 0

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        assert self.response is not None, "FakeProvider has no response configured"
        return self.response

    def factory(self, settings) -> "FakeProvider":
        """Use as ``provider_factory``: counts calls and returns this fake."""
        self.factory_calls += 1
        return self


@pytest.fixture
def fake_provider() -> FakeProvider:
    return FakeProvider()
