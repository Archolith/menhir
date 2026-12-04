from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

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
