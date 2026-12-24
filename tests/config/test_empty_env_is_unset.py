"""Issue #1577: an empty environment variable counts as unset."""

from __future__ import annotations

import pytest

from menhir.config.settings_model import MemorySettings

pytestmark = pytest.mark.unit


def _clear_env(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    for name in names:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_structure_watcher_enabled_uses_class_default(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    _clear_env(monkeypatch, "MENHIR_STRUCTURE_WATCHER_ENABLED")
    monkeypatch.setenv("MENHIR_STRUCTURE_WATCHER_ENABLED", raw)
    assert MemorySettings.from_env().structure_watcher_enabled is True


def test_blank_chat_provider_falls_through_to_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch, "LLM_CHAT_PROVIDER", "MEMORY_CHAT_PROVIDER")
    monkeypatch.setenv("LLM_CHAT_PROVIDER", "")
    monkeypatch.setenv("MEMORY_CHAT_PROVIDER", "openai")
    assert MemorySettings.from_env().chat_provider == "openai"


def test_blank_local_llm_base_url_uses_class_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch, "LOCAL_LLM_BASE_URL", "LLAMA_BASE_URL")
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "")
    assert MemorySettings.from_env().local_llm_base_url == MemorySettings.local_llm_base_url


def test_blank_llm_max_tokens_uses_class_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch, "LLM_MAX_TOKENS")
    monkeypatch.setenv("LLM_MAX_TOKENS", "")
    assert MemorySettings.from_env().llm_max_tokens == MemorySettings.llm_max_tokens


def test_false_structure_watcher_enabled_stays_false(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch, "MENHIR_STRUCTURE_WATCHER_ENABLED")
    monkeypatch.setenv("MENHIR_STRUCTURE_WATCHER_ENABLED", "false")
    assert MemorySettings.from_env().structure_watcher_enabled is False


def test_blank_oauth_admin_scopes_stays_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch, "MENHIR_OAUTH_ADMIN_SCOPES")
    monkeypatch.setenv("MENHIR_OAUTH_ADMIN_SCOPES", "")
    assert MemorySettings.from_env().oauth_admin_scopes == ()


def test_blank_trusted_proxy_peers_stays_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch, "MENHIR_TRUSTED_PROXY_PEERS")
    monkeypatch.setenv("MENHIR_TRUSTED_PROXY_PEERS", "")
    assert MemorySettings.from_env().trusted_proxy_peers == ()
