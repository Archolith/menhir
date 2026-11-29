"""#193 follow-up: an empty OPENAI_API_KEY is reported as missing, not rejected, and a blank
OPENAI_CHAT_MODEL makes extraction not ready."""

from __future__ import annotations

import pytest

from menhir.cli.up import render_report, tier_report
from menhir.config.settings_model import MemorySettings
from menhir.core import runtime_preflight as rp

pytestmark = [pytest.mark.unit]


def _stub_everything_else(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(rp, "check_neo4j_connectivity", lambda *a, **k: True)
    monkeypatch.setattr(rp, "expected_graphiti_embedding_dimension", lambda settings: None)


def test_empty_key_is_reported_missing_not_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_everything_else(monkeypatch)
    monkeypatch.setattr(rp, "urlopen", lambda *a, **k: pytest.fail("must not call the network"))
    settings = MemorySettings(
        graphiti_provider="openai", chat_provider="openai", openai_api_key="",
        openai_chat_model="gpt-4o-mini", openai_embed_model="text-embedding-3-small",
    )
    caps = rp.collect_runtime_capabilities(settings, require_venv=False)
    assert caps.cloud_credential == "missing"
    assert caps.graphiti_llm_ready is False
    assert any("OPENAI_API_KEY is empty" in f for f in caps.failures)
    assert not any("rejected" in f.lower() for f in caps.failures)
    report = render_report(tier_report(caps, settings), caps.startup_mode)
    assert "OPENAI_API_KEY is empty" in report
    assert "REJECTED" not in report


def test_blank_chat_model_makes_extraction_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    # A blank chat model used to pass because the embed model was set.
    _stub_everything_else(monkeypatch)
    monkeypatch.setattr(rp, "probe_openai_credential", lambda **k: "verified")
    settings = MemorySettings(
        graphiti_provider="openai", chat_provider="openai", openai_api_key="sk-x",
        openai_chat_model="", openai_embed_model="text-embedding-3-small",
    )
    caps = rp.collect_runtime_capabilities(settings, require_venv=False)
    assert caps.graphiti_llm_ready is False
    assert any("OPENAI_CHAT_MODEL is blank" in f for f in caps.failures)
