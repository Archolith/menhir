"""#1369 (S3.2.3 F06): a scoped recall's write-backs stay inside its namespace.

`touch_retrieved_nodes` and `increment_edge_weights` were keyed on uuid alone, so a foreign uuid
handed to a recall scoped to namespace N refreshed a node or reinforced an edge outside N. A recall
with no namespace keeps updating everything it is handed.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.recall import adjacency_edge_pattern
from menhir.infrastructure.consolidation_queries import ConsolidationRepository
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_backend._consolidation_cypher_decay import (
    increment_edge_weights_falkor,
)
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.recall_support import RecallSupportMixin
from tests.test_scalar_history_recall import _build_svc, _setup_search_and_metadata

SCOPE = "scope-a"
OTHER = "scope-b"


# ---------------------------------------------------------------------------
# Offline: the namespace reaches both writers, and both engines render the rule.
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [SCOPE, None])
async def test_post_recall_updates_passes_the_namespace_to_both_writers(namespace) -> None:
    seen: dict[str, str | None] = {}

    def writer(name: str):
        def write(uuids: list[str], *, namespace: str | None = None) -> int:
            seen[name] = namespace
            return len(uuids)

        return write

    support = RecallSupportMixin()
    support.graph_adapter = SimpleNamespace(
        touch_retrieved_nodes=writer("nodes"), increment_edge_weights=writer("edges"),
    )
    support.lifecycle_service = None
    results = [SimpleNamespace(uuid=u, memory_type="SEMANTIC") for u in ("a", "b")]

    await support._post_recall_updates(results, {}, {("a", "b"): ["e"]}, namespace=namespace)

    assert seen == {"nodes": namespace, "edges": namespace}


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [SCOPE, None])
async def test_recall_hands_its_namespace_to_the_write_backs(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, namespace,
) -> None:
    _setup_search_and_metadata(stub_graphiti_client, stub_memory_graph_adapter)
    for row in stub_memory_graph_adapter.candidate_metadata:
        row["namespace"] = SCOPE  # an explicit scope admits only stamped rows
    service = _build_svc(stub_graphiti_client, stub_memory_graph_adapter)
    seen: list[str | None] = []

    async def capture(top_results, metadata_by_uuid, edge_index, *, namespace=None) -> int:
        seen.append(namespace)
        return 0

    monkeypatch.setattr(service, "_post_recall_updates", capture)

    await service.recall("test query", namespace=namespace)

    assert seen == [namespace]


class _RecordingNeo4j:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


class _RecordingFalkor(_RecordingNeo4j):
    cypher_engine = "falkor"


@pytest.mark.unit
@pytest.mark.parametrize("repo_type", [_RecordingNeo4j, _RecordingFalkor])
def test_the_node_touch_carries_the_scope_predicate(repo_type) -> None:
    repo = repo_type()

    MemoryQueryRepository(repo).touch_retrieved_nodes(["n"], namespace=SCOPE)

    query, params = repo.calls[0]
    assert "coalesce(n.namespace, n.group_id, '') IN $tenant_namespaces" in query
    assert "n.namespace IS NOT NULL OR n.group_id IS NOT NULL" in query
    assert params["tenant_namespaces"] == [SCOPE]


def _write_edges(repo: Any, uuids: list[str], namespace: str | None) -> int:
    if getattr(repo, "cypher_engine", None) == "falkor" or isinstance(repo, FalkorLiteRepository):
        return increment_edge_weights_falkor(repo, uuids, namespace=namespace)
    return ConsolidationRepository(repo).increment_edge_weights(uuids, namespace=namespace)


@pytest.mark.unit
@pytest.mark.parametrize("repo_type", [_RecordingNeo4j, _RecordingFalkor])
def test_the_edge_ratchet_carries_the_scope_rule(repo_type) -> None:
    repo = repo_type()

    _write_edges(repo, ["e"], SCOPE)

    query, params = repo.calls[0]
    assert f"MATCH (a)-[r:{adjacency_edge_pattern()}]->(b)" in query
    for variable in ("a", "b", "r"):
        assert f"coalesce({variable}.namespace, {variable}.group_id, '') IN $tenant_namespaces" in query
    assert "r.namespace IS NULL AND r.group_id IS NULL" in query
    assert "$default_silo_spellings" in query
    assert params["tenant_namespaces"] == [SCOPE]
    assert params["default_silo_spellings"] == ["default", ""]


@pytest.mark.unit
@pytest.mark.parametrize("repo_type", [_RecordingNeo4j, _RecordingFalkor])
def test_an_unscoped_edge_ratchet_keeps_the_unfiltered_match(repo_type) -> None:
    repo = repo_type()

    _write_edges(repo, ["e"], None)

    query, params = repo.calls[0]
    assert f"MATCH ()-[r:{adjacency_edge_pattern()}]->()" in query
    assert "tenant_namespaces" not in query
    assert "tenant_namespaces" not in params


# ---------------------------------------------------------------------------
# Online: which rows change, on a real graph.
# ---------------------------------------------------------------------------


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "recall-write-scope.rdb")
    try:
        yield repo
    finally:
        repo.close()


#: uuid -> the stamp (namespace and group_id) stored on the node or relationship; None is unstamped.
NODES = {"in1": SCOPE, "in2": SCOPE, "out1": OTHER, "out2": OTHER, "bare": None, "d1": "", "d2": "default"}
EDGES = {
    "stamped": ("in1", "in2", SCOPE),
    "legacy": ("in1", "in2", None),
    "foreign-stamp": ("in1", "in2", OTHER),
    "foreign": ("out1", "out2", OTHER),
    "legacy-crossing": ("in1", "out1", None),
    "legacy-default": ("d1", "d2", None),
}


def _stamp_properties(stamp: str | None) -> str:
    return "" if stamp is None else f", namespace: '{stamp}', group_id: '{stamp}'"


def _seed(repo: Any) -> None:
    repo.execute("MATCH (n) DETACH DELETE n")
    for uuid, stamp in NODES.items():
        repo.execute(f"CREATE (:Entity {{uuid: '{uuid}'{_stamp_properties(stamp)}}})")
    for uuid, (source, target, stamp) in EDGES.items():
        repo.execute(
            f"MATCH (a:Entity {{uuid: '{source}'}}), (b:Entity {{uuid: '{target}'}}) "
            f"CREATE (a)-[:RELATES_TO {{uuid: '{uuid}', weight: 1.0{_stamp_properties(stamp)}}}]->(b)"
        )


def _touched_nodes(repo: Any) -> set[str]:
    rows = repo.execute("MATCH (n) WHERE n.last_accessed IS NOT NULL RETURN n.uuid AS uuid")
    return {row["uuid"] for row in rows}


def _reinforced_edges(repo: Any) -> set[str]:
    rows = repo.execute(
        "MATCH ()-[r]->() RETURN r.uuid AS uuid, r.weight AS weight, "
        "r.last_traversed IS NOT NULL AS traversed"
    )
    changed = {row["uuid"] for row in rows if row["traversed"]}
    for row in rows:
        assert float(row["weight"]) == pytest.approx(1.1 if row["uuid"] in changed else 1.0), row
    return changed


@pytest.mark.online
@pytest.mark.parametrize(
    ("namespace", "expected"),
    [
        (SCOPE, {"in1", "in2"}),
        ("default", {"d1", "d2"}),
        (None, set(NODES)),
    ],
)
def test_a_touch_stays_inside_the_recalls_namespace(store: Any, namespace, expected) -> None:
    _seed(store)

    count = MemoryQueryRepository(store).touch_retrieved_nodes(list(NODES), namespace=namespace)

    assert _touched_nodes(store) == expected
    assert count == len(expected)


@pytest.mark.online
@pytest.mark.parametrize(
    ("namespace", "expected"),
    [
        (SCOPE, {"stamped", "legacy"}),
        ("default", {"legacy-default"}),
        (None, set(EDGES)),
    ],
)
def test_reinforcement_stays_inside_the_recalls_namespace(store: Any, namespace, expected) -> None:
    _seed(store)

    count = _write_edges(store, list(EDGES), namespace)

    assert _reinforced_edges(store) == expected
    assert count == len(expected)
