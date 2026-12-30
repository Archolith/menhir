"""Menhir builds Graphiti 1.0.1 with its own model runtime, never Graphiti's defaults."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("graphiti_core")

import graphiti_core.graphiti as graphiti_module  # noqa: E402
from graphiti_core.driver.driver import GraphDriver  # noqa: E402
from graphiti_core.prompts.models import Message  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from menhir.config import MemorySettings  # noqa: E402
from menhir.infrastructure.graphiti_client import GraphitiClient  # noqa: E402
from menhir.infrastructure.graphiti_disabled_clients import (  # noqa: E402
    DisabledCrossEncoder,
    DisabledLLMClient,
)
from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient  # noqa: E402
from menhir.infrastructure.providers import ProviderConfig  # noqa: E402

pytestmark = pytest.mark.unit


class _Reply(BaseModel):
    value: str = ""


class _Completions:
    """Fake ``chat.completions`` that records requests and replays ``finish_reasons``."""

    def __init__(self, finish_reasons: list[str] | None = None) -> None:
        self.calls: list[dict] = []
        self._finish = list(finish_reasons or [])

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        finish = self._finish.pop(0) if self._finish else "stop"
        message = SimpleNamespace(content='{"value": "ok"}')
        choice = SimpleNamespace(message=message, finish_reason=finish)
        return SimpleNamespace(id="r1", status_code=200, choices=[choice])


def _adapter(model: str, completions: _Completions, **kwargs) -> MenhirOpenAIGenericClient:
    from graphiti_core.llm_client.config import LLMConfig

    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return MenhirOpenAIGenericClient(
        config=LLMConfig(model=model, temperature=0), client=client, max_tokens=1000, **kwargs
    )


def _messages() -> list[Message]:
    return [Message(role="system", content="sys"), Message(role="user", content="hi")]


@pytest.fixture
def _no_openai_key(monkeypatch):
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GRAPHITI_TELEMETRY_ENABLED", "false")


@pytest.fixture
def _no_graphiti_defaults(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("Graphiti built its own default OpenAI client")

    monkeypatch.setattr(graphiti_module, "_default_llm_runtime", _boom)
    monkeypatch.setattr(graphiti_module, "OpenAIRerankerClient", _boom)


def _build(**kwargs) -> GraphitiClient:
    return GraphitiClient.from_settings_with_capabilities(
        MemorySettings(), graph_driver=Mock(spec=GraphDriver), **kwargs
    )


def test_disabled_llm_builds_without_a_key_and_fails_after_one_attempt(
    _no_openai_key, _no_graphiti_defaults
) -> None:
    import asyncio

    client = _build(llm_enabled=False)

    assert client.llm_client_ref is None
    inert = client.client.llm_runtime.client
    assert isinstance(inert, DisabledLLMClient)
    attempts: list[int] = []
    original = inert._generate_response

    async def counted(*a, **k):
        attempts.append(1)
        return await original(*a, **k)

    inert._generate_response = counted  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="Graphiti LLM is disabled"):
        asyncio.run(inert.generate_response(_messages(), model=None))
    assert attempts == [1]


def test_disabled_reranker_builds_without_a_key_and_rank_raises(
    _no_openai_key, _no_graphiti_defaults
) -> None:
    import asyncio

    client = _build(reranker_enabled=False)

    assert client.reranker_ref is None
    inert = client.client.cross_encoder
    assert isinstance(inert, DisabledCrossEncoder)
    assert inert  # truthy, so Graphiti keeps it instead of building a default
    with pytest.raises(RuntimeError, match="Graphiti reranker is disabled"):
        asyncio.run(inert.rank("q", ["a"]))


def test_enabled_build_wires_runtime_model_dedupe_and_caching(
    _no_openai_key, _no_graphiti_defaults
) -> None:
    settings = MemorySettings()
    client = _build()

    native = client.client
    assert native.batch_edge_dedupe is True
    assert native.llm_runtime.model.id == ProviderConfig.for_graphiti_llm(settings).chat_model
    assert native.llm_client is client.llm_client_ref
    assert client.llm_client_ref.prompt_caching is True


@pytest.mark.asyncio
async def test_gpt6_request_carries_no_prompt_cache_options() -> None:
    completions = _Completions()
    llm = _adapter("gpt-6-luna", completions)
    await llm.generate_response(_messages(), response_model=_Reply)
    assert "prompt_cache_options" not in str(completions.calls[0].get("extra_body"))

    off = _Completions()
    await _adapter("gpt-6-luna", off, prompt_caching=False).generate_response(
        _messages(), response_model=_Reply
    )
    assert "prompt_cache_options" in str(off.calls[0].get("extra_body"))


@pytest.mark.asyncio
async def test_length_finish_reason_escalates_max_tokens_on_retry() -> None:
    completions = _Completions(["length", "stop"])
    llm = _adapter("chat-model", completions)

    out = await llm.generate_response(_messages(), response_model=_Reply)

    assert out == {"value": "ok"}
    assert len(completions.calls) == 2
    assert completions.calls[0]["max_tokens"] == 1000
    assert completions.calls[1]["max_tokens"] == 2000


@pytest.mark.asyncio
async def test_per_call_model_reaches_the_request() -> None:
    completions = _Completions()
    llm = _adapter("client-model", completions)

    await llm.generate_response(_messages(), response_model=_Reply, model="routed-model")
    await llm.generate_response(_messages(), response_model=_Reply)

    assert completions.calls[0]["model"] == "routed-model"
    assert completions.calls[1]["model"] == "client-model"


def test_receipt_chat_model_is_the_model_requests_really_use(
    _no_openai_key, _no_graphiti_defaults
) -> None:
    from menhir.infrastructure.graphiti_receipt_fields import chat_model_name

    client = _build()

    used = client.client.llm_runtime.model.id
    assert used
    assert chat_model_name(client) == used


def test_receipt_chat_model_is_none_for_a_disabled_model_client(
    _no_openai_key, _no_graphiti_defaults
) -> None:
    from menhir.infrastructure.graphiti_receipt_fields import chat_model_name

    assert chat_model_name(_build(llm_enabled=False)) is None


def test_prompt_bundle_digest_is_readable_and_covers_extract_nodes(monkeypatch) -> None:
    import hashlib
    import json
    from pathlib import Path

    import graphiti_core.prompts as prompts
    from menhir.infrastructure import graphiti_receipt_fields as receipt

    receipt._prompt_bundle_sha256.cache_clear()
    try:
        digest = receipt._prompt_bundle_sha256()
        unreadable = hashlib.sha256(
            json.dumps({"prompts": "unreadable"}, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        assert digest != unreadable
        # It covers extract_nodes.py: a change to that file's bytes changes the digest.
        root = Path(prompts.__file__).parent
        assert (root / "extract_nodes.py").is_file()
        real_read = Path.read_bytes

        def read_bytes(self):
            data = real_read(self)
            return data + b"#" if self.name == "extract_nodes.py" else data

        monkeypatch.setattr(Path, "read_bytes", read_bytes)
        receipt._prompt_bundle_sha256.cache_clear()
        assert receipt._prompt_bundle_sha256() != digest
    finally:
        monkeypatch.undo()
        receipt._prompt_bundle_sha256.cache_clear()
