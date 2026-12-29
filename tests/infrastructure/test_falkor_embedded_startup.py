"""Offline and live qualification tests for embedded FalkorDBLite normal startup (#109)."""

from __future__ import annotations

import builtins
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.cli import up as cli_up
from menhir.cli._backend_context import BackendContextBuilder
from menhir.cli.bootstrap import build_hook_services
from menhir.config import MemorySettings, graph_backend_config
from menhir.core import runtime as core_runtime
from menhir.core import runtime_preflight
from menhir.core.runtime import start_runtime, stop_runtime
from menhir.infrastructure import graph_backend
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import (
    build_graph_backend,
    initialize_embedded_graph_snapshot,
    open_graph_snapshot,
    open_graph_store,
    resolve_falkor_database,
    resolve_falkor_db_path,
    selected_graph_backend,
)
from menhir.infrastructure.neo4j import Neo4jRepository


def test_settings_from_env_loads_graph_backend_and_defaults_to_neo4j(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.delenv("MENHIR_FALKOR_PATH", raising=False)
    monkeypatch.delenv("MENHIR_FALKOR_DATABASE", raising=False)
    default_settings = MemorySettings.from_env()
    assert default_settings.graph_backend == "neo4j"
    assert selected_graph_backend(default_settings) == "neo4j"
    assert resolve_falkor_database(default_settings) == "menhir"

    db_file = tmp_path / "local.rdb"
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "Falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(db_file))
    monkeypatch.setenv("NEO4J_DATABASE", "custom_neo4j_db")
    falkor_settings = MemorySettings.from_env()
    assert falkor_settings.graph_backend == "falkor"
    assert selected_graph_backend(falkor_settings) == "falkor"
    assert resolve_falkor_db_path(falkor_settings) == db_file.resolve()
    # Canonical Falkor graph name is decoupled from NEO4J_DATABASE.
    assert resolve_falkor_database(falkor_settings) == "menhir"


@pytest.mark.parametrize(
    ("installed", "refused"), [("0.11.0", True), ("0.14.0", True), ("1.0.0", False), ("1.0.1", False)]
)
def test_an_older_falkor_runtime_is_refused(
    monkeypatch: pytest.MonkeyPatch, installed: str, refused: bool
) -> None:
    monkeypatch.setattr(graph_backend_config.importlib.metadata, "version", lambda _name: installed)
    if not refused:
        graph_backend_config.require_current_falkor_runtime()
        return
    with pytest.raises(RuntimeError, match=f"falkordblite {installed} is no longer supported"):
        graph_backend_config.require_current_falkor_runtime()


def test_an_older_falkor_runtime_is_refused_before_the_file_is_touched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("redislite.falkordb_client")
    monkeypatch.setattr(graph_backend_config.importlib.metadata, "version", lambda _name: "0.11.0")
    store = FalkorLiteRepository(path=tmp_path / "old.rdb")
    with pytest.raises(RuntimeError, match="no longer supported"):
        store.execute("RETURN 1 AS ok")
    assert list(tmp_path.iterdir()) == []


def test_selected_graph_backend_fails_closed_on_invalid_value() -> None:
    bad = MemorySettings(graph_backend="sqlite")
    with pytest.raises(ValueError, match="Unsupported MENHIR_GRAPH_BACKEND"):
        selected_graph_backend(bad)


def test_resolve_falkor_db_path_rejects_directory(tmp_path: Path) -> None:
    bad = MemorySettings(graph_backend="falkor", falkor_db_path=str(tmp_path))
    with pytest.raises(ValueError, match="not a directory"):
        resolve_falkor_db_path(bad)


def test_open_graph_store_falkor_raises_actionable_error_when_runtime_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_import = builtins.__import__

    def _block_redislite(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "redislite" or name.startswith("redislite."):
            raise ImportError("simulated missing falkordblite")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_redislite)
    monkeypatch.delitem(sys.modules, "redislite.falkordb_client", raising=False)
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(tmp_path / "missing-runtime.rdb"),
    )
    with pytest.raises(RuntimeError, match="archolith-menhir\\[falkor\\]"):
        open_graph_store(settings)


