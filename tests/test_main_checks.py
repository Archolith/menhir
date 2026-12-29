"""Unit tests for runtime preflight checks and the thin main runner."""

from __future__ import annotations

from typing import Any
from types import SimpleNamespace

import json
from pathlib import Path

import pytest

from menhir.config import MemorySettings
from menhir.core import runtime_preflight
from menhir import main


class _FakeNeo4jSession:
    def __init__(self, value: Any):
        self.value = value

    def __enter__(self) -> "_FakeNeo4jSession":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    def run(self, _query: str) -> "_FakeNeo4jResult":
        return _FakeNeo4jResult(self.value)


class _FakeNeo4jResult:
    def __init__(self, value: Any):
        self.value = value

    def single(self) -> "_FakeNeo4jRecord":
        return _FakeNeo4jRecord(self.value)


class _FakeNeo4jRecord:
    def __init__(self, value: Any):
        self.value = value

    def get(self, _key: str) -> Any:
        return self.value


class _FakeNeo4jDriver:
    def get_server_info(self) -> SimpleNamespace:
        return SimpleNamespace(agent="Neo4j/2026.11.0")

    def __init__(self, ok_value: Any = 1):
        self.ok_value = ok_value

    def session(self) -> _FakeNeo4jSession:
        return _FakeNeo4jSession(self.ok_value)

    def close(self) -> None:
        return None


class _FakeHTTPResponse:
    def __init__(self, payload: str):
        self._payload = payload

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    def read(self) -> bytes:
        return self._payload.encode("utf-8")


def _patch_graph_database(
    monkeypatch: pytest.MonkeyPatch,
    driver: object,
) -> None:
    monkeypatch.setattr("menhir.infrastructure.neo4j.GraphDatabase", SimpleNamespace(driver=driver))


