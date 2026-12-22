"""Qualification tests for pinned ENV_FILE isolation across the real `up -> serve` boundary (#1205, #109)."""

from __future__ import annotations

import os
import socket
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from typer.testing import CliRunner

from menhir import core as menhir_core
from menhir import env_file as menhir_env_file
from menhir.api import server as api_server
from menhir.cli import app
from menhir.cli import up as cli_up
from menhir.infrastructure import graph_backend

_ISOLATED_ENV_KEYS = (
    "ENV_FILE",
    "MENHIR_GRAPH_BACKEND",
    "MENHIR_FALKOR_PATH",
    "MENHIR_STATE_DIR",
    "GRAPHITI_LLM_PROVIDER",
    "GRAPHITI_EMBED_PROVIDER",
    "GRAPHITI_PROVIDER",
    "MEMORY_GRAPHITI_PROVIDER",
    "MEMORY_GRAPHITI_EMBED_PROVIDER",
    "LLM_CHAT_PROVIDER",
    "MEMORY_CHAT_PROVIDER",
    "OPENAI_API_KEY",
    "LOCAL_LLM_BASE_URL",
    "MENHIR_API_HOST",
    "MENHIR_API_PORT",
    "NEO4J_URI",
    "NEO4J_USER",
    "NEO4J_PASSWORD",
    "NEO4J_DATABASE",
    "MENHIR_BYSTANDER_ONLY",
)


def _make_checkout(path: Path) -> Path:
    path.mkdir()
    (path / "pyproject.toml").write_text(
        '[project]\nname = "archolith-menhir"\n',
        encoding="utf-8",
    )
    (path / ".env.example").write_text("NEO4J_URI=bolt://localhost:7687\n", encoding="utf-8")
    hooks_dir = path / ".githooks"
    hooks_dir.mkdir()
    (hooks_dir / "pre-push").write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _ready_caps() -> SimpleNamespace:
    return SimpleNamespace(
        graphiti_dependency_ready=True,
        venv_ready=True,
        neo4j_ready=True,
        neo4j_status="ok",
        graphiti_llm_ready=True,
        embedder_ready=True,
        startup_mode="full",
        unlisted_models=(),
        openai_credential_status="",
        cloud_credential="n/a",
    )


@contextmanager
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Clear env keys before the test and strip any load_dotenv mutations afterward."""
    for key in _ISOLATED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    try:
        yield
    finally:
        for key in _ISOLATED_ENV_KEYS:
            os.environ.pop(key, None)


@pytest.mark.unit
def test_up_to_serve_pins_checkout_env_file_against_bystander_cwd_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal `up -> serve` with a selected checkout `.env` (Falkor + local) must not read
    conflicting or bystander-only keys from `cwd/.env`, and must restore `ENV_FILE` on return."""
    repo = _make_checkout(tmp_path / "menhir")
    falkor_db = (tmp_path / "state" / "menhir.rdb").resolve()
    (repo / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\n"
        f"MENHIR_FALKOR_PATH={falkor_db}\n"
        f"GRAPHITI_LLM_PROVIDER=local\n"
        f"LLM_CHAT_PROVIDER=local\n",
        encoding="utf-8",
    )

    bystander_cwd = tmp_path / "bystander"
    bystander_cwd.mkdir()
    (bystander_cwd / ".env").write_text(
        "MENHIR_GRAPH_BACKEND=neo4j\n"
        "GRAPHITI_LLM_PROVIDER=openai\n"
        "GRAPHITI_EMBED_PROVIDER=openai\n"
        "OPENAI_API_KEY=sk-bystander-leak\n"
        "MENHIR_BYSTANDER_ONLY=should-not-enter\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(bystander_cwd)

    neo4j_waits: list[dict[str, object]] = []
    monkeypatch.setattr(cli_up, "wait_for_neo4j", lambda **kw: neo4j_waits.append(kw) or "ok")
    monkeypatch.setattr(menhir_core, "collect_runtime_capabilities", lambda _s: _ready_caps())
    monkeypatch.setattr(
        graph_backend,
        "open_graph_store",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("unit test skips store open")),
    )

    captured: dict[str, object] = {}

    def _fake_create_app(*, settings: object) -> object:
        captured["env_file"] = os.environ.get("ENV_FILE")
        captured["settings"] = settings
        captured["bystander_only"] = os.environ.get("MENHIR_BYSTANDER_ONLY")
        captured["openai_key_env"] = os.environ.get("OPENAI_API_KEY")
        return object()

    uvicorn_calls: list[dict[str, object]] = []
    loaded_env_paths: list[Path | None] = []
    real_load_menhir_env = menhir_env_file.load_menhir_env

    def _spy_load_menhir_env(*, override: bool = False) -> Path | None:
        loaded = real_load_menhir_env(override=override)
        loaded_env_paths.append(loaded)
        return loaded

    monkeypatch.setattr(menhir_env_file, "load_menhir_env", _spy_load_menhir_env)
    monkeypatch.setattr(api_server, "create_app", _fake_create_app)
    monkeypatch.setattr(
        uvicorn,
        "run",
        lambda app_obj, **kw: uvicorn_calls.append({"app": app_obj, **kw}),
    )

    port = _free_loopback_port()
    with _isolated_env(monkeypatch):
        res = CliRunner().invoke(
            app,
            ["up", "--repo", str(repo), "--host", "127.0.0.1", "--port", str(port)],
        )
        assert res.exit_code == 0, res.output
        # ENV_FILE was unset before up() and must be restored to unset after serve() returns.
        assert "ENV_FILE" not in os.environ

    assert neo4j_waits == [], "Falkor startup path must not wait for Neo4j"
    assert len(uvicorn_calls) == 1
    assert loaded_env_paths == [(repo / ".env").resolve()]
    assert captured["env_file"] == str((repo / ".env").resolve())
    assert captured["bystander_only"] is None
    assert captured["openai_key_env"] is None

    serve_settings = captured["settings"]
    assert getattr(serve_settings, "graph_backend") == "falkor"
    assert getattr(serve_settings, "falkor_db_path") == str(falkor_db)
    assert getattr(serve_settings, "graphiti_provider") == "local"
    assert getattr(serve_settings, "graphiti_embed_provider") == ""
    assert getattr(serve_settings, "openai_api_key", "") != "sk-bystander-leak"


