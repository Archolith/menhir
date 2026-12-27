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


@pytest.mark.parametrize(
    ("env_var", "setting"),
    [
        ("MENHIR_STARTUP_SCOPE", "startup_scope"),
        ("MENHIR_RUNTIME_MODE", "runtime_mode"),
    ],
)
@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_startup_scope_and_runtime_mode_are_rejected(
    monkeypatch: pytest.MonkeyPatch, env_var: str, setting: str, raw: str
) -> None:
    _clear_env(monkeypatch, "MENHIR_STARTUP_SCOPE", "MENHIR_RUNTIME_MODE")
    monkeypatch.setenv(env_var, raw)
    with pytest.raises(ValueError, match=setting):
        MemorySettings.from_env()


@pytest.mark.parametrize(
    ("env_var", "setting"),
    [
        ("MENHIR_STARTUP_SCOPE", "startup_scope"),
        ("MENHIR_RUNTIME_MODE", "runtime_mode"),
    ],
)
def test_unset_startup_scope_and_runtime_mode_use_class_default(
    monkeypatch: pytest.MonkeyPatch, env_var: str, setting: str
) -> None:
    _clear_env(monkeypatch, "MENHIR_STARTUP_SCOPE", "MENHIR_RUNTIME_MODE")
    assert getattr(MemorySettings.from_env(), setting) == getattr(MemorySettings, setting)


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_oauth_scopes_supported_stays_empty(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    _clear_env(
        monkeypatch,
        "MENHIR_OAUTH_SCOPES_SUPPORTED",
        "MENHIR_OAUTH_READ_SCOPES",
        "MENHIR_OAUTH_WRITE_SCOPES",
        "MENHIR_OAUTH_ADMIN_SCOPES",
    )
    for name in (
        "MENHIR_OAUTH_SCOPES_SUPPORTED",
        "MENHIR_OAUTH_READ_SCOPES",
        "MENHIR_OAUTH_WRITE_SCOPES",
        "MENHIR_OAUTH_ADMIN_SCOPES",
    ):
        monkeypatch.setenv(name, raw)
    assert MemorySettings.from_env().oauth_scopes_supported == ()


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_oauth_read_scopes_stays_empty(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    _clear_env(monkeypatch, "MENHIR_OAUTH_READ_SCOPES")
    monkeypatch.setenv("MENHIR_OAUTH_READ_SCOPES", raw)
    assert MemorySettings.from_env().oauth_read_scopes == ()


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_oauth_write_scopes_stays_empty(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    _clear_env(monkeypatch, "MENHIR_OAUTH_WRITE_SCOPES")
    monkeypatch.setenv("MENHIR_OAUTH_WRITE_SCOPES", raw)
    assert MemorySettings.from_env().oauth_write_scopes == ()


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_oauth_allowed_algorithms_is_rejected(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    _clear_env(monkeypatch, "MENHIR_OAUTH_ALLOWED_ALGORITHMS")
    monkeypatch.setenv("MENHIR_OAUTH_ALLOWED_ALGORITHMS", raw)
    with pytest.raises(ValueError, match="oauth_allowed_algorithms"):
        MemorySettings.from_env()
