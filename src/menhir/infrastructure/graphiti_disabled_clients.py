"""Inert Graphiti model and reranker clients for degraded startup.

Graphiti 1.0.1 builds a default OpenAI model client when ``llm_runtime`` is None and a
default OpenAI reranker when ``cross_encoder`` is falsy. Both need an API key and open an
HTTP client. Menhir passes these instead when a collaborator is disabled: they are truthy,
need no key, open no connection, and raise a plain ``RuntimeError`` that Graphiti's retry
wrapper does not retry (so exactly one attempt).
"""

from __future__ import annotations

from typing import Any

from graphiti_core.cross_encoder.client import CrossEncoderClient
from graphiti_core.llm_client.client import LLMClient
from graphiti_core.llm_client.config import DEFAULT_MAX_TOKENS, LLMConfig, ModelSize
from graphiti_core.prompts.models import Message
from pydantic import BaseModel

#: Model id of the inert runtime; never sent anywhere.
DISABLED_LLM_MODEL = "menhir-llm-disabled"


class DisabledLLMClient(LLMClient):
    """Model client whose every call raises; stands in when the Graphiti LLM is off."""

    def __init__(self) -> None:
        super().__init__(LLMConfig(model=DISABLED_LLM_MODEL))

    async def _generate_response(
        self,
        messages: list[Message],
        response_model: type[BaseModel] | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        model_size: ModelSize = ModelSize.medium,
        *,
        model: str | None,
        **_: object,
    ) -> dict[str, Any]:
        raise RuntimeError(
            "Graphiti LLM is disabled (llm_enabled=False); this operation needs the model"
        )


class DisabledCrossEncoder(CrossEncoderClient):
    """Reranker whose ``rank`` raises; stands in when the Graphiti reranker is off."""

    async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
        raise RuntimeError(
            "Graphiti reranker is disabled (reranker_enabled=False); this operation needs it"
        )