def _forbid_redislite_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly on any redislite import, proving refusal precedes it."""
    real_import = builtins.__import__

    def _blocked(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "redislite" or name.startswith("redislite."):
            raise AssertionError("redislite imported before ignored arguments were refused")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked)


def _falkor_settings(tmp_path: Path) -> MemorySettings:
    return MemorySettings(
        graph_backend="falkor", falkor_db_path=str(tmp_path / "refuse.rdb")
    )


@pytest.mark.parametrize("argument", ["database", "user", "password"])
def test_open_graph_store_falkor_refuses_ignored_connection_argument(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argument: str
) -> None:
    _forbid_redislite_import(monkeypatch)
    with pytest.raises(ValueError, match=argument):
        open_graph_store(_falkor_settings(tmp_path), **{argument: "ignored-value"})


def test_open_graph_store_falkor_refuses_extra_kwarg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _forbid_redislite_import(monkeypatch)
    with pytest.raises(ValueError, match="connect_timeout"):
        open_graph_store(_falkor_settings(tmp_path), connect_timeout=5)


def test_open_graph_store_falkor_refusal_omits_password_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _forbid_redislite_import(monkeypatch)
    secret = "do-not-echo-this-secret"
    with pytest.raises(ValueError) as excinfo:
        open_graph_store(_falkor_settings(tmp_path), password=secret)
    message = str(excinfo.value)
    assert "password" in message
    assert secret not in message


def test_open_graph_store_falkor_refusal_names_arguments_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _forbid_redislite_import(monkeypatch)
    with pytest.raises(ValueError) as excinfo:
        open_graph_store(
            _falkor_settings(tmp_path), password="pw", database="db", zeta=1, alpha=2
        )
    message = str(excinfo.value)
    positions = [message.index(name) for name in ("database", "password", "alpha", "zeta")]
    assert positions == sorted(positions)


def test_open_graph_store_falkor_mode_builds_neo4j_repository_when_uri_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _forbid_redislite_import(monkeypatch)
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(tmp_path / "unused.rdb"),
        neo4j_user="neo4j-user",
        neo4j_password="neo4j-secret",
    )
    repository = open_graph_store(
        settings, uri="bolt://127.0.0.1:7687", database="instance-db"
    )
    try:
        assert isinstance(repository, Neo4jRepository)
        assert repository.uri == "bolt://127.0.0.1:7687"
        assert repository.database == "instance-db"
    finally:
        repository.close()


def test_open_graph_store_without_settings_or_arguments_raises_value_error() -> None:
    with pytest.raises(ValueError, match="settings or explicit connection arguments") as excinfo:
        open_graph_store()
    message = str(excinfo.value)
    for name in ("uri", "database", "user", "password"):
        assert name in message


def test_open_graph_store_partial_arguments_raise_value_error_hiding_password() -> None:
    secret = "secret-value"
    with pytest.raises(ValueError, match="settings or explicit connection arguments") as excinfo:
        open_graph_store(uri="bolt://127.0.0.1:7687", password=secret)
    message = str(excinfo.value)
    assert secret not in message
    for name in ("database", "user"):
        assert name in message


def test_open_graph_store_explicit_arguments_without_settings_build_neo4j_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_repository(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return "neo4j-repository"

    monkeypatch.setattr("menhir.infrastructure.neo4j.Neo4jRepository", _fake_repository)
    repository = open_graph_store(
        None,
        uri="bolt://127.0.0.1:7687",
        database="instance-db",
        user="neo4j-user",
        password="neo4j-secret",
    )
    assert repository == "neo4j-repository"
    assert captured == {
        "uri": "bolt://127.0.0.1:7687",
        "database": "instance-db",
        "user": "neo4j-user",
        "password": "neo4j-secret",
    }


@pytest.mark.parametrize("explicit_path", [False, True])
def test_runtime_preflight_routes_falkor_without_probing_neo4j(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, explicit_path: bool
) -> None:
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path))
    db_file = tmp_path / ("preflight.rdb" if explicit_path else "menhir.rdb")
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(db_file) if explicit_path else "",
        neo4j_uri="bolt://127.0.0.1:1",
    )

    def _forbid_neo4j(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("check_neo4j_connectivity must not be called for falkor backend")

    probed: list[tuple[Path, str]] = []

    def _fake_probe(
        path: Path,
        *,
        database: str = "menhir",
        expected_embedding_dim: int | None = None,
        health_out: dict[str, Any] | None = None,
    ) -> bool:
        _ = (expected_embedding_dim, health_out)
        probed.append((path, database))
        return True

    monkeypatch.setattr(runtime_preflight, "check_neo4j_connectivity", _forbid_neo4j)
    monkeypatch.setattr(graph_backend, "probe_falkor_connection", _fake_probe)
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(runtime_preflight, "expected_graphiti_embedding_dimension", lambda _s: None)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda **_kw: False)

    caps = runtime_preflight.collect_runtime_capabilities(settings, require_venv=False)
    assert probed == [(db_file.resolve(), "menhir")]
    assert caps.neo4j_ready is True
    assert caps.neo4j_status == runtime_preflight.NEO4J_OK
    assert not any("Neo4j" in f or "Falkor" in f for f in caps.failures)


def test_runtime_preflight_falkor_failure_marks_reads_not_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(tmp_path / "broken.rdb"),
    )

    def _fail_probe(
        _path: Path,
        *,
        database: str = "menhir",
        expected_embedding_dim: int | None = None,
        health_out: dict[str, Any] | None = None,
    ) -> bool:
        _ = (database, expected_embedding_dim, health_out)
        raise RuntimeError("falkordblite unavailable")

    monkeypatch.setattr(graph_backend, "probe_falkor_connection", _fail_probe)
    monkeypatch.setattr(runtime_preflight, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda **_kw: False)

    caps = runtime_preflight.collect_runtime_capabilities(settings, require_venv=False)
    assert caps.neo4j_ready is False
    assert caps.reads_ready is False
    assert any("FalkorDBLite" in f for f in caps.failures)


def test_hook_services_route_online_for_embedded_falkor_when_backend_url_set(
    tmp_path: Path,
) -> None:
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(tmp_path / "owned-by-server.rdb"),
        backend_url="http://127.0.0.1:8765",
    )
    svc = build_hook_services(settings)
    assert svc.neo4j is None
    assert isinstance(svc.graph_adapter, BackendContextBuilder)
    assert svc.context_builder is svc.graph_adapter


def test_prompt_and_postcompact_hooks_execute_online_embedded_falkor_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exercise both prompt and post-compaction hooks against the REAL FastAPI
    `/api/internal/backend/{operation}` ASGI router + RuntimeMemoryBackend (no mocked HTTP
    responses), proving `exclude_todo_uuids` on `build_context` and `limit` on
    `list_temporal_in_window` dispatch cleanly without server-side TypeError."""
    import io
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    import httpx
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from menhir.api.routes import router as api_router
    from menhir.cli import hook as cli_hook
    from menhir.infrastructure.telemetry.store import telemetry_store

    # Hermetic isolation: never touch the developer's real HOME/.claude or telemetry DB.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(telemetry_store, "db_path", tmp_path / "telemetry.db")

    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(tmp_path / "owned-by-server.rdb"))
    monkeypatch.setenv("MENHIR_BACKEND_URL", "http://testserver")
    monkeypatch.setattr(cli_hook, "_load_env", lambda: None)

    graph_adapter = SimpleNamespace(
        fetch_flagged_memories=MagicMock(
            return_value=[{"uuid": "pin-1", "name": "Pinned Rule", "summary": "Always verify parity."}]
        ),
        list_todos=MagicMock(
            return_value=[
                {
                    "uuid": "todo-1",
                    "name": "Finish #109",
                    "content": "Ship embedded startup",
                    "status": "open",
                    "priority": "high",
                }
            ]
        ),
        list_temporal_in_window=MagicMock(return_value=[]),
    )
    context_builder = SimpleNamespace(
        build_context=AsyncMock(
            return_value={
                "query": "Explain the FalkorDBLite startup architecture",
                "context": "Recalled remote embedded context.",
                "token_estimate": 12,
                "memory_count": 1,
                "truncated": False,
                "preset": "knowledge",
            }
        )
    )
    fake_ctx = SimpleNamespace(
        built=SimpleNamespace(
            graph_adapter=graph_adapter,
            context_builder=context_builder,
            settings=SimpleNamespace(graph_backend="falkor"),
        ),
        session=SimpleNamespace(session_id="server-sess", user_id="server-user"),
        capabilities=SimpleNamespace(startup_mode="full", reads_ready=True, enrichment_ready=True),
    )

    app = FastAPI()
    app.include_router(api_router)
    app.state.runtime_ctx = fake_ctx

    real_async_client = httpx.AsyncClient
    test_client = TestClient(app, raise_server_exceptions=False)

    class _SyncASGITestClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def __enter__(self) -> TestClient:
            return test_client

        def __exit__(self, *_exc: object) -> None:
            return None

    def _async_asgi_client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return real_async_client(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        )

    monkeypatch.setattr(httpx, "Client", _SyncASGITestClient)
    monkeypatch.setattr(httpx, "AsyncClient", _async_asgi_client)

    # 1. Prompt hook executes fast-path reads AND build_context with exclude_todo_uuids over ASGI.
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "s-prompt",
                    "prompt": "Explain the FalkorDBLite startup architecture",
                }
            )
        ),
    )
    cli_hook._run_prompt_impl(query=None, max_tokens=1500, frequency=0, workspace="archolith")
    prompt_out = capsys.readouterr().out
    assert "Pinned Rule" in prompt_out
    assert "Ship embedded startup" in prompt_out
    assert "Recalled remote embedded context." in prompt_out

    assert graph_adapter.list_temporal_in_window.call_args.kwargs.get("limit") == 10
    assert context_builder.build_context.call_args.kwargs.get("exclude_todo_uuids") == {"todo-1"}

    # 2. Post-compaction hook executes the exact same real ASGI dispatch path without crashing.
    graph_adapter.fetch_flagged_memories.reset_mock()
    graph_adapter.list_todos.reset_mock()
    graph_adapter.list_temporal_in_window.reset_mock()
    context_builder.build_context.reset_mock()

    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "s-compact",
                    "source": "compact",
                    "compact_summary": "Continue FalkorDBLite startup work",
                }
            )
        ),
    )
    cli_hook._run_postcompact_impl(max_tokens=1500, workspace="archolith")
    compact_out = capsys.readouterr().out
    assert "Pinned Rule" in compact_out
    assert "Ship embedded startup" in compact_out
    assert "Recalled remote embedded context." in compact_out
    assert graph_adapter.fetch_flagged_memories.call_count == 1
    assert graph_adapter.list_todos.call_count == 1
    assert graph_adapter.list_temporal_in_window.call_count == 1
    assert graph_adapter.list_temporal_in_window.call_args.kwargs.get("limit") == 10
    assert context_builder.build_context.call_count == 1
    assert context_builder.build_context.call_args.kwargs.get("exclude_todo_uuids") == {"todo-1"}