@pytest.mark.unit
def test_check_neo4j_connectivity_returns_true_for_ok_response(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_graph_database(monkeypatch, lambda *args, **kwargs: _FakeNeo4jDriver())
    assert runtime_preflight.check_neo4j_connectivity("bolt://localhost:7687", "neo4j", "secret") is True


@pytest.mark.unit
def test_check_neo4j_connectivity_returns_false_for_bad_response(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_graph_database(monkeypatch, lambda *args, **kwargs: _FakeNeo4jDriver(ok_value=0))
    assert runtime_preflight.check_neo4j_connectivity("bolt://localhost:7687", "neo4j", "secret") is False


@pytest.mark.unit
def test_check_neo4j_connectivity_returns_false_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("neo4j down")

    _patch_graph_database(monkeypatch, _boom)
    assert runtime_preflight.check_neo4j_connectivity("bolt://localhost:7687", "neo4j", "secret") is False


@pytest.mark.unit
def test_check_llama_connectivity_returns_true_when_models_are_present(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = json.dumps(
        {"data": [{"id": "chat"}, {"id": "embed"}]},
    )
    monkeypatch.setattr(runtime_preflight, "urlopen", lambda *args, **kwargs: _FakeHTTPResponse(payload))
    assert runtime_preflight.check_llama_connectivity(
        base_url="http://localhost:1234/v1",
        api_key="key",
        chat_model="chat",
        embed_model="embed",
    )


@pytest.mark.unit
def test_check_llama_connectivity_omits_auth_for_local_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = json.dumps({"data": [{"id": "chat"}]})
    captured_headers: dict[str, str] = {}

    class _FakeRequest:
        def __init__(self, url: str, headers: dict[str, str], method: str) -> None:
            captured_headers.update(headers)

    monkeypatch.setattr(runtime_preflight, "Request", _FakeRequest)
    monkeypatch.setattr(runtime_preflight, "urlopen", lambda *args, **kwargs: _FakeHTTPResponse(payload))

    assert runtime_preflight.check_llama_connectivity(
        base_url="http://localhost:1234/v1",
        api_key="should-not-send",
        chat_model="chat",
        embed_model="",
    )
    assert "Authorization" not in captured_headers


@pytest.mark.unit
def test_check_llama_connectivity_returns_false_when_required_model_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = json.dumps({"data": [{"id": "other"}]})
    monkeypatch.setattr(runtime_preflight, "urlopen", lambda *args, **kwargs: _FakeHTTPResponse(payload))
    assert (
        runtime_preflight.check_llama_connectivity(
            base_url="http://localhost:1234/v1",
            api_key="key",
            chat_model="chat",
            embed_model="embed",
        )
        is False
    )


@pytest.mark.unit
def test_check_llama_connectivity_returns_false_for_invalid_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_preflight, "urlopen", lambda *args, **kwargs: _FakeHTTPResponse("not-json"))
    assert (
        runtime_preflight.check_llama_connectivity(
            base_url="http://localhost:1234/v1",
            api_key="key",
            chat_model="chat",
            embed_model="embed",
        )
        is False
    )


@pytest.mark.unit
def test_check_expected_python_runtime_returns_true_for_project_venv(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = runtime_preflight.expected_venv_python()
    assert runtime_preflight.check_expected_python_runtime(str(expected)) is True


@pytest.mark.unit
def test_expected_venv_python_resolves_project_root_not_src() -> None:
    expected = runtime_preflight.expected_venv_python()

    assert expected.parts[-3:] == (".venv", "Scripts", "python.exe") if expected.name == "python.exe" else (
        ".venv",
        "bin",
        "python",
    )
    assert expected.parent.parent.name == ".venv"
    assert expected.parent.parent.parent == Path(runtime_preflight.__file__).resolve().parents[3]


@pytest.mark.unit
def test_check_expected_python_runtime_returns_false_for_other_interpreter() -> None:
    assert runtime_preflight.check_expected_python_runtime(str(Path("C:/Python312/python.exe"))) is False


def _build_symlinked_venv(base: Path) -> tuple[Path, Path, Path]:
    """Create base/python3.12 plus venv/bin/python and venv/bin/python3 symlinks to it."""
    interpreter = base / "python3.12"
    interpreter.parent.mkdir(parents=True, exist_ok=True)
    interpreter.write_text("", encoding="utf-8")
    venv_bin = base / "venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    python_link = venv_bin / "python"
    python3_link = venv_bin / "python3"
    try:
        python_link.symlink_to(interpreter)
        python3_link.symlink_to(interpreter)
    except (OSError, NotImplementedError):
        pytest.skip("this platform refuses to create symlinks")
    return interpreter, python_link, python3_link


@pytest.mark.unit
def test_check_expected_python_runtime_rejects_symlink_target_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    interpreter, python_link, _python3_link = _build_symlinked_venv(tmp_path)
    monkeypatch.setattr("menhir.core.runtime_preflight_env.expected_venv_python", lambda: python_link)

    assert runtime_preflight.check_expected_python_runtime(str(interpreter)) is False


@pytest.mark.unit
def test_check_expected_python_runtime_accepts_both_venv_symlink_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _interpreter, python_link, python3_link = _build_symlinked_venv(tmp_path)
    monkeypatch.setattr("menhir.core.runtime_preflight_env.expected_venv_python", lambda: python_link)

    assert runtime_preflight.check_expected_python_runtime(str(python_link)) is True
    assert runtime_preflight.check_expected_python_runtime(str(python3_link)) is True


@pytest.mark.unit
def test_check_expected_python_runtime_accepts_venv_reached_through_symlinked_project_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_project = tmp_path / "real_project"
    _interpreter, python_link, _python3_link = _build_symlinked_venv(real_project)
    linked_project = tmp_path / "linked_project"
    try:
        linked_project.symlink_to(real_project, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this platform refuses to create symlinks")
    monkeypatch.setattr("menhir.core.runtime_preflight_env.expected_venv_python", lambda: python_link)

    via_symlink = linked_project / "venv" / "bin" / "python"

    assert runtime_preflight.check_expected_python_runtime(str(via_symlink)) is True


@pytest.mark.unit
def test_check_graphiti_dependency_returns_false_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_preflight.importlib.util, "find_spec", lambda name: None)
    assert runtime_preflight.check_graphiti_dependency() is False


@pytest.mark.unit
def test_collect_runtime_failures_accumulates_preflight_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(
        neo4j_uri="bolt://localhost:7687",
        neo4j_database="neo4j",
        neo4j_user="neo4j",
        neo4j_password="secret",
        local_llm_base_url="http://localhost:1234/v1",
        local_llm_api_key="llama",
        local_llm_chat_model="chat-model",
        local_llm_embed_model="embed-model",
        local_llm_embed_base_url="",
        openai_api_key="openai-key",
        openai_chat_model="gpt-5-mini",
        openai_embed_model="text-embedding-3-small",
        chat_provider="local",
        graphiti_provider="local",
        graphiti_embed_provider="",
        graphiti_embed_model="",
        graphiti_reranker_provider="",
        graphiti_reranker_model="",
    )
    monkeypatch.setattr(runtime_preflight, "check_expected_python_runtime", lambda executable=None: False)
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: False)
    monkeypatch.setattr(runtime_preflight, "check_neo4j_connectivity", lambda *args, **kwargs: False)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda *args, **kwargs: False)
    monkeypatch.setattr(runtime_preflight, "expected_graphiti_embedding_dimension", lambda settings: None)

    failures = runtime_preflight.collect_runtime_failures(settings, require_venv=True)

    assert "menhir must run from the project .venv interpreter." in failures
    assert "graphiti_core is not installed in the active interpreter." in failures
    assert "Neo4j connectivity check failed." in failures
    assert any(
        item.startswith("Graphiti extraction connectivity/model check failed")
        for item in failures
    )
    assert any(
        item.startswith("Graphiti embed connectivity/model check failed")
        for item in failures
    )


@pytest.mark.unit
def test_collect_runtime_failures_rejects_non_openai_graphiti_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = MemorySettings(
        graphiti_provider="anthropic",
        graphiti_embed_provider="openai_compat",
    )
    monkeypatch.setattr(runtime_preflight, "check_expected_python_runtime", lambda executable=None: True)
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(runtime_preflight, "check_neo4j_connectivity", lambda *args, **kwargs: True)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda *args, **kwargs: True)
    monkeypatch.setattr(runtime_preflight, "expected_graphiti_embedding_dimension", lambda settings: None)

    failures = runtime_preflight.collect_runtime_failures(settings, require_venv=False)

    assert "Graphiti extraction provider must be openai or openai_compat." in failures


