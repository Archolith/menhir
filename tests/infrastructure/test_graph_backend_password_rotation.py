"""Verify fresh graph connections after rotating a temporary Neo4j test user."""

from __future__ import annotations

import os
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from neo4j import AsyncGraphDatabase, GraphDatabase
from neo4j.exceptions import AuthError

from menhir.cli.up import wait_for_neo4j
from menhir.config import MemorySettings
from menhir.core import runtime_preflight
from menhir.core.bootstrap import build_graph_adapter, build_memory_services
from menhir.explorer.app import create_app
from menhir.infrastructure import graph_backend
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.neo4j import Neo4jRepository
from tests.e2e._harness.neo4j_boundary_audit import (
    Neo4jBoundaryAudit,
    UnroutedNeo4jQuery,
)


async def _assert_graphiti_connection(client: GraphitiClient) -> None:
    driver = client.client.driver
    records, _, _ = await driver.execute_query("RETURN 1 AS ok")
    assert records[0]["ok"] == 1
    if driver._init_task is not None:
        await driver._init_task


@pytest.mark.online
@pytest.mark.asyncio
async def test_rotated_password_only_needs_to_reach_graph_backend(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    if os.getenv("MENHIR_RUN_NEO4J_PASSWORD_ROTATION") != "1":
        pytest.skip("requires MENHIR_RUN_NEO4J_PASSWORD_ROTATION=1 on a disposable Neo4j instance")
    uri = os.environ["MENHIR_TEST_NEO4J_URI"]
    test_user = f"rotation_{uuid4().hex}"
    old_password, new_password = token_urlsafe(24), token_urlsafe(24)
    node_id = uuid4().hex
    settings = MemorySettings(
        neo4j_uri=uri,
        neo4j_database="neo4j",
        neo4j_user=test_user,
        neo4j_password=old_password,
        graphiti_provider="local",
        local_llm_base_url="http://127.0.0.1:9/v1",
        local_llm_api_key="test",
        local_llm_chat_model="rotation-chat",
        local_llm_embed_model="rotation-embed",
    )
    monkeypatch.setattr(runtime_preflight, "check_llama_connectivity", lambda **_: True)
    monkeypatch.setattr(runtime_preflight, "probe_openai_credential", lambda **_: runtime_preflight.CREDENTIAL_VERIFIED)

    # The configured test administrator is never rotated. Only this test-owned user is changed.
    with Neo4jRepository(
        uri=uri,
        database="system",
        user=os.environ.get("MENHIR_TEST_NEO4J_USER", "neo4j"),
        password=os.environ["MENHIR_TEST_NEO4J_PASSWORD"],
    ) as admin:
        admin.execute(f"CREATE USER {test_user} SET PASSWORD $initial CHANGE NOT REQUIRED", {"initial": old_password})
        try:
            with Neo4jRepository(uri=uri, database="system", user=test_user, password=old_password) as rotating:
                rotating.execute(
                    "ALTER CURRENT USER SET PASSWORD FROM $previous TO $replacement",
                    {"previous": old_password, "replacement": new_password},
                )

            # Reconnect with the stale input to prove this server actually rejects it.
            with graph_backend.open_graph_store(settings) as stale, pytest.raises(AuthError):
                stale.execute("RETURN 1")
            stale_capabilities = runtime_preflight.collect_runtime_capabilities(settings, require_venv=False)
            assert stale_capabilities.neo4j_status == "unauthorized"

            resolve = graph_backend.neo4j_connection_options
            monkeypatch.setattr(
                graph_backend,
                "neo4j_connection_options",
                lambda configured, **overrides: {**resolve(configured, **overrides), "password": new_password},
            )
            assert settings.neo4j_password == old_password
            with graph_backend.open_graph_store(settings) as store:
                store.execute("CREATE (:Entity {uuid: $uuid, name: 'rotation test'})", {"uuid": node_id})
                try:
                    audit = Neo4jBoundaryAudit(uri, test_user, old_password)
                    try:
                        with audit.installed(monkeypatch):
                            audit.block_raw_queries = True
                            await _exercise_migrated_routes(settings, node_id)
                            _exercise_routed_lookups(settings, node_id)
                            assert audit.findings == []
                            audit.block_raw_queries = False
                            await _exercise_unrouted_connections(uri, test_user, old_password, new_password)
                            await _exercise_reused_async_connection(settings)
                            _exercise_reused_connection(settings, audit)
                    finally:
                        if report := os.getenv("MENHIR_NEO4J_BOUNDARY_REPORT"):
                            audit.append_report(Path(report))
                    _assert_audit_reports(audit, caplog, old_password, new_password)
                finally:
                    store.execute("MATCH (n:Entity {uuid: $uuid}) DETACH DELETE n", {"uuid": node_id})
        finally:
            admin.execute(f"DROP USER {test_user} IF EXISTS")


async def _exercise_migrated_routes(settings: MemorySettings, node_id: str) -> None:
    live = runtime_preflight.collect_runtime_capabilities(settings, require_venv=False)
    assert live.neo4j_ready and live.neo4j_status == "ok"
    connection = graph_backend.neo4j_connection_options(settings)
    assert wait_for_neo4j(
        uri=connection["uri"],
        user=connection["user"],
        password=connection["password"],
        timeout_s=0,
        probe=runtime_preflight.probe_neo4j,
    ) == "ok"

    built = build_memory_services(settings)
    try:
        backend = built.graph_adapter.backend
        assert backend.snapshot_store_identity() is not None
        assert backend.todos().list_todos() == []
        assert built.graph_adapter.fetch_memory_overview()
        await _assert_graphiti_connection(built.graphiti_client)
    finally:
        try:
            await built.graphiti_client.close()
        finally:
            built.graph_adapter.backend.close()

    standalone = GraphitiClient.from_settings(settings)
    try:
        await _assert_graphiti_connection(standalone)
    finally:
        await standalone.close()
    with TestClient(create_app(settings=settings)) as client:
        assert client.get(f"/explorer/api/graph/{node_id}").status_code == 200


async def _exercise_unrouted_connections(uri: str, user: str, old_password: str, new_password: str) -> None:
    with GraphDatabase.driver(uri, auth=(user, old_password)) as legacy, pytest.raises(AuthError):
        legacy.verify_connectivity()
    # Even if an unrouted caller gets the rotated password, the audit denies its fresh connection.
    async with AsyncGraphDatabase.driver(uri, auth=(user, new_password)) as legacy_async:
        with pytest.raises(AuthError):
            await legacy_async.verify_connectivity()


def _exercise_routed_lookups(settings: MemorySettings, node_id: str) -> None:
    with graph_backend.open_graph_store(settings) as store:
        adapter = build_graph_adapter(store, settings)
        memory = adapter.fetch_memory_by_uuid(node_id)
        assert memory is not None and memory["uuid"] == node_id
        assert adapter.fetch_linked_entities_for_episode(node_id) == []
        assert adapter.get_project_root_path(f"rotation-{node_id}") is None
        assert isinstance(adapter.fetch_recent_memories(limit=5), list)
        assert isinstance(adapter.fetch_flagged_memories(limit=5), list)
        assert isinstance(adapter.fetch_flagged_pin_counts(), dict)
        assert isinstance(adapter.fetch_flagged_memory_bootstrap_version(), str)
        assert adapter.count_pending_episodes() >= 0
        assert isinstance(adapter.list_structure_projects(), list)
        assert isinstance(adapter.list_orphan_structure_projects(), list)
        assert isinstance(adapter._tool_events.list_dirty_files(limit=5), list)
        assert isinstance(adapter._tool_events.stale_anchored_memories(limit=5), list)
        assert isinstance(adapter.search_episode_embeddings([0.1, 0.2], limit=5), list)
        assert isinstance(adapter.fetch_temporal_facts([node_id]), list)
        assert isinstance(adapter.fetch_candidate_metadata([node_id]), list)
        assert isinstance(adapter._memory_queries.fetch_candidate_fact_edges([node_id]), list)
        assert isinstance(adapter.timeline_facts(episode_uuids=[node_id], namespace=None), dict)
        assert isinstance(adapter.resolve_timeline_subject(subject="probe", namespace=None), list)
        assert isinstance(adapter.search_assertion_embeddings([0.1, 0.2], limit=5), list)
        assert isinstance(adapter.fetch_assertion_candidate_metadata([node_id]), list)
        assert isinstance(adapter._memory_queries.fetch_candidate_provenance([node_id]), list)
        assert isinstance(adapter._memory_queries.fetch_result_provenance([node_id], None), list)
        assert adapter._memory_queries.fetch_node_receipts(node_id) is not None
        assert isinstance(adapter.list_pending_derived_rederive(5), list)
        assert adapter.load_derived_rederive_item("entity", f"missing-{node_id}") is None
        assert isinstance(adapter._structure.query_symbols(f"rotation-{node_id}"), dict)
        assert isinstance(adapter._structure.get_project_coverage(f"rotation-{node_id}"), dict)
        assert isinstance(adapter._structure.which_paths_indexed(f"rotation-{node_id}", ["src/a.py"]), set)
        assert isinstance(adapter._structure.query_contained_repos(f"rotation-{node_id}"), list)
        assert isinstance(adapter._structure.query_overview(f"rotation-{node_id}"), dict)
        assert isinstance(adapter._structure.query_files(f"rotation-{node_id}"), list)
        assert isinstance(adapter._structure.query_imports(f"rotation-{node_id}", "src/a.py"), dict)
        assert isinstance(adapter._structure.query_tests(f"rotation-{node_id}"), list)
        assert isinstance(adapter._structure.query_endpoints(f"rotation-{node_id}"), list)
        assert isinstance(adapter._structure.query_context(f"rotation-{node_id}", "src/a.py"), dict)
        assert isinstance(adapter._structure.query_linked_memories(f"rotation-{node_id}", ["src/a.py"]), list)
        assert isinstance(adapter._structure.query_blast_radius(f"rotation-{node_id}", ["src/a.py"]), dict)
        assert isinstance(adapter._structure.query_documents(f"rotation-{node_id}"), list)
        assert isinstance(adapter._memory_queries.fetch_adjacency_pairs([node_id, f"other-{node_id}"]), list)
        assert isinstance(adapter._correlation.peers_exist([node_id]), set)
        assert isinstance(adapter._views.list_views(namespace="default"), list)
        assert isinstance(adapter._typed_assertions.orphaned_subject_uuids(limit=5), list)
        assert isinstance(adapter.episode_is_store_only(node_id), bool)
        assert isinstance(adapter.phase_one_schema_ready(require_graphiti=False), bool)
        assert isinstance(adapter.phase_one_constraint_duplicates(), dict)
        assert isinstance(adapter.scalar_state_schema_ready(), bool)
        assert isinstance(adapter.count_namespace("default", namespace="default"), int)
        assert isinstance(adapter.count_namespace_by_label("default", namespace="default"), dict)
        assert isinstance(adapter.fetch_node_namespaces([node_id]), dict)
        assert isinstance(adapter.capture_namespace_uuids("default", namespace="default"), list)
        assert adapter.backend.fetch_artifact_source_owner(f"missing-{node_id}") is None
        assert isinstance(adapter.find_cross_linked_semantic_entities([node_id]), list)
        assert isinstance(adapter.lookup_entities_by_normalized_names("default", ["probe"]), list)


def _exercise_reused_connection(settings: MemorySettings, audit: Neo4jBoundaryAudit) -> None:
    with graph_backend.open_graph_store(settings) as store:
        assert graph_backend.build_graph_backend(store).snapshot_store_identity() is not None
        assert store.execute("RETURN 'rotation-audit-query-text' AS marker")
        audit.block_raw_queries = True
        with pytest.raises(UnroutedNeo4jQuery, match="_exercise_reused_connection"):
            store.execute("RETURN 'rotation-audit-query-text' AS marker")


async def _exercise_reused_async_connection(settings: MemorySettings) -> None:
    graphiti = GraphitiClient.from_settings(settings)
    try:
        await _assert_graphiti_connection(graphiti)
        async with graphiti.client.driver.client.session(database=settings.neo4j_database) as session:
            result = await session.run("RETURN 'rotation-audit-query-text' AS marker")
            await result.consume()
    finally:
        await graphiti.close()


def _assert_audit_reports(
    audit: Neo4jBoundaryAudit, caplog: pytest.LogCaptureFixture, old_password: str, new_password: str,
) -> None:
    connection_reports = [item for item in audit.findings if item.kind == "unrouted_connection"]
    assert {item.api for item in connection_reports} == {"GraphDatabase", "AsyncGraphDatabase"}
    assert all("_exercise_unrouted_connections" in item.source for item in connection_reports)
    query_reports = [
        item for item in audit.findings
        if item.kind == "unrouted_query" and "_exercise_reused_connection" in item.source
    ]
    assert len(query_reports) == 2
    assert len({item.source for item in query_reports}) == 2
    assert any(
        item.kind == "unrouted_query" and item.api == "AsyncSession"
        and "_exercise_reused_async_connection" in item.source
        for item in audit.findings
    )
    messages = [record.message for record in caplog.records if record.name == "menhir.graph_boundary_audit"]
    assert len(messages) == len(audit.findings)
    assert all(
        value not in message
        for message in messages
        for value in ("rotation-audit-query-text", old_password, new_password)
    )
