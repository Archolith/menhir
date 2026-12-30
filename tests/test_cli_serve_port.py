"""``menhir serve`` refuses a port another server owns, but not one a stopped server just left."""

from __future__ import annotations

import os
import socket
import sys
from types import SimpleNamespace

import pytest

from menhir.cli import serve_ops as serve_ops_module
from menhir.config import MemorySettings

pytestmark = pytest.mark.unit

HOST = "127.0.0.1"


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Stub everything in ``serve`` except the port check; record the ports uvicorn is given."""
    ports: list[int] = []
    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: SimpleNamespace()))
    monkeypatch.setattr(serve_ops_module, "configure_logging", lambda: None)
    monkeypatch.setattr(serve_ops_module, "build_logging_config", lambda: {"version": 1})
    monkeypatch.setattr("menhir.config.settings.assert_bind_safe", lambda *_a, **_kw: None)
    monkeypatch.setattr("menhir.api.server.create_app", lambda **_kw: object())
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
    monkeypatch.setattr("uvicorn.run", lambda *_a, **kw: ports.append(kw["port"]))
    return ports


def _listener() -> socket.socket:
    """Listen as uvicorn does; on POSIX asyncio sets ``SO_REUSEADDR`` on the server socket."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "posix":
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((HOST, 0))
    listener.listen()
    return listener


@pytest.mark.skipif(sys.platform == "darwin", reason="the port check stays strict on macOS")
def test_serve_starts_on_a_port_a_stopped_server_just_left(started: list[int]) -> None:
    listener = _listener()
    port = listener.getsockname()[1]
    client = socket.create_connection((HOST, port))
    accepted, _ = listener.accept()
    # The server side closes first, so its end of the connection stays in TIME_WAIT.
    accepted.close()
    assert client.recv(1) == b""
    client.close()
    listener.close()

    serve_ops_module.serve(host=HOST, port=port)

    assert started == [port]


def test_serve_refuses_a_port_another_server_owns(started: list[int]) -> None:
    with _listener() as listener, pytest.raises(SystemExit) as exit_info:
        serve_ops_module.serve(host=HOST, port=listener.getsockname()[1])

    assert exit_info.value.code == serve_ops_module.EXIT_PORT_IN_USE
    assert started == []