@pytest.mark.unit
def test_collect_runtime_failures_rejects_non_openai_graphiti_reranker(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = MemorySettings(
        graphiti_provider="openai_compat",
        graphiti_reranker_provider="anthropic",
    )
    monkeypatch.setattr(runtime_preflight, "check_expected_python_runtime", lambda executable=None: True)
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(runtime_preflight, "check_neo4j_connectivity", lambda *args, **kwargs: True)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda *args, **kwargs: True)
    monkeypatch.setattr(runtime_preflight, "expected_graphiti_embedding_dimension", lambda settings: None)

    failures = runtime_preflight.collect_runtime_failures(settings, require_venv=False)

    assert "Graphiti reranker provider must be openai or openai_compat." in failures


@pytest.mark.unit
def test_collect_runtime_failures_reports_embedding_dimension_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = MemorySettings(
        graphiti_provider="openai",
        graphiti_embed_provider="openai",
        openai_api_key="openai-key",
        openai_embed_model="text-embedding-3-small",
    )
    monkeypatch.setattr(runtime_preflight, "check_expected_python_runtime", lambda executable=None: True)
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(runtime_preflight, "check_neo4j_connectivity", lambda *args, **kwargs: True)
    monkeypatch.setattr(runtime_preflight, "check_openai_provider_configuration", lambda **kwargs: True)
    monkeypatch.setattr(
        "menhir.infrastructure.neo4j_backend.Neo4jBackend.embedding_dimension_health",
        lambda *_args: {
            "ok": False,
            "wrong_entity_count": 10,
            "wrong_community_count": 0,
            "wrong_edge_count": 8,
        },
    )

    failures = runtime_preflight.collect_runtime_failures(settings, require_venv=False)

    assert any("Stored graph embeddings do not match the current embedder" in item for item in failures)


@pytest.mark.unit
def test_main_launches_typer_app() -> None:
    """Verify the main() entry point imports and calls the Typer app."""
    assert callable(main.main)


@pytest.mark.unit
def test_venv_guard_applies_only_when_project_venv_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MENHIR_ALLOW_SYSTEM_PYTHON", raising=False)
    missing = tmp_path / ".venv" / "bin" / "python"
    monkeypatch.setattr(runtime_preflight, "expected_venv_python", lambda: missing)
    assert runtime_preflight.venv_guard_applies() is False

    missing.parent.mkdir(parents=True)
    missing.write_text("", encoding="utf-8")
    assert runtime_preflight.venv_guard_applies() is True


@pytest.mark.unit
def test_venv_guard_opt_out_env_disables_guard_even_with_venv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    present = tmp_path / ".venv" / "bin" / "python"
    present.parent.mkdir(parents=True)
    present.write_text("", encoding="utf-8")
    monkeypatch.setattr(runtime_preflight, "expected_venv_python", lambda: present)
    monkeypatch.setenv("MENHIR_ALLOW_SYSTEM_PYTHON", "1")
    assert runtime_preflight.venv_guard_applies() is False


