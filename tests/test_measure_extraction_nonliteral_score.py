"""Offline checks that the non-literal score script puts its schema on the real request.

Graphiti 1.0.1 sends every prompt through ``clients.llm_runtime`` and
``clients.complete_prompt``; swapping ``clients.llm_client`` is a silent no-op. The old
``_ClientsView`` swap therefore left the fake model receiving the unextended
``CombinedExtraction`` schema (so the prompt had no ``nonliteral`` field and the score was
never captured), and ``_extract_one`` recorded a default 0.0 instead of failing. These
tests fail against that approach: the schema assertion sees only the base fields, and the
no-score test gets a 0.0 row rather than the required error.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from graphiti_core.prompts.extract_nodes_and_edges import CombinedExtraction

from tests._graphiti_clients import FakeLLMClient, make_clients

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "measure_extraction_nonliteral_score",
        ROOT / "scripts/measure_extraction_nonliteral_score.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ROW = {
    "set": "probe",
    "id": "nl-test",
    "turn": "Alice bought a red bicycle.",
    "sarcastic": False,
    "speech_date": "2026-03-02",
    "claims": [],
    "context": [],
}


def _reply(score: float | None) -> Any:
    def reply(_messages: list[Any], _response_model: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"extracted_entities": [], "edges": []}
        if score is not None:
            payload["nonliteral"] = {"score": score, "kinds": ["sarcasm"]}
        return payload

    return reply


async def test_extended_schema_reaches_request_and_score_is_captured(monkeypatch) -> None:
    script = _load()
    monkeypatch.setitem(script.SCHEMA, "active", "v1")
    fake = FakeLLMClient(_reply(0.83))
    clients = make_clients(fake)

    row = await script._extract_one(clients, ROW, "fix")

    call = fake.calls[0]
    schema = call["response_model"]
    assert schema is not CombinedExtraction
    assert "nonliteral" in schema.model_fields
    assert '"nonliteral"' in call["messages"][-1].content
    assert row["score"] == pytest.approx(0.83)
    assert row["kinds"] == ["sarcasm"]


async def test_missing_score_raises_clear_error(monkeypatch) -> None:
    script = _load()
    monkeypatch.setitem(script.SCHEMA, "active", "v1")
    fake = FakeLLMClient(_reply(None))
    clients = make_clients(fake)

    with pytest.raises(RuntimeError, match="no nonliteral score was captured"):
        await script._extract_one(clients, ROW, "fix")
