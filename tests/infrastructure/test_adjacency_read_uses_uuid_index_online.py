"""The adjacency read runs on every recall, so it must seek its candidates by uuid, not scan the graph."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.memory_queries import MemoryQueryRepository

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def adjacency_store(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "neo4j":
        repo = request.getfixturevalue("test_neo4j_repo")
        repo.execute("CREATE INDEX entity_uuid IF NOT EXISTS FOR (n:Entity) ON (n.uuid)")
        yield "neo4j", repo
    else:
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        with FalkorLiteRepository(tmp_path / "adjacency.rdb") as repo:
            repo.execute("CREATE INDEX FOR (n:Entity) ON (n.uuid)")
            yield "falkor", repo


def _seed(engine: str, repo: Any, key: str) -> list[str]:
    """Four linked memories in one silo, among many memories and other nodes that are not candidates."""
    repo.execute(
        "UNWIND range(1, 2000) AS i CREATE (:Entity {uuid: $key + '-other-' + toString(i), namespace: 'team'})",
        {"key": key},
    )
    repo.execute(
        "UNWIND range(1, 2000) AS i CREATE (:Episodic {uuid: $key + '-episode-' + toString(i)})", {"key": key}
    )
    ids = [f"{key}-{name}" for name in "abcd"]
    repo.execute("UNWIND $ids AS id CREATE (:Entity {uuid: id, name: id, namespace: 'team'})", {"ids": ids})
    a, b, c, d = ids
    for source, target, edge in ((a, b, "ab"), (c, b, "cb"), (d, f"{key}-other-1", "outside")):
        repo.execute(
            "MATCH (s:Entity {uuid: $s}), (t:Entity {uuid: $t}) "
            "CREATE (s)-[:RELATES_TO {uuid: $edge, namespace: 'team', weight: 0.5}]->(t)",
            {"s": source, "t": target, "edge": edge},
        )
    if engine == "neo4j":
        repo.execute("CALL db.awaitIndexes(60)")
        # Waiting for the index does not refresh the statistics the planner chooses with.
        repo.execute("CALL db.prepareForReplanning()")
    return ids


def _plan(engine: str, repo: Any, query: str, params: dict[str, Any]) -> str:
    if engine == "falkor":
        return str(repo._get_db().select_graph(repo.database).explain(query, params))
    with repo._get_driver().session(database=repo.database) as session:
        plan = session.run("EXPLAIN " + query, **params).consume().plan

    def operators(node: Any) -> list[str]:
        return [node["operatorType"].split("@", 1)[0], *(op for c in node.get("children", []) for op in operators(c))]

    return "\n".join(operators(plan))


@pytest.mark.parametrize("namespace", ["team", None])
def test_adjacency_read_seeks_candidates_and_returns_their_links(
    adjacency_store, namespace: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, repo = adjacency_store
    ids = _seed(engine, repo, f"adjacency-{uuid.uuid4().hex}")
    calls: list[tuple[str, dict[str, Any]]] = []
    execute = repo.execute

    def recording(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        calls.append((query, params or {}))
        return execute(query, params=params, **kwargs)

    monkeypatch.setattr(repo, "execute", recording)
    rows = MemoryQueryRepository(repo).fetch_adjacency_pairs(ids, namespace=namespace)

    a, b, c, _ = ids
    assert sorted((r["source"], r["target"], r["edge_uuid"]) for r in rows) == [(a, b, "ab"), (b, c, "cb")]
    ((query, params),) = calls
    plan = _plan(engine, repo, query, params)
    if engine == "neo4j":
        assert "NodeIndexSeek" in plan, plan
        scans = ("AllNodesScan", "NodeByLabelScan", "RelationshipTypeScan")
    else:
        assert "Node By Index Scan" in plan, plan
        scans = ("All Node Scan", "Node By Label Scan")
    assert not [scan for scan in scans if scan in plan], plan
