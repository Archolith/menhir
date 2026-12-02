"""#469: a replay whose configuration calls other models than the source is refused up front.

Provider, model and base URL sit in the request digests, so a replay run without the build's
provider environment would otherwise stop only at its first miss.
"""

from __future__ import annotations

import dataclasses

import pytest

from menhir.config import MemorySettings
from menhir.services import graphiti_replay as svc


def _settings(**changes) -> MemorySettings:
    base = MemorySettings()
    return dataclasses.replace(base, **changes)


def _row(*models: str) -> dict:
    return {"uuid": "t1", "ingest_graphiti_model_identities": list(models)}


def test_the_configured_chat_model_is_accepted():
    settings = _settings(graphiti_provider="openai", openai_chat_model="gpt-6-luna",
                         anchored_time_resolver_enabled=False)
    configured = svc.configured_model_identities(settings)
    assert "gpt-6-luna" in configured
    svc.refuse_model_mismatch([_row("gpt-6-luna"), _row("no_model_calls"), {"uuid": "t3"}],
                              configured)


def test_another_providers_model_is_refused_with_both_sides_named():
    settings = _settings(graphiti_provider="local", local_llm_chat_model="qwen3.6-35b-a3b",
                         anchored_time_resolver_enabled=False)
    with pytest.raises(svc.ReplayRefused) as refused:
        svc.refuse_model_mismatch([_row("gpt-6-luna")],
                                  svc.configured_model_identities(settings))
    message = str(refused.value)
    assert "gpt-6-luna" in message and "qwen3.6-35b-a3b" in message
    assert "provider and model environment" in message


def test_the_anchored_time_models_count_when_the_resolver_is_on():
    on = _settings(graphiti_provider="openai", openai_chat_model="gpt-6-luna",
                   anchored_time_resolver_enabled=True, anchored_time_resolver_model="r-model",
                   anchored_time_attach_model="a-model")
    configured = svc.configured_model_identities(on)
    assert {"gpt-6-luna", "r-model", "a-model"} <= configured
    svc.refuse_model_mismatch([_row("gpt-6-luna", "r-model", "a-model")], configured)

    off = dataclasses.replace(on, anchored_time_resolver_enabled=False)
    with pytest.raises(svc.ReplayRefused):
        svc.refuse_model_mismatch([_row("r-model")], svc.configured_model_identities(off))


def test_model_names_are_compared_as_receipt_identifiers():
    settings = _settings(graphiti_provider="openai", openai_chat_model="org/model name",
                         anchored_time_resolver_enabled=False)
    configured = svc.configured_model_identities(settings)
    from menhir.infrastructure.graphiti_receipt_fields import identifier

    svc.refuse_model_mismatch([_row(identifier("org/model name"))], configured)