async def test_initialize_services_awaits_async_graphiti_cleanup_on_build_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When build_memory_services fails after constructing GraphitiClient inside an async event
    loop, _initialize_services must await GraphitiClient.close() via _cleanup_built_artifacts
    rather than closing/discarding the coroutine."""
    from types import SimpleNamespace

    from menhir.core import bootstrap as core_bootstrap

    closed = {"store": False, "graphiti": False}

    class _FakeStore:
        def close(self) -> None:
            closed["store"] = True

    class _FakeBackend:
        name = "falkor"

        def build_graphiti_driver(self) -> object:
            return object()

        def close(self) -> None:
            closed["store"] = True

    class _FakeGraphitiClient:
        async def close(self) -> None:
            closed["graphiti"] = True

    fake_caps = SimpleNamespace(
        startup_mode="full",
        venv_ready=True,
        neo4j_ready=True,
        reads_ready=True,
        llm_ready=False,
        reranker_ready=False,
        enrichment_ready=False,
        failures=[],
    )
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(tmp_path / "cleanup-test.rdb"),
        recall_rerank_enabled=False,
        benchmark_mode=True,
    )

    monkeypatch.setattr("menhir.core.runtime_init.collect_runtime_capabilities", lambda *_a, **_kw: fake_caps)
    monkeypatch.setattr(core_bootstrap, "open_graph_store", lambda _s: _FakeStore())
    monkeypatch.setattr(core_bootstrap, "build_graph_backend", lambda _store: _FakeBackend())
    monkeypatch.setattr(
        core_bootstrap.GraphitiClient,
        "from_settings_with_capabilities",
        staticmethod(lambda *_a, **_kw: _FakeGraphitiClient()),
    )
    monkeypatch.setattr(
        core_bootstrap,
        "RecallService",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("injected RecallService failure")),
    )

    with pytest.raises(RuntimeError, match="injected RecallService failure"):
        await core_runtime._initialize_services(settings)

    assert closed["graphiti"] is True
    assert closed["store"] is True


def test_menhir_up_rejects_compose_neo4j_in_falkor_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_FALKOR_PATH={tmp_path / 'up.rdb'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(tmp_path / "up.rdb"))
    monkeypatch.setattr(cli_up, "find_home", lambda _start=None, explicit=False, create=True: tmp_path)
    monkeypatch.setattr(cli_up, "apply_setup", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        cli_up,
        "wait_for_neo4j",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("wait_for_neo4j must not run")),
    )
    monkeypatch.setattr(
        cli_up,
        "compose_neo4j_up",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("compose_neo4j_up must not run")),
    )

    from typer.testing import CliRunner
    import typer

    app = typer.Typer()
    app.command()(cli_up.up)
    result = CliRunner().invoke(app, ["--compose-neo4j", "--check"])
    assert result.exit_code != 0
    assert "embedded FalkorDBLite needs no Neo4j container" in result.output


@pytest.mark.online
@pytest.mark.timeout(180)
async def test_embedded_falkor_full_runtime_lifecycle_degraded_failure_cleanup_and_interop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qualify full embedded FalkorDBLite startup without any Neo4j server:
    1. Migration/snapshot-to-startup default graph name ('menhir') interoperability.
    2. Hook exclusive-ownership enforcement while an embedded server owns menhir.rdb.
    3. Failure injection inside prepare_memory_runtime releases ownership cleanly.
    4. Full start_runtime() -> public ingest_service admission -> public recall ->
       stop_runtime() -> restart start_runtime() -> public recall persistence.
    """
    pytest.importorskip("redislite.falkordb_client")
    monkeypatch.setattr("menhir.core.runtime_saga._saga_admission_refusal", None)

    db_file = tmp_path / "menhir-embedded.rdb"
    ns = f"ns-lifecycle-{uuid4().hex[:8]}"
    migrated_uuid = f"mig-{uuid4().hex}"

    # 1. Migration/snapshot-to-startup interoperability with default graph name ('menhir').
    base_settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(db_file),
        neo4j_uri="bolt://127.0.0.1:1",
        neo4j_database="neo4j",  # Deliberately different from canonical Falkor 'menhir'.
        recall_rerank_enabled=False,
        benchmark_mode=True,
    )
    initialize_embedded_graph_snapshot(db_file)
    with open_graph_snapshot(
        base_settings, uri="", embedded_path=db_file, read_only=False
    ) as snap:
        snap.execute(
            "CREATE (:Entity {uuid: $u, name: 'Migrated Node', namespace: $ns, "
            "group_id: $ns, scope: 'PERSISTENT', freshness: 'ACTIVE', "
            "created_at: '2026-12-06T12:00:00Z'})",
            {"u": migrated_uuid, "ns": ns},
        )
        snap.persist_snapshot()

    # Open through normal open_graph_store(base_settings) without any database override.
    with open_graph_store(base_settings) as store:
        backend = build_graph_backend(store)
        assert backend.name == "falkor"
        assert backend.fetch_memory_by_uuid(migrated_uuid, namespace=ns) is not None

        # 2. While the embedded store is exclusively owned, CLI hooks without MENHIR_BACKEND_URL
        #    must fail with an actionable error instead of weakening the exclusive lock.
        with pytest.raises(RuntimeError, match="MENHIR_BACKEND_URL"):
            build_hook_services(base_settings)

    # 3. Failure injection during start_runtime() after build_memory_services() opens the store
    #    must close the embedded repository and release the file lock cleanly.
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda **_kw: False)
    monkeypatch.setattr(runtime_preflight, "venv_guard_applies", lambda: False)
    real_prepare = core_runtime.prepare_memory_runtime

    async def _boom_prepare(_built: Any) -> None:
        raise RuntimeError("injected prepare_memory_runtime failure")

    monkeypatch.setattr("menhir.core.runtime_init.prepare_memory_runtime", _boom_prepare)
    try:
        with pytest.raises(RuntimeError, match="injected prepare_memory_runtime failure"):
            await start_runtime(base_settings)
    finally:
        monkeypatch.setattr("menhir.core.runtime_init.prepare_memory_runtime", real_prepare)
        await stop_runtime()

    # 4. Degraded normal startup via start_runtime() -> public ingest_service admission ->
    #    public adapter read -> stop_runtime() -> restart -> verify persistence.
    ctx1 = await start_runtime(base_settings)
    try:
        assert build_graph_backend(ctx1.built.neo4j).name == "falkor"
        assert ctx1.capabilities is not None
        assert ctx1.capabilities.neo4j_ready is True

        ingest_res = await ctx1.built.ingest_service.queue_episode_for_enrichment(
            episode="Embedded FalkorDBLite survived normal runtime startup and restart.",
            session=ctx1.session,
            source="agent",
            namespace=ns,
            store_only=True,
        )
        assert ingest_res.episode_id
        admitted_uuid = ingest_res.episode_id

        overview1 = ctx1.built.graph_adapter.fetch_memory_overview(namespace=ns)
        assert overview1["entity_count"] == 1
        assert overview1["episode_count"] >= 1
    finally:
        await stop_runtime()

    # Restart full runtime against the exact same .rdb file and verify both the migrated entity
    # and the publicly admitted episode persisted across shutdown/restart.
    ctx2 = await start_runtime(base_settings)
    try:
        assert build_graph_backend(ctx2.built.neo4j).name == "falkor"
        assert ctx2.built.graph_adapter.fetch_memory_by_uuid(migrated_uuid, namespace=ns) is not None
        assert ctx2.built.graph_adapter.fetch_memory_by_uuid(admitted_uuid, namespace=ns) is not None
        recent = ctx2.built.graph_adapter.fetch_recent_memories(limit=10, namespace=ns)
        recent_uuids = {row["uuid"] for row in recent}
        assert migrated_uuid in recent_uuids
        assert admitted_uuid in recent_uuids
    finally:
        await stop_runtime()


