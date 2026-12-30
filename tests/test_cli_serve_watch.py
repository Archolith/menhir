"""``menhir serve-watch`` retries a server that failed to start, but not one whose port is taken."""

from __future__ import annotations

import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.cli import serve_ops as serve_ops_module
from menhir.config import MemorySettings
from menhir.infrastructure.neo4j_version import Neo4jServerTooOld

pytestmark = pytest.mark.unit

HOST = "127.0.0.1"


async def _app_that_fails_to_start(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """What uvicorn sees when Menhir's runtime refuses to start, e.g. with the database down."""
    assert scope["type"] == "lifespan"
    await receive()
    await send({"type": "lifespan.startup.failed", "message": "graph database not ready"})


@pytest.fixture
def _stubbed_serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub what ``serve`` and ``serve_watch`` load, and keep the pid files out of the checkout."""
    settings = SimpleNamespace(
        api_host=HOST, api_port=0, neo4j_uri="bolt://127.0.0.1:7687", graph_backend="falkor"
    )
    monkeypatch.setattr(serve_ops_module, "__file__", str(tmp_path / "src/menhir/cli/serve_ops.py"))
    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: settings))
    monkeypatch.setattr(serve_ops_module, "configure_logging", lambda: None)
    monkeypatch.setattr(
        serve_ops_module,
        "build_logging_config",
        lambda: {"version": 1, "disable_existing_loggers": False},
    )
    monkeypatch.setattr("menhir.config.settings.assert_bind_safe", lambda *_a, **_kw: None)
    monkeypatch.setattr("menhir.api.server.create_app", lambda **_kw: _app_that_fails_to_start)
    monkeypatch.setattr(
        "menhir.infrastructure.embedding_dimensions.evaluate_embedding_compatibility",
        lambda *_a, **_kw: SimpleNamespace(blocking=False, missing_vectors=0),
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.open_graph_store", lambda _settings: object()
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.release_graph_store", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.selected_graph_backend", lambda _settings: "falkor"
    )
    monkeypatch.setattr(signal, "signal", lambda *_a: None)


def _serve_exit_code() -> int:
    with pytest.raises(SystemExit) as exit_info:
        serve_ops_module.serve(host=HOST, port=0)
    return exit_info.value.code


def _watch(monkeypatch: pytest.MonkeyPatch, *children: Callable[[], int]) -> tuple[int, list[float]]:
    """Run the watchdog over these children, one per start; return its starts and its delays."""
    remaining = list(children)
    delays: list[float] = []

    def start(*_a: Any, **_kw: Any) -> SimpleNamespace:
        code = remaining.pop(0)()
        return SimpleNamespace(pid=1, returncode=code, wait=lambda **_kw: code, poll=lambda: code)

    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr("time.sleep", delays.append)
    serve_ops_module.serve_watch(host=HOST, port=0, max_backoff=60.0, neo4j_container="unused")
    return len(children) - len(remaining), delays


@pytest.mark.usefixtures("_stubbed_serve")
def test_watchdog_retries_a_server_that_failed_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    starts, delays = _watch(monkeypatch, _serve_exit_code, _serve_exit_code, lambda: 0)

    assert starts == 3
    assert delays == [2.0, 4.0]


@pytest.mark.usefixtures("_stubbed_serve")
def test_watchdog_stops_when_another_server_owns_the_port(monkeypatch: pytest.MonkeyPatch) -> None:
    starts, delays = _watch(monkeypatch, lambda: serve_ops_module.EXIT_PORT_IN_USE, lambda: 0)

    assert starts == 1
    assert delays == []


@pytest.mark.usefixtures("_stubbed_serve")
def test_watchdog_stops_when_neo4j_is_too_old(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_settings: object) -> None:
        raise Neo4jServerTooOld("5.26.35")

    monkeypatch.setattr("menhir.infrastructure.graph_backend.open_graph_store", refuse)

    starts, delays = _watch(monkeypatch, _serve_exit_code, lambda: 0)

    assert starts == 1
    assert delays == []
