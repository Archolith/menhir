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
from menhir.config import MemorySettings
from menhir.core import runtime as core_runtime
from menhir.core import runtime_preflight
from menhir.core.runtime import start_runtime, stop_runtime
from menhir.infrastructure import graph_backend
from menhir.infrastructure.graph_backend import (
    build_graph_backend,
    initialize_embedded_graph_snapshot,
    open_graph_snapshot,
    open_graph_store,
    resolve_falkor_database,
    resolve_falkor_db_path,
    selected_graph_backend,
)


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


def test_runtime_preflight_routes_falkor_without_probing_neo4j(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_file = tmp_path / "preflight.rdb"
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(db_file),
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
    import io
    import json
    from menhir.cli import hook as cli_hook

    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(tmp_path / "owned-by-server.rdb"))
    monkeypatch.setenv("MENHIR_BACKEND_URL", "http://127.0.0.1:8765")
    monkeypatch.setattr(cli_hook, "_load_env", lambda: None)

    recorded_calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_post_sync(self: BackendContextBuilder, operation: str, payload: dict[str, Any]) -> Any:
        recorded_calls.append((operation, dict(payload)))
        if operation == "fetch_flagged_memories":
            return [{"uuid": "pin-1", "name": "Pinned Rule", "summary": "Always verify parity."}]
        if operation == "list_todos":
            return [
                {
                    "uuid": "todo-1",
                    "name": "Finish #109",
                    "content": "Ship embedded startup",
                    "status": "open",
                    "priority": "high",
                }
            ]
        if operation == "list_temporal_in_window":
            return []
        raise AssertionError(f"Unexpected sync op: {operation}")

    async def _fake_async_post(self: Any, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> Any:
        op = url.rsplit("/", 1)[-1]
        recorded_calls.append((op, dict(json)))

        class _Resp:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {"context": "Recalled remote embedded context."}

        return _Resp()

    import httpx

    monkeypatch.setattr(BackendContextBuilder, "_post_sync", _fake_post_sync)
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_async_post)

    # 1. Prompt hook executes fast-path reads AND build_context with exclude_todo_uuids.
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"session_id": "s-prompt", "prompt": "Explain the FalkorDBLite startup architecture"}))
    )
    cli_hook._run_prompt_impl(query=None, max_tokens=1500, frequency=1, workspace="archolith")
    prompt_out = capsys.readouterr().out
    assert "Pinned Rule" in prompt_out
    assert "Ship embedded startup" in prompt_out
    assert "Recalled remote embedded context." in prompt_out

    # 2. Post-compaction hook executes the exact same shared interface without crashing.
    recorded_calls.clear()
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"session_id": "s-compact", "source": "compact", "compact_summary": "Continue FalkorDBLite startup work"})),
    )
    cli_hook._run_postcompact_impl(max_tokens=1500, workspace="archolith")
    compact_out = capsys.readouterr().out
    assert "Pinned Rule" in compact_out
    assert "Ship embedded startup" in compact_out
    assert "Recalled remote embedded context." in compact_out
    ops = [op for op, _ in recorded_calls]
    assert ops == ["fetch_flagged_memories", "list_todos", "list_temporal_in_window", "build_context"]
    build_payload = dict(recorded_calls[-1][1])
    assert build_payload.get("exclude_todo_uuids") == ["todo-1"]


def test_menhir_up_rejects_compose_neo4j_in_falkor_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_FALKOR_PATH={tmp_path / 'up.rdb'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(tmp_path / "up.rdb"))
    monkeypatch.setattr(cli_up, "find_home", lambda _start=None, explicit=False: tmp_path)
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

    monkeypatch.setattr(core_runtime, "prepare_memory_runtime", _boom_prepare)
    try:
        with pytest.raises(RuntimeError, match="injected prepare_memory_runtime failure"):
            await start_runtime(base_settings)
    finally:
        monkeypatch.setattr(core_runtime, "prepare_memory_runtime", real_prepare)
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
    controlled providers: maintenance scheduler startup, non-store-only admission, semantic
    recall via RecallService/ContextBuilderService, and clean shutdown + restart."""
    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "menhir-enrichment-ready.rdb"
    ns = f"ns-enrich-{uuid4().hex[:8]}"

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
    try:
        assert build_graph_backend(ctx.built.neo4j).name == "falkor"
        assert ctx.capabilities is not None
        assert ctx.capabilities.neo4j_ready is True
        assert ctx.capabilities.enrichment_ready is True
        # Real maintenance scheduler started under benchmark_mode=False.
        assert ctx.scheduler is not None

        # Admit an episode through the public non-store-only intake path.
        admitted = await ctx.built.ingest_service.queue_episode_for_enrichment(
            episode="FalkorDBLite enrichment-ready startup qualified with scheduler active.",
            session=ctx.session,
            source="agent",
            namespace=ns,
            store_only=False,
        )
        assert admitted.episode_id

        # Exercise public semantic recall / context builder against embedded FalkorDBLite.
        ctx_result = await ctx.built.context_builder.build_context(
            "FalkorDBLite enrichment-ready startup",
            max_tokens=800,
            namespace=ns,
        )
        assert hasattr(ctx_result, "context")
    finally:
        await stop_runtime()

    # Verify clean shutdown released the exclusive .rdb lock so a fresh runtime can reopen.
    ctx_reopen = await start_runtime(settings)
    try:
        assert ctx_reopen.built.graph_adapter.fetch_memory_by_uuid(admitted.episode_id, namespace=ns) is not None
    finally:
        await stop_runtime()