@pytest.mark.online
@pytest.mark.timeout(180)
async def test_embedded_falkor_enrichment_ready_startup_scheduler_and_semantic_recall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qualify an enrichment-ready embedded FalkorDBLite runtime (benchmark_mode=False) with
    deterministic local provider stubs:
    1. Maintenance scheduler starts under benchmark_mode=False.
    2. Public non-store-only admission runs through the background enrichment worker to READY.
    3. Resolved Graphiti twin :Episodic node and extracted :Entity exist in FalkorDBLite.
    4. Public ContextBuilderService.build_context() retrieves the enriched memory text.
    5. Clean stop_runtime() + restart start_runtime() preserves READY state, twin node, and
       semantic recall of the enriched memory."""
    import asyncio
    from types import SimpleNamespace

    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "menhir-enrichment-ready.rdb"
    ns = f"ns-enrich-{uuid4().hex[:8]}"
    entity_name = "FalkorDBLite Embedded Engine"
    enriched_summary = "FalkorDBLite enrichment-ready startup qualified with scheduler active."
    deterministic_vec = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(db_file),
        neo4j_uri="bolt://127.0.0.1:1",
        local_llm_embed_model="nomic-embed-text",
        recall_rerank_enabled=False,
        benchmark_mode=False,
    )

    # Controlled local provider preflight so capabilities.enrichment_ready is True without
    # requiring an external LLM server in the disposable test container.
    monkeypatch.setattr(runtime_preflight, "venv_guard_applies", lambda: False)
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda **_kw: True)
    monkeypatch.setattr(runtime_preflight, "expected_graphiti_embedding_dimension", lambda _s: None)

    ctx = await start_runtime(settings)
    resolved_twin_uuid = ""
    extracted_entity_uuid = f"ent-{uuid4().hex}"
    try:
        assert build_graph_backend(ctx.built.neo4j).name == "falkor"
        assert ctx.capabilities is not None
        assert ctx.capabilities.neo4j_ready is True
        assert ctx.capabilities.enrichment_ready is True
        # Real maintenance scheduler started under benchmark_mode=False.
        assert ctx.scheduler is not None

        async def _deterministic_embed_query(_text: str) -> list[float]:
            return list(deterministic_vec)

        async def _deterministic_add_episode(
            *,
            name: str,
            episode_body: str,
            source_description: str,
            reference_time: Any,
            episode_uuid: str | None = None,
            attempt: int = 0,
            group_id: str | None = None,
            new_episode_uuid: str | None = None,
            publish_fence: Any = None,
            **_extra: Any,
        ) -> Any:
            _ = (source_description, reference_time, episode_uuid, attempt, publish_fence)
            twin_uuid = new_episode_uuid or f"twin-{uuid4().hex}"
            gid = group_id or ns
            ctx.built.neo4j.execute(
                "CREATE (ep:Episodic {uuid: $twin, name: $name, content: $body, "
                "group_id: $gid, namespace: $ns, source: 'agent', scope: 'PERSISTENT', "
                "freshness: 'ACTIVE', created_at: '2026-12-06T12:00:00Z'}) "
                "CREATE (e:Entity {uuid: $euuid, name: $ename, summary: $esum, "
                "group_id: $gid, namespace: $ns, scope: 'PERSISTENT', freshness: 'ACTIVE', "
                "name_embedding: vecf32($vec), created_at: '2026-12-06T12:00:00Z'}) "
                "CREATE (ep)-[:MENTIONS {uuid: $muuid, group_id: $gid}]->(e)",
                {
                    "twin": twin_uuid,
                    "name": name,
                    "body": episode_body,
                    "gid": gid,
                    "ns": ns,
                    "euuid": extracted_entity_uuid,
                    "ename": entity_name,
                    "esum": enriched_summary,
                    "vec": deterministic_vec,
                    "muuid": f"m-{uuid4().hex}",
                },
            )
            return SimpleNamespace(
                episode=SimpleNamespace(uuid=twin_uuid, name=name, content=episode_body),
                nodes=[SimpleNamespace(uuid=extracted_entity_uuid, name=entity_name, summary=enriched_summary)],
                edges=[],
                episodic_edges=[],
            )

        monkeypatch.setattr(ctx.built.graphiti_client, "embed_query", _deterministic_embed_query)
        monkeypatch.setattr(ctx.built.graphiti_client, "add_episode", _deterministic_add_episode)

        # Admit an episode through the public non-store-only intake path.
        admitted = await ctx.built.ingest_service.queue_episode_for_enrichment(
            episode=enriched_summary,
            session=ctx.session,
            source="agent",
            namespace=ns,
            store_only=False,
        )
        assert admitted.episode_id

        # Wait for the real background enrichment worker to transition the episode to READY.
        status: dict[str, Any] | None = None
        for _ in range(150):
            status = ctx.built.graph_adapter.fetch_episode_processing(admitted.episode_id)
            if status and status.get("processing_state") in {"READY", "FAILED"}:
                break
            await asyncio.sleep(0.1)

        assert status is not None
        assert status.get("processing_state") == "READY", f"Enrichment did not reach READY: {status}"
        resolved_twin_uuid = str(status.get("resolved_episode_uuid") or "")
        assert resolved_twin_uuid, f"Expected resolved Graphiti twin UUID in status: {status}"
        assert ctx.built.graph_adapter.fetch_memory_by_uuid(resolved_twin_uuid, namespace=ns) is not None
        assert ctx.built.graph_adapter.fetch_memory_by_uuid(extracted_entity_uuid, namespace=ns) is not None

        # Exercise public semantic recall / context builder against embedded FalkorDBLite.
        ctx_result = await ctx.built.context_builder.build_context(
            entity_name,
            max_tokens=800,
            namespace=ns,
        )
        assert entity_name in ctx_result.context or enriched_summary in ctx_result.context
    finally:
        await stop_runtime()

    # Verify clean shutdown released the exclusive .rdb lock and persisted enriched state + recall.
    ctx_reopen = await start_runtime(settings)
    try:
        async def _deterministic_embed_query_reopen(_text: str) -> list[float]:
            return list(deterministic_vec)

        monkeypatch.setattr(ctx_reopen.built.graphiti_client, "embed_query", _deterministic_embed_query_reopen)

        reopen_status = ctx_reopen.built.graph_adapter.fetch_episode_processing(admitted.episode_id)
        assert reopen_status is not None
        assert reopen_status.get("processing_state") == "READY"
        assert ctx_reopen.built.graph_adapter.fetch_memory_by_uuid(resolved_twin_uuid, namespace=ns) is not None
        assert ctx_reopen.built.graph_adapter.fetch_memory_by_uuid(extracted_entity_uuid, namespace=ns) is not None

        reopen_ctx = await ctx_reopen.built.context_builder.build_context(
            entity_name,
            max_tokens=800,
            namespace=ns,
        )
        assert entity_name in reopen_ctx.context or enriched_summary in reopen_ctx.context
    finally:
        await stop_runtime()


def test_resolve_falkor_db_path_rejects_relative_path() -> None:
    bad = MemorySettings(graph_backend="falkor", falkor_db_path="relative/menhir.rdb")
    with pytest.raises(ValueError, match="absolute path"):
        resolve_falkor_db_path(bad)


def test_falkor_close_releases_lock_when_save_fails(tmp_path: Path) -> None:
    """Context-manager teardown (__exit__ -> close(force=True)) must still close _db,
    release the OS file lock, and mark _closed when save() raises, while propagating
    the save error (preserving non-force close() recovery semantics tested in test_falkor.py)."""
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "save-fail.rdb")
    repo._acquire_file_lock()
    assert repo._lock_fd is not None

    closed_db = False

    class _FailingClient:
        def save(self) -> None:
            raise RuntimeError("disk full")

    class _FakeDb:
        client = _FailingClient()

        def close(self) -> None:
            nonlocal closed_db
            closed_db = True

    repo._db = _FakeDb()

    with pytest.raises(RuntimeError, match="disk full"):
        with repo:
            pass

    assert closed_db is True
    assert repo._lock_fd is None
    assert repo._closed is True


def test_hook_cli_run_surfaces_falkor_busy_backend_url_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Driving `menhir hook run` via CliRunner must surface the MENHIR_BACKEND_URL hint
    in stderr and in the degraded payload when the embedded Falkor store is busy."""
    from typer.testing import CliRunner

    from menhir.cli import bootstrap as cli_bootstrap
    from menhir.cli import hook as cli_hook
    from menhir.infrastructure.falkor import FalkorStoreBusy

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(tmp_path / "busy.rdb"))
    monkeypatch.delenv("MENHIR_BACKEND_URL", raising=False)
    monkeypatch.setattr(cli_hook, "_load_env", lambda: None)

    def _busy_open(*_args: Any, **_kwargs: Any) -> Any:
        raise FalkorStoreBusy("owned by server pid 999")

    monkeypatch.setattr(cli_bootstrap, "open_graph_store", _busy_open)

    runner = CliRunner()
    result = runner.invoke(
        cli_hook.hook_app,
        ["run", "--frequency", "0", "--event", "prompt"],
        input='{"session_id": "s-busy", "prompt": "check busy hint"}',
    )
    assert result.exit_code == 0
    combined = (result.stdout or "") + (result.stderr or "")
    assert "MENHIR_BACKEND_URL" in combined


