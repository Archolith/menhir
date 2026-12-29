"""Shared test doubles: a real ``GraphitiClients`` around a fake model client (Graphiti 1.0.1)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

from graphiti_core.cross_encoder.client import CrossEncoderClient
from graphiti_core.driver.driver import GraphDriver
from graphiti_core.embedder.client import EmbedderClient
from graphiti_core.graphiti_types import GraphitiClients
from graphiti_core.llm_client import LLMClient, LLMRuntime, LLMTransport
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.tracer import Tracer

FAKE_MODEL = "fake-model"


class FakeLLMClient(LLMClient):
    """``LLMClient`` that answers every request from ``reply`` and records the calls.

    ``reply`` is a payload or a callable ``(messages, response_model) -> payload``. The
    base ``generate_response`` runs, so the 1.0.1 prompt framing and retry wrapper apply.
    """

    def __init__(self, reply: Any = None, *, model: str = FAKE_MODEL) -> None:
        super().__init__(LLMConfig(model=model))
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    async def _generate_response(
        self,
        messages: list[Any],
        response_model: Any = None,
        max_tokens: int = 0,
        model_size: Any = None,
        *,
        model: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        self.calls.append(
            {"messages": messages, "response_model": response_model, "model": model}
        )
        reply = self.reply
        return reply(messages, response_model) if callable(reply) else reply


def make_clients(
    llm_client: LLMClient | None = None,
    *,
    model: str = FAKE_MODEL,
    reply: Any = None,
    **extra: Any,
) -> GraphitiClients:
    """A real ``GraphitiClients`` whose runtime routes everything to ``llm_client``."""
    llm_client = llm_client if llm_client is not None else FakeLLMClient(reply, model=model)
    runtime = LLMRuntime(model=LLMTransport(llm_client, models=[model]).model(model))
    return GraphitiClients(
        driver=Mock(spec=GraphDriver),
        embedder=Mock(spec=EmbedderClient),
        cross_encoder=Mock(spec=CrossEncoderClient),
        tracer=Mock(spec=Tracer),
        llm_runtime=runtime,
        **extra,
    )


def scripted(replies: list[Any]) -> Callable[[list[Any], Any], Any]:
    """A ``reply`` callable that returns ``replies`` in order, repeating the last."""
    items = list(replies)

    def _next(_messages: list[Any], _response_model: Any) -> Any:
        return items.pop(0) if len(items) > 1 else items[0]

    return _next
