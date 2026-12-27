"""Every graph-store owner that will not retry releases through ``release_graph_store``.

The failed-startup paths do too: serve preflight, the beacon reader and ``generate``, artifacts,
turn capture, the explorer, hook services, and the failed service build with its partial
cleanup. So a Falkor save that raises still closes the db and frees the exclusive file lock.
"""

from __future__ import annotations

import logging
import socket
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from menhir.cli import artifacts as artifacts_module
from menhir.cli import beacon as beacon_module
from menhir.cli import bootstrap as hook_bootstrap
from menhir.cli import serve_ops as serve_ops_module
from menhir.cli import turn_capture
from menhir.cli.beacon import beacon_app
from menhir.config import MemorySettings
from menhir.core import runtime as runtime_module
from menhir.core.bootstrap import build_memory_services
from menhir.explorer.app import create_app
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_backend import FalkorBackend
from menhir.infrastructure.graph_backend import release_graph_store
from menhir.services import beacon_generation as generation_module

pytestmark = pytest.mark.unit


def _failing_save_repo(path: Path) -> tuple[FalkorLiteRepository, list[str]]:
    """A repo that owns the lock and whose save raises, like test_falkor's helper."""
    calls: list[str] = []

    def fail_save() -> None:
        raise OSError("disk full")

    repo = FalkorLiteRepository(path)
    repo._acquire_file_lock()
    repo._db = SimpleNamespace(
        client=SimpleNamespace(save=fail_save), close=lambda: calls.append("close")
    )
    return repo, calls


def _assert_released(repo: FalkorLiteRepository, calls: list[str], path: Path) -> None:
    assert repo._closed
    assert calls == ["close"]
    # The lock was released so another owner can acquire it immediately.
    second = FalkorLiteRepository(path)
    second._acquire_file_lock()
    second.close()


def _free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


def _warned(caplog: pytest.LogCaptureFixture, message: str) -> bool:
    return any(
        record.getMessage() == message and record.levelno == logging.WARNING
        for record in caplog.records
    )


def test_serve_embedding_preflight_releases_store_when_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "preflight.rdb"
    repo, calls = _failing_save_repo(repo_path)
    settings = SimpleNamespace()
    started: list[bool] = []

    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: settings))
    monkeypatch.setattr(serve_ops_module, "configure_logging", lambda: None)
    monkeypatch.setattr(serve_ops_module, "build_logging_config", lambda: {"version": 1})
    monkeypatch.setattr("menhir.config.settings.assert_bind_safe", lambda *_a, **_kw: None)
    monkeypatch.setattr("menhir.api.server.create_app", lambda **_kw: object())
    monkeypatch.setattr(
        "menhir.infrastructure.embedding_dimensions.evaluate_embedding_compatibility",
        lambda *_a, **_kw: SimpleNamespace(blocking=False, missing_vectors=0),
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.open_graph_store",
        lambda _settings: repo,
    )
    monkeypatch.setattr(
        "uvicorn.run", lambda *_a, **_kw: started.append(True)
    )

    with caplog.at_level(logging.WARNING, logger="menhir.cli"):
        serve_ops_module.serve(host="127.0.0.1", port=_free_port())

    assert started == [True], "startup continues after the failed preflight close"
    assert _warned(caplog, "failed to close graph store after embedding preflight")
    _assert_released(repo, calls, repo_path)