def test_hook_cli_run_redacts_credential_in_exception_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Driving `menhir hook run` via CliRunner must surface the exception message with any
    credential redacted in both stderr and the degraded payload, never the secret itself."""
    from typer.testing import CliRunner

    from menhir.cli import hook as cli_hook

    secret = "ghp_" + "A1" * 18

    def _raise_with_secret(**_kwargs: Any) -> None:
        raise RuntimeError(f"backend exploded token {secret} while recalling")

    monkeypatch.setattr(cli_hook, "_run_prompt_impl", _raise_with_secret)

    runner = CliRunner()
    result = runner.invoke(
        cli_hook.hook_app,
        ["run", "--frequency", "0", "--event", "prompt"],
        input='{"session_id": "s-secret", "prompt": "check secret scrub"}',
    )
    assert result.exit_code == 0
    assert secret not in (result.stdout or "")
    assert secret not in (result.stderr or "")
    assert "[REDACTED" in (result.stdout or "")
    assert "[REDACTED" in (result.stderr or "")


def test_turn_capture_routes_over_http_for_falkor_with_pinned_namespace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline test: falkor + MENHIR_BACKEND_URL routes turn capture over HTTP with the
    pinned namespace, never opens the local store, and writes nothing to stdout."""
    import io
    import json

    import httpx

    from menhir.cli import hook as cli_hook
    from menhir.cli.turn_capture import run_capture
    from menhir.infrastructure import graph_backend

    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(tmp_path / "owned.rdb"))
    monkeypatch.setenv("MENHIR_BACKEND_URL", "http://testserver")
    monkeypatch.setattr(cli_hook, "_load_env", lambda: None)
    monkeypatch.setattr(cli_hook, "client_namespace_pin", lambda _s: "pinned-ns")

    def _forbid_open(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("open_graph_store must not be called when MENHIR_BACKEND_URL is set")

    monkeypatch.setattr(graph_backend, "open_graph_store", _forbid_open)

    posted: list[tuple[str, dict[str, Any]]] = []

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"turn_id": "t-1", "recorded": True}

    class _FakeSyncClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeSyncClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def post(self, url: str, json: dict[str, Any], headers: dict[str, str]) -> _FakeResp:  # noqa: A002
            _ = headers
            posted.append((url, json))
            return _FakeResp()

    monkeypatch.setattr(httpx, "Client", _FakeSyncClient)

    payload = {
        "session_id": "sess-cap-1",
        "prompt": "Remember that our production FalkorDB store lives in /srv/menhir/menhir.rdb.",
    }
    ok = run_capture(stdin=io.StringIO(json.dumps(payload)), namespace="ignored-ns")
    captured = capsys.readouterr()

    assert ok is True
    assert captured.out == ""
    assert len(posted) == 1
    url, body = posted[0]
    assert url.endswith("/api/internal/backend/record_turn_evidence")
    assert body["namespace"] == "pinned-ns"
    assert "production FalkorDB store" in body["text"]


