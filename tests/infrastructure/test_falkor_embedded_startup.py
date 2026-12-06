"""Offline and live qualification tests for embedded FalkorDBLite normal startup (#109)."""

from __future__ import annotations

import builtins
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.config import MemorySettings
from menhir.core import runtime_preflight
from menhir.core.bootstrap import build_memory_services
from menhir.infrastructure import graph_backend
from menhir.infrastructure.graph_backend import (
    build_graph_backend,
    open_graph_store,
    resolve_falkor_db_path,
    selected_graph_backend,
)


def test_settings_from_env_loads_graph_backend_and_defaults_to_neo4j(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MENHIR_GRAPH_BACKEND", raising=False)
    monkeypatch.delenv("MENHIR_FALKOR_PATH", raising=False)
    default_settings = MemorySettings.from_env()
    assert default_settings.graph_backend == "neo4j"
    assert selected_graph_backend(default_settings) == "neo4j"

    db_file = tmp_path / "local.rdb"
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "Falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(db_file))
    falkor_settings = MemorySettings.from_env()
    assert falkor_settings.graph_backend == "falkor"
    assert selected_graph_backend(falkor_settings) == "falkor"
    assert resolve_falkor_db_path(falkor_settings) == db_file.resolve()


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
    assert probed == [(db_file.resolve(), "neo4j")]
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


@pytest.mark.online
@pytest.mark.timeout(120)
def test_embedded_falkor_normal_startup_and_restart_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "menhir-embedded.rdb"
    ns = f"ns-startup-{uuid4().hex[:8]}"
    ent_uuid = f"ent-{uuid4().hex}"
    ep_uuid = f"ep-{uuid4().hex}"

    # Deliberately point NEO4J_URI at an unreachable port to prove normal startup
    # never touches Neo4j when MENHIR_GRAPH_BACKEND=falkor.
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(db_file),
        neo4j_uri="bolt://127.0.0.1:1",
        neo4j_database="menhir",
        recall_rerank_enabled=False,
    )
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda **_kw: False)

    caps = runtime_preflight.collect_runtime_capabilities(settings, require_venv=False)
    assert caps.neo4j_ready is True
    assert caps.neo4j_status == runtime_preflight.NEO4J_OK
    assert not any("Neo4j" in f or "Falkor" in f for f in caps.failures)

    # Context-manager contract matches Neo4jRepository (`with open_graph_store(settings) as store:`).
    with open_graph_store(settings) as ctx_store:
        assert build_graph_backend(ctx_store).name == "falkor"
        assert ctx_store.execute("RETURN 1 AS ok") == [{"ok": 1}]

    # First boot: assemble full runtime through normal build_memory_services(settings).
    artifacts = build_memory_services(settings=settings, capabilities=caps)
    try:
        backend = build_graph_backend(artifacts.neo4j)
        assert backend.name == "falkor"
        backend.prepare_runtime()
        backend.bootstrap_phase_one(require_graphiti=False, schema_only=True)
        assert backend.phase_one_schema_ready(require_graphiti=False, schema_only=True) is True
        assert isinstance(backend.ensure_evidence_lifecycle_schema(), dict)

        artifacts.neo4j.execute(
            """
            CREATE (:Entity {uuid: $eu, name: 'Embedded Startup Entity', namespace: $ns,
                             group_id: $ns, scope: 'PERSISTENT', freshness: 'ACTIVE',
                             created_at: '2026-12-06T12:00:00Z'})
            CREATE (:Episodic {uuid: $epu, content: 'embedded persistence test', namespace: $ns,
                               group_id: $ns, scope: 'SESSION', processing_state: 'READY',
                               created_at: '2026-12-06T12:00:00Z'})
            """,
            {"eu": ent_uuid, "epu": ep_uuid, "ns": ns},
        )
        overview = backend.fetch_memory_overview(namespace=ns)
        assert overview["entity_count"] == 1
        assert overview["episode_count"] == 1
    finally:
        artifacts.neo4j.close()

    assert db_file.exists()

    # Second boot: reopen the exact same .rdb file in a fresh runtime and verify persistence.
    reopened = build_memory_services(settings=settings, capabilities=caps)
    try:
        backend2 = build_graph_backend(reopened.neo4j)
        assert backend2.name == "falkor"
        overview2 = backend2.fetch_memory_overview(namespace=ns)
        assert overview2["entity_count"] == 1
        assert overview2["episode_count"] == 1
        recent = backend2.fetch_recent_memories(limit=5, namespace=ns)
        assert {row["uuid"] for row in recent} == {ent_uuid, ep_uuid}
    finally:
        reopened.neo4j.close()