def test_serve_embedding_preflight_blocks_when_store_release_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "preflight_blocking.rdb"
    repo, calls = _failing_save_repo(repo_path)
    settings = SimpleNamespace()
    started: list[bool] = []

    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: settings))
    monkeypatch.setattr(serve_ops_module, "configure_logging", lambda: None)
    monkeypatch.setattr(serve_ops_module, "build_logging_config", lambda: {"version": 1})
    monkeypatch.setattr("menhir.config.settings.assert_bind_safe", lambda *_a, **_kw: None)
    monkeypatch.setattr("menhir.api.server.create_app", lambda **_kw: object())
    monkeypatch.setattr(
        "menhir.infrastructure.embedding_dimensions.evaluate_embedding_compatibility",
        lambda *_a, **_kw: SimpleNamespace(
            blocking=True, missing_vectors=0, banner=lambda: "dimension mismatch"
        ),
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.open_graph_store",
        lambda _settings: repo,
    )
    monkeypatch.setattr(
        "uvicorn.run", lambda *_a, **_kw: started.append(True)
    )

    with (
        caplog.at_level(logging.WARNING, logger="menhir.cli"),
        pytest.raises(SystemExit) as exit_info,
    ):
        serve_ops_module.serve(host="127.0.0.1", port=_free_port())

    assert exit_info.value.code == serve_ops_module.EXIT_EMBEDDING_MISMATCH
    assert started == [], "the failed release must not skip the blocking guard"
    assert _warned(caplog, "failed to close graph store after embedding preflight")
    _assert_released(repo, calls, repo_path)


def test_beacon_reader_releases_store_when_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_path = tmp_path / "beacon_reader.rdb"
    repo, calls = _failing_save_repo(repo_path)

    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: SimpleNamespace()))
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.open_graph_store",
        lambda _settings: repo,
    )

    def fail_build(_store: object) -> object:
        raise RuntimeError("backend build failed")

    monkeypatch.setattr("menhir.infrastructure.graph_backend.build_graph_backend", fail_build)

    with pytest.raises(OSError, match="disk full"):
        beacon_module._reader()

    _assert_released(repo, calls, repo_path)


def test_beacon_generate_releases_store_when_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "beacon_generate.rdb"
    repo, calls = _failing_save_repo(repo_path)

    monkeypatch.setattr(beacon_module, "_reader", lambda: (object(), repo))
    monkeypatch.setattr("menhir.infrastructure.logging_config.configure_logging", lambda: None)
    monkeypatch.setattr(
        generation_module,
        "generate_beacon",
        lambda *a, **kw: generation_module.GenerationOutcome(
            output_path=kw.get("repo_root", "x"),
            sha256="ab" * 32,
            created=True,
            scan_fingerprint="fp",
            git_head=None,
        ),
    )

    with caplog.at_level(logging.WARNING, logger="menhir.cli.beacon"):
        result = CliRunner().invoke(
            beacon_app,
            ["proj", "--repo", "C:/repo", "--beacon-python", "C:/venv/python.exe"],
        )

    assert result.exit_code == 0, result.output
    assert _warned(caplog, "failed to close graph store")
    _assert_released(repo, calls, repo_path)


def _debugged(caplog: pytest.LogCaptureFixture, message: str) -> bool:
    return any(
        record.getMessage() == message and record.levelno == logging.DEBUG
        for record in caplog.records
    )


class _CloseCollector:
    """A typer-context stand-in that collects the ``call_on_close`` callbacks."""

    def __init__(self) -> None:
        self.callbacks: list[Callable[[], None]] = []

    def call_on_close(self, callback: Callable[[], None]) -> Callable[[], None]:
        self.callbacks.append(callback)
        return callback


def test_artifacts_service_releases_store_when_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_path = tmp_path / "artifacts.rdb"
    repo, calls = _failing_save_repo(repo_path)

    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: SimpleNamespace()))
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.open_graph_store",
        lambda _settings: repo,
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.build_graph_backend",
        lambda _store: SimpleNamespace(work_artifacts=lambda: object()),
    )
    monkeypatch.setattr(
        "menhir.services.artifact_reconciliation_service.ArtifactReconciliationService",
        lambda _repository: SimpleNamespace(),
    )

    ctx = _CloseCollector()
    artifacts_module._service(ctx)

    assert len(ctx.callbacks) == 1
    with pytest.raises(OSError, match="disk full"):
        ctx.callbacks[0]()

    _assert_released(repo, calls, repo_path)


