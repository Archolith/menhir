"""ModelSize.small routing to a configured small model.

Graphiti marks cheap mechanical operations ModelSize.small, but menhir built LLMConfig
with only `model=`, so every "small" call went to the full extraction model. These tests
drive the patched `_generate_response` with a fake client bearing `model`/`small_model`
attributes and assert which model reaches the wire.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("graphiti_core")

from graphiti_core.llm_client.config import ModelSize  # noqa: E402
from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient  # noqa: E402

from menhir.infrastructure.graphiti_llm_patches import (  # noqa: E402
    _patch_graphiti_openai_generic_client,
)

pytestmark = pytest.mark.unit

SUPPORTED_PROMPT = "extract_edges.extract_timestamps"
DEDUPE_PROMPT = "dedupe_edges.resolve_edge"


@pytest.fixture(autouse=True)
def _ensure_patched():
    _patch_graphiti_openai_generic_client(OpenAIGenericClient)
    yield


class _FakeGraphitiLLMClient:
    """A fake self for the patched OpenAI method: `model`/`small_model` attributes."""

    def __init__(self, *, small_model: str | None) -> None:
        self.model = "full-extraction-model"
        self.small_model = small_model
        self.temperature = 0.0
        self.max_tokens = 256
        self.backup_base_url = "http://example.invalid/v1"
        self.calls: list[dict[str, Any]] = []

    def _clean_input(self, content: Any) -> str:
        return str(content)

    def _wire_client(self) -> SimpleNamespace:
        async def create(**kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                status_code=200,
                id="fake",
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            )

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


async def _selected_model(
    *, model_size: Any, prompt_name: str, small_model: str | None
) -> str:
    fake = _FakeGraphitiLLMClient(small_model=small_model)
    fake.client = fake._wire_client()
    messages = [SimpleNamespace(role="user", content="extract this")]
    await OpenAIGenericClient._generate_response(
        fake, messages, None, max_tokens=32, model_size=model_size, prompt_name=prompt_name
    )
    assert len(fake.calls) == 1
    return fake.calls[0]["model"]


@pytest.mark.asyncio
async def test_small_size_allowlisted_prompt_configured_small_model_routes_small() -> None:
    model = await _selected_model(
        model_size=ModelSize.small, prompt_name=SUPPORTED_PROMPT, small_model="mini-model"
    )
    assert model == "mini-model"


@pytest.mark.asyncio
async def test_small_size_dedupe_prompt_not_in_default_allowlist_routes_full() -> None:
    model = await _selected_model(
        model_size=ModelSize.small, prompt_name=DEDUPE_PROMPT, small_model="mini-model"
    )
    assert model == "full-extraction-model"


@pytest.mark.asyncio
async def test_small_size_no_small_model_configured_routes_full() -> None:
    model = await _selected_model(
        model_size=ModelSize.small, prompt_name=SUPPORTED_PROMPT, small_model="",
    )
    assert model == "full-extraction-model"


@pytest.mark.asyncio
async def test_medium_size_allowlisted_prompt_routes_full() -> None:
    model = await _selected_model(
        model_size=ModelSize.medium, prompt_name=SUPPORTED_PROMPT, small_model="mini-model"
    )
    assert model == "full-extraction-model"


@pytest.mark.asyncio
async def test_missing_small_model_attribute_raises_instead_of_billing_the_full_model() -> None:
    """A client with no `small_model` at all is a bound-to-the-wrong-class bug, not a config.

    graphiti's LLMClient.__init__ always assigns small_model. Treating its absence as "no
    small tier configured" would silently bill every small-tier call to the full model while
    MENHIR_GRAPHITI_SMALL_MODEL looks applied -- the failure would show up as a cost report,
    never as an error.
    """
    fake = _FakeGraphitiLLMClient(small_model=None)
    del fake.small_model
    fake.client = fake._wire_client()
    messages = [SimpleNamespace(role="user", content="extract this")]
    with pytest.raises(AttributeError, match="small_model"):
        await OpenAIGenericClient._generate_response(
            fake, messages, None, max_tokens=32,
            model_size=ModelSize.small, prompt_name=SUPPORTED_PROMPT,
        )
    assert fake.calls == []


@pytest.mark.asyncio
async def test_env_override_routes_dedupe_small_and_timestamps_full(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "MENHIR_GRAPHITI_SMALL_MODEL_PROMPTS", f" , {DEDUPE_PROMPT}, "
    )
    dedupe = await _selected_model(
        model_size=ModelSize.small, prompt_name=DEDUPE_PROMPT, small_model="mini-model"
    )
    timestamps = await _selected_model(
        model_size=ModelSize.small, prompt_name=SUPPORTED_PROMPT, small_model="mini-model"
    )
    assert dedupe == "mini-model"
    assert timestamps == "full-extraction-model"
