"""Exercise single-memory erasure through the runtime provider on both engines."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from menhir.core.backend_runtime import RuntimeProvider
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import (
    GraphBackend,
    GraphOperationNotImplemented,
)
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.services.erasure_coordinator import ERASED, ERASED_INCOMPLETE, ErasureCoordinator


@pytest.fixture(params=["neo4j", "falkor"])
def erasure_repo(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(tmp_path / "erasure.rdb")
        try:
            yield repo
        finally:
            repo.close()


@pytest.mark.online
@pytest.mark.asyncio
async def test_single_memory_erasure_through_runtime_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = ("queue", "twin", "survivor", "sole", "shared", "endpoint", "sole_fact", "shared_fact")
    ids = {name: str(uuid4()) for name in names}
    namespace = "erasure-parity"
    erasure_repo.execute(
        """
        CREATE (:Episodic {uuid: $queue, namespace: $ns, resolved_episode_uuid: $twin,
                           processing_state: 'READY', content: 'erase me'})
        CREATE (twin:Episodic {uuid: $twin, group_id: $ns, content: 'erase me'})
        CREATE (survivor:Episodic {uuid: $survivor, group_id: $ns, content: 'retain me'})
        CREATE (sole:Entity {uuid: $sole, group_id: $ns, name: 'sole source'})
        CREATE (shared:Entity {uuid: $shared, group_id: $ns, name: 'shared source'})
        CREATE (endpoint:Entity {uuid: $endpoint, group_id: $ns, name: 'endpoint'})
        CREATE (twin)-[:MENTIONS]->(sole), (twin)-[:MENTIONS]->(shared), (survivor)-[:MENTIONS]->(shared)
        CREATE (sole)-[:RELATES_TO {uuid: $sole_fact, fact: 'erase me',
                                   group_id: $ns, episodes: [$twin]}]->(endpoint)
        CREATE (shared)-[:RELATES_TO {uuid: $shared_fact, fact: 'shared fact',
                                     group_id: $ns, episodes: [$twin, $survivor]}]->(endpoint)
        """,
        {**ids, "ns": namespace},
    )
    db = tmp_path / "erasure.sqlite"
    adapter = MemoryGraphAdapter(erasure_repo)
    coordinator = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    runtime = RuntimeProvider(SimpleNamespace(graph_adapter=adapter), process_session=None)
    runtime._erasure_coordinator = coordinator

    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO memory_revisions (recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES ('parity', ?, 'content', 'before', 'after', 'parity')",
            [(ids["queue"],), (ids["survivor"],)],
        )

    def states() -> tuple[list[str], dict[str, tuple[str | None, str | None]]]:
        with sqlite3.connect(db) as conn:
            journal = [row[0] for row in conn.execute("SELECT state FROM graph_operations")]
            revisions = {
                node: (old, new)
                for node, old, new in conn.execute("SELECT node_uuid, old_value, new_value FROM memory_revisions")
            }
        return journal, revisions

    names_by_id = {value: name for name, value in ids.items()}

    def present_nodes() -> set[str]:
        rows = erasure_repo.execute(
            "MATCH (n) WHERE n.uuid IN $ids RETURN n.uuid AS uuid", {"ids": list(ids.values())}
        )
        return {names_by_id[row["uuid"]] for row in rows}

    original_nodes = present_nodes()
    original_states = states()
    # Removing the implementation at the backend boundary must surface the named error.
    with monkeypatch.context() as missing:
        missing.setattr(type(adapter._backend), "erasure_derived_preview", GraphBackend.erasure_derived_preview)
        with pytest.raises(GraphOperationNotImplemented) as unsupported:
            await runtime.erase_memory(ids["queue"], namespace=namespace)
    assert unsupported.value.backend == adapter._backend.name
    assert unsupported.value.operation == "episodes.erasure_derived_preview"
    refusal = await runtime.erase_memory(ids["queue"], namespace="another-silo")
    assert refusal["reason"] == ERASED_INCOMPLETE
    assert refusal["incomplete_reasons"] == ["foreign_target"]
    assert present_nodes() == original_nodes
    assert states() == original_states

    preview = adapter.erasure_derived_preview([ids["queue"], ids["twin"]], twin_found=True)
    assert preview == {
        "entities_delete": [ids["sole"]],
        "entities_flag": [ids["shared"]],
        "edges_delete": [ids["sole_fact"]],
        "edges_flag": [ids["shared_fact"]],
        "unknown_provenance": 0,
        "twin_missing": False,
    }
    assert coordinator.erase_memory(ids["queue"], dry_run=True, caller_namespace=namespace)["dry_run"] is True
    assert present_nodes() == original_nodes
    assert states() == original_states

    outcome = await runtime.erase_memory(ids["queue"], namespace=namespace)
    assert outcome["reason"] == ERASED, outcome
    assert present_nodes() == {"survivor", "shared", "endpoint"}, outcome
    assert erasure_repo.execute(
        "MATCH ()-[r:RELATES_TO]->() WHERE r.uuid IN $ids RETURN r.uuid AS uuid, r.episodes AS episodes",
        {"ids": [ids["sole_fact"], ids["shared_fact"]]},
    ) == [{"uuid": ids["shared_fact"], "episodes": [ids["survivor"]]}]
    assert states() == (["COMMITTED"], {ids["queue"]: (None, None), ids["survivor"]: ("before", "after")})
