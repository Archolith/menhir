"""One usage event per chat call.

`OpenAIStyleChatBackend.create_chat_completion` opens its own usage event around the
request, but the default client factory returned `_InstrumentedAsyncOpenAI`, whose
`chat.completions.create` opens a SECOND event around the same physical request. Two
`llm_usage_events` rows with distinct call_ids and byte-identical token counts per
physical call, and the per-episode budget counter read both.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.config import MemorySettings
from menhir.infrastructure.observability import (
    LLMUsageEvent,
    _InstrumentedAsyncOpenAI,
    build_async_openai_client,
    set_llm_usage_callback,
    reset_llm_usage_callback,
)
from menhir.infrastructure.providers import (
    OpenAIStyleChatBackend,
    ProviderConfig,
    ProviderKind,
    ProviderRuntimeDependencies,
    build_raw_async_openai_client,
)
import menhir.infrastructure.providers as providers

pytestmark = pytest.mark.unit


class _Response:
    def __init__(self, content: str = "ok") -> None:
        self.choices = [SimpleNamespace(message=SimpleNamespace(content=content))]
        self.usage = SimpleNamespace(prompt_tokens=3, completion_tokens=4, total_tokens=7)


class _FakeClient:
    def __init__(self) -> None:
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **_kwargs) -> _Response:
        return _Response()


def _fake_factory(**_kwargs: Any) -> _FakeClient:
    """The raw/OpenAI-compatible seam: builds a client with NO instrumentation."""
    return _FakeClient()


def _backend() -> OpenAIStyleChatBackend:
    provider = ProviderConfig(
        kind=ProviderKind.LOCAL,
        base_url="http://localhost:1234/v1",
        api_key="k",
        chat_model="test-model",
    )
    return OpenAIStyleChatBackend(
        provider=provider,
        settings=MemorySettings(),
        dependencies=ProviderRuntimeDependencies(openai_client_factory=_fake_factory),
    )


@pytest.fixture(autouse=True)
def _reset_cache():
    providers.reset_client_cache()
    yield
    providers.reset_client_cache()


def test_default_openai_client_factory_is_the_named_raw_factory() -> None:
    deps = ProviderRuntimeDependencies()
    assert deps.openai_client_factory is build_raw_async_openai_client
    assert getattr(build_raw_async_openai_client, "__name__", "") == "build_raw_async_openai_client"


@pytest.mark.asyncio
async def test_one_create_chat_completion_announces_one_usage_call() -> None:
    events: list[Any] = []
    token = set_llm_usage_callback(events.append)
    try:
        result = await _backend().create_chat_completion(
            system_prompt="sys",
            user_prompt="user",
            operation="compression",
            max_tokens=16,
            temperature=0.0,
        )
    finally:
        reset_llm_usage_callback(token)

    assert result == "ok"
    call_ids = {event.call_id for event in events}
    assert len(call_ids) == 1, (
        f"expected exactly ONE usage call announced, got {len(call_ids)} "
        f"distinct call_ids over {len(events)} events: {events}"
    )


def test_raw_factory_returns_unwrapper_client() -> None:
    client = build_raw_async_openai_client(
        base_url="http://localhost:1234/v1",
        api_key="k",
        settings=MemorySettings(),
    )
    assert not isinstance(client, _InstrumentedAsyncOpenAI)


def test_instrumented_false_with_embedding_cache_raises() -> None:
    with pytest.raises(ValueError):
        build_async_openai_client(
            base_url="http://localhost:1234/v1",
            api_key="k",
            settings=MemorySettings(),
            embedding_cache=object(),
            instrumented=False,
        )


def test_default_factory_is_still_instrumented() -> None:
    client = build_async_openai_client(
        base_url="http://localhost:1234/v1",
        api_key="k",
        settings=MemorySettings(),
    )
    assert isinstance(client, _InstrumentedAsyncOpenAI)
