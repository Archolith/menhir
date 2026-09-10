"""Reasoning suppression on the binary judgments (plan item 1.9).

`identity_judgment` (SAME/DIFFERENT) and `contradiction_check` (CONFLICT/CLEAR) answer with a
single token inside max_tokens=64. A reasoning model spends that budget on thought it has
nowhere to put, and can exhaust it before emitting the verdict -- which the identity judge
reads as "no confirmation" and routes to conflict.

Two independent gates, tested independently: the CALL SITE declares the prompt is
reasoning-free, and the OPERATOR flag decides whether the backend acts on that. Default off
means the request is byte-identical to before the parameter existed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.config import MemorySettings
from menhir.infrastructure import providers as providers_module
from menhir.infrastructure.llm import LLMAdapter
from menhir.infrastructure.providers import (
    OpenAIStyleChatBackend,
    ProviderConfig,
    ProviderKind,
    ProviderRuntimeDependencies,
)

pytestmark = pytest.mark.unit


@dataclass
class _RecordingBackend:
    """Stands in for a ChatBackend, capturing the kwargs the adapter sends."""

    reply: str = "SAME"
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def create_chat_completion(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return self.reply


def _adapter(backend: _RecordingBackend) -> LLMAdapter:
    return LLMAdapter(
        base_url="http://example.invalid/v1", api_key="k",
        chat_model="test-model", embed_model="e", backend=backend,
    )


# --------------------------------------------------------------------------------------
# The call sites declare intent
# --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_identity_judgment_declares_reasoning_unnecessary() -> None:
    backend = _RecordingBackend(reply="SAME")
    result = await _adapter(backend).confirm_same_entity(
        name_a="NYC", content_a="a city", name_b="New York City", content_b="a city",
    )
    assert result is True
    assert backend.calls[0]["disable_reasoning"] is True


@pytest.mark.asyncio
async def test_contradiction_check_declares_reasoning_unnecessary() -> None:
    backend = _RecordingBackend(reply="CLEAR")
    result = await _adapter(backend).confirm_contradiction(
        name_a="A", content_a="x", name_b="B", content_b="y",
    )
    assert result is False
    assert backend.calls[0]["disable_reasoning"] is True


@pytest.mark.asyncio
async def test_sampling_dependent_calls_do_not_declare_it() -> None:
    """The k-sample path depends on sampling diversity; it must not be swept up by this."""
    backend = _RecordingBackend(reply='{"labels": []}')
    await _adapter(backend).classify_shadow_context("episode", [])
    assert backend.calls[0].get("disable_reasoning", False) is False


# --------------------------------------------------------------------------------------
# The backend decides whether to act on it
# --------------------------------------------------------------------------------------

class _FakeCompletions:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    async def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="SAME"))],
            usage=None,
        )


def _backend(*, base_url: str, opted_in: bool) -> tuple[OpenAIStyleChatBackend, _FakeCompletions]:
    completions = _FakeCompletions()
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    settings = MemorySettings(binary_judgment_disable_reasoning=opted_in)
    backend = OpenAIStyleChatBackend(
        provider=ProviderConfig(
            kind=ProviderKind.OPENAI, base_url=base_url, api_key="k",
            chat_model="m", embed_model="e",
        ),
        settings=settings,
        dependencies=ProviderRuntimeDependencies(
            openai_client_factory=lambda **_kw: client,
        ),
    )
    return backend, completions


async def _run(backend: OpenAIStyleChatBackend) -> None:
    await backend.create_chat_completion(
        system_prompt="s", user_prompt="u", operation="identity_judgment",
        max_tokens=64, temperature=0.0, disable_reasoning=True,
    )


@pytest.fixture(autouse=True)
def _clear_caches():
    providers_module._openai_client_cache.clear()
    providers_module._reasoning_unsupported_warned.clear()
    yield
    providers_module._openai_client_cache.clear()
    providers_module._reasoning_unsupported_warned.clear()


@pytest.mark.asyncio
async def test_opted_in_openrouter_suppresses_reasoning() -> None:
    backend, completions = _backend(base_url="https://openrouter.ai/api/v1", opted_in=True)
    await _run(backend)
    assert completions.kwargs["extra_body"] == {"reasoning": {"enabled": False}}


@pytest.mark.asyncio
async def test_opted_in_does_not_suppress_a_call_that_never_asked() -> None:
    """The operator flag must not become a global switch.

    Both gates are required. If the backend acted on the flag alone, opting in would strip
    reasoning from EVERY call it serves -- including the k-sample consolidation path, whose
    self-consistency depends on sampling diversity, and the shadow classifier. Those call
    sites deliberately do not pass disable_reasoning; honoring the flag anyway would silently
    change what they do.
    """
    backend, completions = _backend(base_url="https://openrouter.ai/api/v1", opted_in=True)
    await backend.create_chat_completion(
        system_prompt="s", user_prompt="u", operation="personal_memory_consolidation",
        max_tokens=2048, temperature=0.7,
    )
    assert "extra_body" not in completions.kwargs


@pytest.mark.asyncio
async def test_not_opted_in_sends_an_unchanged_request() -> None:
    backend, completions = _backend(base_url="https://openrouter.ai/api/v1", opted_in=False)
    await _run(backend)
    assert "extra_body" not in completions.kwargs


@pytest.mark.asyncio
async def test_unsupported_endpoint_is_not_sent_the_field_and_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """api.openai.com REJECTS an unknown `reasoning` field, so it must never be sent there.

    Dropping it silently would be the same failure shape as a mis-set small_model: the
    operator sets the flag, sees no error, and gets no saving.
    """
    backend, completions = _backend(base_url="https://api.openai.com/v1", opted_in=True)
    with caplog.at_level("WARNING"):
        await _run(backend)
        await _run(backend)
    assert "extra_body" not in completions.kwargs
    warnings = [r for r in caplog.records if "disable_reasoning requested" in r.getMessage()]
    assert len(warnings) == 1, "the warning must fire once per endpoint, not once per call"
