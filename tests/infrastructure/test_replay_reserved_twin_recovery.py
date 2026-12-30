"""Exercise Falkor replay recovery after an interrupted Graphiti publication."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.graphiti_replay import SourceEpisode, seed_target


@pytest.mark.online
def test_replay_reset_cleans_interrupted_falkor_twin_before_retry(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "reserved-replay-twin.rdb")
    namespace = uuid4().hex
    pending_queue, pending_twin, published_queue, published_twin, left, right = (uuid4().hex for _ in range(6))
    params = {
        "ns": namespace,
        "pending_queue": pending_queue,
        "pending_twin": pending_twin,
        "published_queue": published_queue,
        "published_twin": published_twin,
        "left": left,
        "right": right,
        "written": "2026-12-01T12:00:00+00:00",
    }
    try:
        repo.execute(
            """
            CREATE (:Episodic {uuid: $pending_queue, namespace: $ns, processing_state: 'ENRICHING',
                               reserved_twin_uuids: [$pending_twin]})
            CREATE (:Episodic {uuid: $pending_twin, group_id: $ns, valid_at: $written})
            CREATE (:Episodic {uuid: $published_queue, namespace: $ns, processing_state: 'READY',
                               reserved_twin_uuids: [$published_twin], resolved_episode_uuid: $published_twin})
            CREATE (:Episodic {uuid: $published_twin, group_id: $ns, valid_at: $written,
                               ingest_graphiti_replayed_from: $published_twin})
            CREATE (a:Entity {uuid: $left, group_id: $ns}), (b:Entity {uuid: $right, group_id: $ns})
            CREATE (a)-[:RELATES_TO {uuid: 'sole', episodes: [$pending_twin]}]->(b)
            CREATE (a)-[:RELATES_TO {uuid: 'shared', episodes: [$pending_twin, $published_twin]}]->(b)
            """,
            params,
        )
        backend = build_graph_backend(repo)
        backend.reset_incomplete_replay_episode(published_queue)
        backend.reset_incomplete_replay_episode(pending_queue)
        backend.reset_incomplete_replay_episode(pending_queue)

        assert repo.execute(
            "MATCH (q:Episodic {namespace: $ns}) "
            "RETURN q.uuid AS queue, q.processing_state AS state, q.resolved_episode_uuid AS twin",
            {"ns": namespace},
        ) == [{"queue": published_queue, "state": "READY", "twin": published_twin}]
        assert repo.execute(
            "MATCH (t:Episodic {group_id: $ns}) RETURN t.uuid AS uuid", {"ns": namespace}
        ) == [{"uuid": published_twin}]
        assert backend.replay_target_has_twin(published_twin, migrated=False)
        entities = repo.execute("MATCH (n:Entity {group_id: $ns}) RETURN n.uuid AS uuid", {"ns": namespace})
        assert {row["uuid"] for row in entities} == {left, right}
        assert repo.execute(
            "MATCH (a:Entity {uuid: $left})-[r:RELATES_TO]->(b:Entity {uuid: $right}) "
            "RETURN r.uuid AS uuid, r.episodes AS episodes",
            {"left": left, "right": right},
        ) == [{"uuid": "shared", "episodes": [published_twin]}]

        seed_target(
            MemoryGraphAdapter(repo),
            SourceEpisode(
                namespace=namespace, queue_uuid=pending_queue, twin_uuid=pending_twin,
                queue={"name": "retry", "content": "retry this episode", "source": "user"},
                twin_row={},
            ),
        )
        assert repo.execute(
            "MATCH (q:Episodic {uuid: $uuid}) "
            "RETURN q.processing_state AS state, q.content AS content, q.resolved_episode_uuid AS twin",
            {"uuid": pending_queue},
        ) == [{"state": "PENDING", "content": "retry this episode", "twin": None}]
    finally:
        repo.close()