@pytest.mark.unit
@pytest.mark.parametrize("explicit_falkor_path", [False, True])
def test_up_to_serve_respects_explicit_custom_env_file_and_restores_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_falkor_path: bool
) -> None:
    """Explicit `ENV_FILE` remains authoritative across `up -> serve` (beating both `repo/.env`
    and `cwd/.env`), and its prior value is restored even when `serve()` fails."""
    repo = _make_checkout(tmp_path / "menhir")
    (repo / ".env").write_text(
        "MENHIR_GRAPH_BACKEND=neo4j\n"
        "GRAPHITI_LLM_PROVIDER=openai\n"
        "OPENAI_API_KEY=sk-repo-wrong\n",
        encoding="utf-8",
    )

    bystander_cwd = tmp_path / "bystander"
    bystander_cwd.mkdir()
    (bystander_cwd / ".env").write_text(
        "MENHIR_GRAPH_BACKEND=neo4j\n"
        "OPENAI_API_KEY=sk-bystander-wrong\n"
        "MENHIR_BYSTANDER_ONLY=leaked-from-cwd\n",
        encoding="utf-8",
    )

    custom_env = tmp_path / "custom.env"
    state = tmp_path / "custom-state"
    falkor_db = (state / "menhir.rdb").resolve()
    path_setting = (
        f"MENHIR_FALKOR_PATH={falkor_db.as_posix()}\n"
        if explicit_falkor_path
        else f"MENHIR_STATE_DIR={state.as_posix()}\n"
    )
    custom_env.write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\n"
        f"{path_setting}"
        f"GRAPHITI_LLM_PROVIDER=local\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(bystander_cwd)
    monkeypatch.setattr(
        cli_up,
        "wait_for_neo4j",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("wait_for_neo4j must not run in falkor mode")),
    )
    monkeypatch.setattr(menhir_core, "collect_runtime_capabilities", lambda _s: _ready_caps())
    monkeypatch.setattr(
        graph_backend,
        "open_graph_store",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("unit test skips store open")),
    )

    captured: dict[str, object] = {}

    def _fake_create_app(*, settings: object) -> object:
        captured["env_file"] = os.environ.get("ENV_FILE")
        captured["settings"] = settings
        captured["falkor_path"] = graph_backend.resolve_falkor_db_path(settings)
        captured["bystander_only"] = os.environ.get("MENHIR_BYSTANDER_ONLY")
        captured["openai_key_env"] = os.environ.get("OPENAI_API_KEY")
        return object()

    loaded_env_paths: list[Path | None] = []
    real_load_menhir_env = menhir_env_file.load_menhir_env

    def _spy_load_menhir_env(*, override: bool = False) -> Path | None:
        loaded = real_load_menhir_env(override=override)
        loaded_env_paths.append(loaded)
        return loaded

    monkeypatch.setattr(menhir_env_file, "load_menhir_env", _spy_load_menhir_env)
    monkeypatch.setattr(api_server, "create_app", _fake_create_app)
    monkeypatch.setattr(
        uvicorn,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("simulated serve failure")),
    )

    port = _free_loopback_port()
    # Use a relative ENV_FILE spelling so we also verify up() pins its resolved absolute path
    # during serve() and restores the exact original string on failure.
    rel_custom_env = os.path.relpath(custom_env, bystander_cwd)
    with _isolated_env(monkeypatch):
        monkeypatch.setenv("ENV_FILE", rel_custom_env)
        res = CliRunner().invoke(
            app,
            ["up", "--repo", str(repo), "--host", "127.0.0.1", "--port", str(port)],
        )
        assert res.exit_code == 1
        assert "simulated serve failure" in res.output
        assert f"[falkor] embedded store: {falkor_db}" in res.output
        assert os.environ.get("ENV_FILE") == rel_custom_env

    assert loaded_env_paths == [custom_env.resolve()]
    assert captured["env_file"] == str(custom_env.resolve())
    assert captured["bystander_only"] is None
    assert captured["openai_key_env"] is None

    serve_settings = captured["settings"]
    assert getattr(serve_settings, "graph_backend") == "falkor"
    assert captured["falkor_path"] == falkor_db
    assert getattr(serve_settings, "graphiti_provider") == "local"
    assert getattr(serve_settings, "openai_api_key", "") not in ("sk-repo-wrong", "sk-bystander-wrong")