@pytest.mark.online
@pytest.mark.timeout(120)
def test_turn_capture_records_evidence_while_server_owns_falkor_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Online test: while a server holds the embedded FalkorDBLite store open, turn capture
    with MENHIR_BACKEND_URL posts through the real FastAPI internal router and persists a
    TurnEvidence node in the owned store."""
    import io
    import json
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from menhir.api.routes import router as api_router
    from menhir.cli import hook as cli_hook
    from menhir.cli.turn_capture import run_capture
    from menhir.core.bootstrap import build_graph_adapter
    from menhir.infrastructure.falkor import FalkorLiteRepository

    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "server-owned-capture.rdb"
    ns = "capture-online-ns"
    repo = FalkorLiteRepository(db_file, database="menhir")
    try:
        # Force exclusive ownership of the .rdb file just like a running server.
        repo.execute("RETURN 1 AS ok")
        adapter = build_graph_adapter(repo, MemorySettings(graph_backend="falkor"))

        app = FastAPI()
        app.include_router(api_router)
        app.state.runtime_ctx = SimpleNamespace(
            built=SimpleNamespace(
                graph_adapter=adapter,
                settings=MemorySettings(graph_backend="falkor", falkor_db_path=str(db_file)),
            ),
            session=SimpleNamespace(session_id="srv", user_id="srv"),
            capabilities=SimpleNamespace(startup_mode="full", reads_ready=True, enrichment_ready=True),
        )
        test_client = TestClient(app, raise_server_exceptions=False)

        class _SyncASGITestClient:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            def __enter__(self) -> TestClient:
                return test_client

            def __exit__(self, *_exc: object) -> None:
                return None

        monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "falkor")
        monkeypatch.setenv("MENHIR_FALKOR_PATH", str(db_file))
        monkeypatch.setenv("MENHIR_BACKEND_URL", "http://testserver")
        monkeypatch.setattr(cli_hook, "_load_env", lambda: None)
        monkeypatch.setattr(httpx, "Client", _SyncASGITestClient)

        payload = {
            "session_id": "sess-cap-online",
            "prompt": "We decided to deploy Menhir with embedded FalkorDBLite on Linux hosts.",
        }
        ok = run_capture(stdin=io.StringIO(json.dumps(payload)), namespace=ns)
        captured = capsys.readouterr()

        assert ok is True
        assert captured.out == ""
        rows = repo.execute(
            "MATCH (t:TurnEvidence {namespace: $ns}) RETURN t.text AS text",
            {"ns": ns},
        )
        assert len(rows) == 1
        assert "embedded FalkorDBLite" in str(rows[0]["text"])
    finally:
        repo.close()
