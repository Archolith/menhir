from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from menhir.domain.facet_candidate_source import FacetInputs
from menhir.infrastructure import schema as graph_schema
from menhir.infrastructure.embedding_dimensions import reset_embedding_dimension_cache
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j import Neo4jRepository


@pytest.fixture(params=["neo4j", "falkor"])
def named_operation_store(
    request: pytest.FixtureRequest, tmp_path: Path,
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "named-operations.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.mark.online
def test_symbol_lookup_preserves_scope_order_and_truncation(
    named_operation_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    project, other_project = (uuid4().hex for _ in range(2))
    named_operation_store.execute(
        """
        CREATE (:Entity {structure_project: $p, structure_role: 'file',
                         structure_path: 'src/app.py', symbols_truncated: true})
        CREATE (:Entity {structure_project: $p, structure_role: 'file',
                         structure_path: 'tests/app.py', symbols_truncated: false})
        WITH 1 AS seed
        UNWIND $symbols AS symbol
        CREATE (:Entity {structure_project: symbol.project, structure_role: 'symbol',
                         structure_path: symbol.path, name: symbol.name, symbol_line: symbol.line,
                         symbol_kind: 'function', symbol_signature: 'run()', content: 'example',
                         symbol_parent: 'Example', symbol_decorator: 'staticmethod'})
        """,
        {"p": project, "symbols": [
            {"project": project, "path": "src/app.py::def::run", "name": "late", "line": 20},
            {"project": project, "path": "src/app.py::def::run", "name": "early", "line": 2},
            {"project": project, "path": "src/app.pyx::def::run", "name": "neighbor", "line": 3},
            {"project": project, "path": "tests/app.py::def::run", "name": "test", "line": 1},
            {"project": other_project, "path": "src/app.py::def::run", "name": "foreign", "line": 1},
        ]},
    )
    backend = build_graph_backend(named_operation_store)
    assert backend.query_symbols(project, "src/app.py") == {
        "symbols": [
            {"name": name, "kind": "function", "sig": "run()", "doc": "example", "line": line,
             "parent": "Example", "decorator": "staticmethod"}
            for name, line in (("early", 2), ("late", 20))
        ],
        "truncated": True,
    }
    for path, names, truncated in (
        ("src/", ["early", "late", "neighbor"], True),
        ("tests/", ["test"], False),
        ("", ["early", "late", "neighbor", "test"], True),
        ("absent.py", [], False),
    ):
        result = backend.query_symbols(project, path)
        assert [row["name"] for row in result["symbols"]] == names
        assert result["truncated"] is truncated


@pytest.fixture
def fresh_embedding_health_cache() -> Iterator[None]:
    reset_embedding_dimension_cache()
    yield
    reset_embedding_dimension_cache()


@pytest.mark.online
def test_embedding_health_checks_native_vectors_and_ignores_structural_rows(
    named_operation_store: Neo4jRepository | FalkorLiteRepository,
    fresh_embedding_health_cache: None,
) -> None:
    backend = build_graph_backend(named_operation_store)
    before = backend.embedding_dimension_health(expected_dim=2)

    # The Neo4j driver stores lists; the Falkor writers use its native vector type.
    # A zero-length legacy list still must count as wrong on either engine.
    vector = "vecf32" if backend.name == "falkor" else ""
    test_id = uuid4().hex
    named_operation_store.execute(
        f"""
        CREATE (a:Entity {{uuid: $id + 'a', name_embedding: {vector}([1.0, 0.0])}})
        CREATE (b:Entity {{uuid: $id + 'b', name_embedding: {vector}([1.0, 0.0, 0.0])}})
        CREATE (:Entity {{uuid: $id + 'empty', name_embedding: []}})
        CREATE (:Entity {{uuid: $id + 'missing'}})
        CREATE (file:Entity {{uuid: $id + 'file', structure_role: 'file'}})
        CREATE (:TypedAssertion {{assertion_id: $id, name_embedding: {vector}([1.0])}})
        CREATE (a)-[:RELATES_TO {{fact: 'embedded fact', fact_embedding: {vector}([1.0, 0.0])}}]->(b)
        CREATE (b)-[:RELATES_TO {{fact: 'unembedded fact'}}]->(a)
        CREATE (a)-[:ANCHORED_TO {{fact: 'structure anchor'}}]->(file)
        """,
        {"id": test_id},
    )
    named_operation_store.execute(
        f"UNWIND range(1, 260) AS i CREATE (:Community "
        f"{{uuid: $id + toString(i), name_embedding: {vector}([1.0, 0.0])}})",
        {"id": test_id},
    )
    reset_embedding_dimension_cache()
    health = backend.embedding_dimension_health(expected_dim=2)
    assert health["expected_dim"] == 2
    assert health["mixed"] is True
    assert health["ok"] is False
    for key, added in (
        ("wrong_entity_count", 2),
        ("zero_entity_count", 1),
        ("null_entity_count", 1),
        ("wrong_assertion_count", 1),
        ("wrong_edge_count", 0),
        ("null_edge_count", 1),
    ):
        assert health[key] == before[key] + added
    for key, added in (
        ("entity_dims", {0: 1, 2: 1, 3: 1}),
        ("assertion_dims", {1: 1}),
        ("community_dims", {2: 260}),
        ("edge_dims", {2: 1}),
    ):
        expected = dict(before[key])
        for dimension, count in added.items():
            expected[dimension] = expected.get(dimension, 0) + count
        assert health[key] == expected


@pytest.mark.online
def test_subject_export_scope_includes_legacy_default_spellings(
    named_operation_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    test_id = uuid4().hex
    named = f"named-{test_id}"
    named_operation_store.execute(
        """
        CREATE (modern:Entity {uuid: $id + 'modern', namespace: 'default'})
        CREATE (legacy:Entity {uuid: $id + 'legacy', group_id: ''})
        CREATE (blank:Entity {uuid: $id + 'blank', namespace: '', group_id: $named})
        CREATE (missing:Entity {uuid: $id + 'missing'})
        CREATE (left:Entity {uuid: $id + 'left', group_id: $named})
        CREATE (right:Entity {uuid: $id + 'right', namespace: $named})
        CREATE (modern)-[:RELATES_TO {fact: 'legacy'}]->(legacy)
        CREATE (legacy)-[:RELATES_TO {fact: 'missing'}]->(missing)
        CREATE (blank)-[:RELATES_TO {fact: 'blank'}]->(modern)
        CREATE (left)-[:RELATES_TO {fact: 'named'}]->(right)
        CREATE (modern)-[:RELATES_TO {fact: 'cross-out'}]->(right)
        CREATE (left)-[:RELATES_TO {fact: 'cross-in'}]->(blank)
        """,
        {"id": test_id, "named": named},
    )

    def edge(
        start: str, end: str, start_namespace: str, end_namespace: str, fact: str,
    ) -> dict[str, object]:
        return {
            "type": "RELATES_TO",
            "start_uuid": test_id + start,
            "end_uuid": test_id + end,
            "start_namespace": start_namespace,
            "end_namespace": end_namespace,
            "properties": {"fact": fact},
        }

    default_edges = [
        edge("modern", "legacy", "default", "", "legacy"),
        edge("legacy", "missing", "", "default", "missing"),
        edge("blank", "modern", "", "default", "blank"),
    ]
    named_edges = [edge("left", "right", named, named, "named")]
    cross_edges = [
        edge("modern", "right", "default", named, "cross-out"),
        edge("left", "blank", named, "", "cross-in"),
    ]
    backend = build_graph_backend(named_operation_store)
    for namespace, expected in (
        ("default", default_edges),
        (named, named_edges),
        (None, default_edges + named_edges + cross_edges),
    ):
        assert {
            row["uuid"] for row in backend.subject_export_nodes(namespace) if row["uuid"].startswith(test_id)
        } == {uuid for row in expected for uuid in (row["start_uuid"], row["end_uuid"])}
        rows = backend.subject_export_relationships(namespace)
        # The Neo4j fixture may have data outside this test's subgraph.
        seeded = [
            row for row in rows
            if row["start_uuid"].startswith(test_id) or row["end_uuid"].startswith(test_id)
        ]
        assert sorted(seeded, key=lambda row: (row["start_uuid"], row["end_uuid"])) == sorted(
            expected, key=lambda row: (row["start_uuid"], row["end_uuid"]),
        )


@pytest.mark.online
def test_facet_reads_keep_unanchored_inputs_and_deduplicate_symbols(
    named_operation_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    test_id = uuid4().hex
    instant = "2026-01-02T03:04:05Z"
    named_operation_store.execute(
        """
        CREATE (anchored:Entity {uuid: $id + 'anchored', content: 'body', summary: 'fallback',
                                 namespace: 'named', conflict_status: 'SuPeRsEdEd',
                                 created_at: $instant, valid_at: $instant})
        CREATE (:Entity {uuid: $id + 'unanchored', summary: 'fallback', name: 'unused', group_id: ''})
        CREATE (first:Entity {structure_path: 'src/a.py', structure_project: $id})
        CREATE (second:Entity {structure_path: 'src/b.py', structure_project: $id})
        CREATE (function:Entity {name: 'run', symbol_kind: 'function'})
        CREATE (non_symbol:Entity {name: 'ignore'})
        CREATE (anchored)-[:ANCHORED_TO]->(first)
        CREATE (anchored)-[:ANCHORED_TO]->(second)
        CREATE (first)-[:DEFINES]->(function)
        CREATE (second)-[:DEFINES]->(function)
        CREATE (first)-[:DEFINES]->(non_symbol)
        """,
        {"id": test_id, "instant": instant},
    )
    reader = build_graph_backend(named_operation_store).facet_graph_reader()
    assert reader.fetch_facet_inputs([]) == {}
    anchored, unanchored, missing = (test_id + suffix for suffix in ("anchored", "unanchored", "missing"))
    inputs = reader.fetch_facet_inputs([anchored, unanchored, missing, "", anchored])
    inputs[anchored] = replace(inputs[anchored], anchored_files=tuple(sorted(inputs[anchored].anchored_files)))
    assert inputs == {
        anchored: FacetInputs(
            content="body",
            namespace="named",
            project=test_id,
            belief_bucket="historical",
            valid_time=instant,
            anchored_files=("src/a.py", "src/b.py"),
            anchored_symbols=("run",),
        ),
        unanchored: FacetInputs(content="fallback", namespace="default"),
    }


@pytest.mark.online
def test_phase_one_constraint_duplicates_counts_complete_key_groups(
    named_operation_store: Neo4jRepository | FalkorLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex
    artifact_label = f"PhaseOneParityArtifact{suffix}"
    identity_label = f"PhaseOneParityIdentity{suffix}"
    fixture_labels = {
        ("WorkArtifact",): (artifact_label,),
        ("ProjectIdentity",): (identity_label,),
    }
    # Exercise the real diagnostic with production key definitions on isolated labels.
    # The scratch Neo4j database can already have the production constraints installed.
    monkeypatch.setattr(
        graph_schema,
        "PHASE_ONE_REQUIRED_CONSTRAINTS",
        tuple(
            (name, kind, entity, fixture_labels[labels], properties)
            for name, kind, entity, labels, properties in graph_schema.PHASE_ONE_REQUIRED_CONSTRAINTS
            if labels in fixture_labels
        ),
    )
    backend = build_graph_backend(named_operation_store)

    try:
        assert backend.phase_one_constraint_duplicates() == {}
        named_operation_store.execute(
            f"""
            CREATE (:`{artifact_label}` {{artifact_uuid: 'alpha'}})
            CREATE (:`{artifact_label}` {{artifact_uuid: 'alpha', excess: true}})
            CREATE (:`{artifact_label}` {{artifact_uuid: 'beta'}})
            CREATE (:`{artifact_label}` {{artifact_uuid: 'beta', excess: true}})
            CREATE (:`{artifact_label}` {{artifact_uuid: 'beta', excess: true}})
            CREATE (:`{artifact_label}` {{artifact_uuid: 'unique'}})
            CREATE (:`{artifact_label}`)
            CREATE (:`{artifact_label}`)
            CREATE (:`{identity_label}` {{project_id: 'one', bound_host: 'dev', root_key: '/repo'}})
            CREATE (:`{identity_label}` {{project_id: 'two', bound_host: 'dev', root_key: '/repo', excess: true}})
            CREATE (:`{identity_label}` {{project_id: 'three', bound_host: 'prod', root_key: '/repo'}})
            CREATE (:`{identity_label}` {{project_id: 'four', bound_host: 'dev', root_key: '/other'}})
            CREATE (:`{identity_label}` {{project_id: 'five', root_key: '/repo'}})
            CREATE (:`{identity_label}` {{project_id: 'six', root_key: '/repo'}})
            CREATE (:`{identity_label}` {{project_id: 'seven', bound_host: 'dev'}})
            CREATE (:`{identity_label}` {{project_id: 'eight', bound_host: 'dev'}})
            """,
        )
        assert backend.phase_one_constraint_duplicates() == {
            "project_identity_root_unique": 1,
            "work_artifact_uuid_unique": 2,
        }
        for label in (artifact_label, identity_label):
            named_operation_store.execute(f"MATCH (n:`{label}` {{excess: true}}) DELETE n")
        assert backend.phase_one_constraint_duplicates() == {}
    finally:
        for label in (artifact_label, identity_label):
            named_operation_store.execute(f"MATCH (n:`{label}`) DELETE n")


@pytest.mark.online
@pytest.mark.asyncio
async def test_scheduler_start_publishes_an_extension_projection(
    named_operation_store: Neo4jRepository | FalkorLiteRepository, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from menhir.config import MemorySettings
    from menhir.core import runtime as runtime_mod
    from menhir.core.bootstrap import build_memory_services
    from menhir.services.projection_reconciliation import ProjectionWorkerRegistration
    from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

    definition = replace(SCALAR_STATE_PROJECTION, definition_id=f"parity-{uuid4().hex}")
    monkeypatch.setattr(runtime_mod._state, "scheduler", None)
    monkeypatch.setattr(runtime_mod.MaintenanceScheduler, "start", AsyncMock())
    monkeypatch.setattr(
        runtime_mod.MaintenanceScheduler, "status_snapshot", lambda _self: {"running": True}
    )
    built = build_memory_services(
        MemorySettings(
            local_llm_embed_model="test-embedding",
            artifact_reconcile_mode="off", structure_watcher_enabled=False,
        ),
        graph_repository=named_operation_store,
        projection_registrations=(
            ProjectionWorkerRegistration(definition, lambda _tx, _token: "hash", semantic_hash="h1"),
        ),
    )

    scheduler = await runtime_mod._start_scheduler(built)

    (lane,) = scheduler._projection_lanes
    assert list(lane._jobs) == [f"reconcile_projection:{definition.definition_id}"]
    queue = build_graph_backend(named_operation_store).projection_lifecycle()
    (report,) = queue.preparation_reports(definition_id=definition.definition_id)
    assert (report["definition_id"], report["state"]) == (definition.definition_id, "done")


@pytest.mark.online
def test_the_explorer_pages_read_the_selected_graph(
    named_operation_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    from menhir.explorer.explorer_app_helpers import _recent_episodes

    uuid = uuid4().hex
    now = "datetime()" if isinstance(named_operation_store, Neo4jRepository) else "$now"
    named_operation_store.execute(
        f"CREATE (:Episodic {{uuid: $uuid, name: 'seen', content: 'text', created_at: {now}}})",
        {"uuid": uuid, "now": "2099-01-01T00:00:00.000000+00:00"},
    )

    rows = _recent_episodes(named_operation_store, limit=100)

    assert [(row["name"], row["preview"]) for row in rows if row["uuid"] == uuid] == [("seen", "text")]