def _open_turn_capture_recorder(
    monkeypatch: pytest.MonkeyPatch, store: object
) -> Callable[[], None]:
    """Open ``turn_capture``'s recorder over ``store`` and return its ``close``."""
    settings = SimpleNamespace(backend_url="")
    adapter = SimpleNamespace(record_turn_evidence=lambda **_kwargs: {"turn_id": "t-1"})

    monkeypatch.setattr("menhir.cli.hook._load_env", lambda: None)
    monkeypatch.setattr("menhir.cli.hook.client_namespace_pin", lambda _settings: "")
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: settings))
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.selected_graph_backend",
        lambda _settings: "neo4j",
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.open_graph_store",
        lambda _settings: store,
    )
    monkeypatch.setattr(
        "menhir.core.bootstrap.resolve_graph_extensions", lambda _settings: None
    )
    monkeypatch.setattr(
        "menhir.core.bootstrap.build_graph_adapter",
        lambda _store, _settings, extensions=None: adapter,
    )

    _record, close = turn_capture._open_recorder()
    return close


def test_turn_capture_close_releases_store_when_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "turn_capture.rdb"
    repo, calls = _failing_save_repo(repo_path)
    close = _open_turn_capture_recorder(monkeypatch, repo)

    with caplog.at_level(logging.DEBUG, logger="menhir.cli.turn_capture"):
        close()

    assert _warned(caplog, "menhir capture: graph store close failed")
    _assert_released(repo, calls, repo_path)


def test_turn_capture_close_tolerates_a_store_without_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "turn_capture_no_close.rdb"
    repo, calls = _failing_save_repo(repo_path)
    # This store is released by its own owner; the recorder sees one with no ``close``.
    with pytest.raises(OSError, match="disk full"):
        release_graph_store(repo)

    close = _open_turn_capture_recorder(monkeypatch, SimpleNamespace())

    with caplog.at_level(logging.DEBUG, logger="menhir.cli.turn_capture"):
        close()

    assert not _warned(caplog, "menhir capture: graph store close failed")
    _assert_released(repo, calls, repo_path)


@pytest.mark.asyncio
async def test_explorer_releases_owned_store_when_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_path = tmp_path / "explorer.rdb"
    repo, calls = _failing_save_repo(repo_path)

    monkeypatch.setattr("menhir.explorer.app._repo_from_settings", lambda _settings: repo)
    monkeypatch.setattr(
        "menhir.core.bootstrap.resolve_graph_extensions", lambda _extensions: None
    )

    app = create_app(settings=MemorySettings(backend_url=""))
    with pytest.raises(OSError, match="disk full"):
        async with app.router.lifespan_context(app):
            assert not repo._closed

    _assert_released(repo, calls, repo_path)


def test_hook_services_close_releases_falkor_store_when_save_fails(tmp_path: Path) -> None:
    repo_path = tmp_path / "hook_services.rdb"
    repo, calls = _failing_save_repo(repo_path)
    services = hook_bootstrap.HookServices(
        settings=MemorySettings(backend_url=""),
        neo4j=repo,
        graph_adapter=SimpleNamespace(backend=FalkorBackend(repo)),
        context_builder=None,
    )

    services.close()

    _assert_released(repo, calls, repo_path)


def test_hook_services_close_warns_when_backend_close_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail_close() -> None:
        raise OSError("close failed")

    services = hook_bootstrap.HookServices(
        settings=MemorySettings(backend_url=""),
        neo4j=None,
        graph_adapter=SimpleNamespace(backend=SimpleNamespace(close=fail_close)),
        context_builder=None,
    )

    with caplog.at_level(logging.WARNING, logger="menhir.cli.bootstrap"):
        services.close()

    assert _warned(caplog, "menhir hook: graph store close failed")


def test_bootstrap_releases_store_when_service_build_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "bootstrap_build.rdb"
    repo, calls = _failing_save_repo(repo_path)

    monkeypatch.setattr("menhir.core.bootstrap.resolve_graph_extensions", lambda *_a, **_kw: None)
    monkeypatch.setattr("menhir.core.bootstrap.open_graph_store", lambda _settings: repo)

    def fail_backend(_store: object) -> object:
        raise RuntimeError("bootstrap backend build failed")

    monkeypatch.setattr("menhir.core.bootstrap.build_graph_backend", fail_backend)

    with (
        caplog.at_level(logging.WARNING, logger="menhir.core.bootstrap"),
        pytest.raises(RuntimeError, match="bootstrap backend build failed"),
    ):
        build_memory_services(settings=MemorySettings(backend_url=""))

    assert _warned(caplog, "Failed to release graph store after startup failure")
    _assert_released(repo, calls, repo_path)