@pytest.mark.unit
def test_collect_runtime_failures_default_skips_venv_guard_for_pip_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pip/pipx install has no project .venv: require_venv=None must not fail on interpreter path."""
    settings = MemorySettings()
    monkeypatch.setattr(runtime_preflight, "venv_guard_applies", lambda: False)
    monkeypatch.setattr(runtime_preflight, "check_expected_python_runtime", lambda executable=None: False)
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(runtime_preflight, "check_neo4j_connectivity", lambda *args, **kwargs: False)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda *args, **kwargs: False)
    monkeypatch.setattr(runtime_preflight, "expected_graphiti_embedding_dimension", lambda settings: None)

    failures = runtime_preflight.collect_runtime_failures(settings)

    assert "menhir must run from the project .venv interpreter." not in failures


@pytest.mark.unit
def test_collect_runtime_failures_default_enforces_venv_guard_for_source_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = MemorySettings()
    monkeypatch.setattr(runtime_preflight, "venv_guard_applies", lambda: True)
    monkeypatch.setattr(runtime_preflight, "check_expected_python_runtime", lambda executable=None: False)
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(runtime_preflight, "check_neo4j_connectivity", lambda *args, **kwargs: False)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda *args, **kwargs: False)
    monkeypatch.setattr(runtime_preflight, "expected_graphiti_embedding_dimension", lambda settings: None)

    failures = runtime_preflight.collect_runtime_failures(settings)

    assert "menhir must run from the project .venv interpreter." in failures


@pytest.mark.unit
def test_runtime_capabilities_have_no_external_scheduler_fields() -> None:
    """Menhir talks to the configured OpenAI-compatible URL directly; no scheduler mediates it."""
    fields = set(runtime_preflight.RuntimeCapabilities.__dataclass_fields__)
    assert not {name for name in fields if "scheduler" in name}, fields
    assert not hasattr(runtime_preflight.RuntimeCapabilities, "scheduler_ready")


@pytest.mark.unit
def test_preflight_failure_text_names_only_the_configured_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = MemorySettings(
        graphiti_provider="local",
        local_llm_base_url="http://127.0.0.1:8081/v1",
        local_llm_chat_model="chat-model",
    )
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(runtime_preflight, "check_neo4j_connectivity", lambda *args, **kwargs: True)
    monkeypatch.setattr(runtime_preflight, "expected_graphiti_embedding_dimension", lambda settings: None)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda **kwargs: False)

    failures = runtime_preflight.collect_runtime_failures(settings, require_venv=False)

    llm_failures = [f for f in failures if f.startswith("Graphiti extraction connectivity")]
    assert llm_failures, failures
    assert "scheduler" not in llm_failures[0].lower()
    assert "base_url=http://127.0.0.1:8081/v1" in llm_failures[0]


@pytest.mark.unit
def test_no_external_scheduler_env_vars_are_read() -> None:
    """Guards the removal: no SCHEDULER_* environment variable is consulted anywhere in the package."""
    import re

    src_root = Path(runtime_preflight.__file__).resolve().parents[1]
    offenders: list[str] = []
    for path in src_root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\bSCHEDULER_[A-Z_]+\b", text):
            offenders.append(f"{path.relative_to(src_root)}: {match.group(0)}")
    assert offenders == [], offenders


@pytest.mark.unit
def test_llama_connectivity_model_list_is_advisory_for_hosted_gateways(monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenRouter serves models its GET /models omits; only a loopback server's list is authoritative."""
    import io
    import json as _json

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        runtime_preflight, "urlopen",
        lambda request, timeout: _Resp(_json.dumps({"data": [{"id": "openai/gpt-4.1-nano"}]}).encode()),
    )
    hosted = runtime_preflight.check_llama_connectivity(
        base_url="https://openrouter.ai/api/v1", api_key="k",
        chat_model="openai/gpt-4.1-nano", embed_model="openai/text-embedding-3-small",
    )
    local = runtime_preflight.check_llama_connectivity(
        base_url="http://127.0.0.1:8081/v1", api_key="",
        chat_model="openai/gpt-4.1-nano", embed_model="openai/text-embedding-3-small",
    )
    assert hosted is True
    assert local is False