@pytest.mark.asyncio
async def test_cleanup_releases_partial_store_when_backend_rebuild_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "cleanup_partial.rdb"
    repo, calls = _failing_save_repo(repo_path)
    partial: dict[str, object] = {}

    monkeypatch.setattr("menhir.core.bootstrap.resolve_graph_extensions", lambda *_a, **_kw: None)
    monkeypatch.setattr("menhir.core.bootstrap.open_graph_store", lambda _settings: repo)

    def fail_backend(_store: object) -> object:
        raise RuntimeError("backend rebuild failed during cleanup")

    monkeypatch.setattr("menhir.core.bootstrap.build_graph_backend", fail_backend)
    monkeypatch.setattr("menhir.infrastructure.graph_backend.build_graph_backend", fail_backend)

    with pytest.raises(RuntimeError, match="backend rebuild failed during cleanup"):
        build_memory_services(settings=MemorySettings(backend_url=""), _partial_resources=partial)

    assert list(partial) == ["neo4j"]
    with caplog.at_level(logging.WARNING, logger="menhir.core.runtime"):
        await runtime_module._cleanup_built_artifacts(SimpleNamespace(**partial))

    _assert_released(repo, calls, repo_path)


def test_build_hook_services_releases_store_when_adapter_build_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "hook_services_adapter.rdb"
    repo, calls = _failing_save_repo(repo_path)

    monkeypatch.setattr(hook_bootstrap, "selected_graph_backend", lambda _settings: "falkor")
    monkeypatch.setattr(hook_bootstrap, "acquire_graph_store_ownership", lambda _store: None)
    monkeypatch.setattr(hook_bootstrap, "open_graph_store", lambda _settings: repo)
    monkeypatch.setattr("menhir.core.bootstrap.resolve_graph_extensions", lambda *_a, **_kw: None)

    def fail_adapter(_store: object, _settings: object, extensions: object = None) -> object:
        raise RuntimeError("hook adapter build failed")

    monkeypatch.setattr("menhir.core.bootstrap.build_graph_adapter", fail_adapter)

    with (
        caplog.at_level(logging.DEBUG, logger="menhir.cli.bootstrap"),
        pytest.raises(RuntimeError, match="hook adapter build failed"),
    ):
        hook_bootstrap.build_hook_services(settings=MemorySettings(backend_url=""))

    assert _debugged(caplog, "menhir hook: graph store release failed")
    _assert_released(repo, calls, repo_path)


def test_turn_capture_open_releases_store_when_adapter_build_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_path = tmp_path / "turn_capture_open.rdb"
    repo, calls = _failing_save_repo(repo_path)

    monkeypatch.setattr("menhir.cli.hook._load_env", lambda: None)
    monkeypatch.setattr("menhir.cli.hook.client_namespace_pin", lambda _settings: "")
    monkeypatch.setattr(
        MemorySettings, "from_env", staticmethod(lambda: SimpleNamespace(backend_url=""))
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.selected_graph_backend",
        lambda _settings: "falkor",
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.acquire_graph_store_ownership",
        lambda _store: None,
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graph_backend.open_graph_store",
        lambda _settings: repo,
    )
    monkeypatch.setattr(
        "menhir.core.bootstrap.resolve_graph_extensions", lambda _settings: None
    )

    def fail_adapter(_store: object, _settings: object, extensions: object = None) -> object:
        raise RuntimeError("turn capture adapter build failed")

    monkeypatch.setattr("menhir.core.bootstrap.build_graph_adapter", fail_adapter)

    with (
        caplog.at_level(logging.DEBUG, logger="menhir.cli.turn_capture"),
        pytest.raises(RuntimeError, match="turn capture adapter build failed"),
    ):
        turn_capture._open_recorder()

    assert _debugged(caplog, "menhir capture: graph store release failed")
    _assert_released(repo, calls, repo_path)
