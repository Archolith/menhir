"""Exercise replay recovery across the graph commit and outcome journal boundary."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest

from menhir.cli.ingest_replay import semantic_digest
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.graphiti_replay_outcomes import outcomes, record_outcome
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.services.graphiti_replay import UNCHANGED, PlanEntry, ReplayResult, apply_replay


@pytest.mark.online
@pytest.mark.asyncio
@pytest.mark.parametrize("target_engine", ["neo4j", "falkor"])
async def test_replay_resumes_after_graph_publish_before_outcome(
    target_engine: str, test_neo4j_repo: Neo4jRepository, tmp_path: Path,
) -> None:
    pytest.importorskip("redislite.falkordb_client")
    embedded = FalkorLiteRepository(tmp_path / "replay-recovery.rdb")
    source, target = (embedded, test_neo4j_repo) if target_engine == "neo4j" else (test_neo4j_repo, embedded)
    namespace = uuid4().hex
    entries = [PlanEntry(namespace, uuid4().hex, uuid4().hex, seq, None) for seq in (1, 2)]
    run_id = uuid4().hex
    journal = tmp_path / "replay-outcomes.sqlite3"

    def publish(repo: Neo4jRepository | FalkorLiteRepository, entry: PlanEntry, *, replayed: bool) -> None:
        # A single graph write models the worker publication that succeeded before the journal write.
        repo.execute(
            """
            CREATE (:Episodic {uuid: $queue, namespace: $ns, processing_state: 'READY',
                               resolved_episode_uuid: $twin})
            CREATE (:Episodic {uuid: $twin, group_id: $ns, content: $content,
                               ingest_graphiti_replayed_from: $marker})
            """,
            {
                "queue": entry.queue_uuid, "ns": entry.namespace, "twin": entry.twin_uuid,
                "content": f"published episode {entry.seq}", "marker": entry.twin_uuid if replayed else None,
            },
        )

    try:
        for entry in entries:
            publish(source, entry, replayed=False)
        attempts: list[str] = []
        backend = build_graph_backend(target)

        async def run_episode(entry: PlanEntry) -> ReplayResult:
            attempts.append(entry.queue_uuid)
            publish(target, entry, replayed=True)
            return ReplayResult(UNCHANGED)

        def record(entry: PlanEntry, outcome: str, reason: str | None) -> None:
            record_outcome(
                run_id=run_id, namespace=entry.namespace, queue_uuid=entry.queue_uuid,
                twin_uuid=entry.twin_uuid, seq=entry.seq, outcome=outcome, reason=reason, db_path=journal,
            )

        def interrupt_before_record(_entry: PlanEntry, _outcome: str, _reason: str | None) -> None:
            raise RuntimeError("interrupted before outcome commit")

        async def apply(write_outcome: Callable[[PlanEntry, str, str | None], None]) -> dict[str, object]:
            return await apply_replay(
                entries,
                run_episode=run_episode,
                target_has_twin=lambda twin_uuid: backend.replay_target_has_twin(twin_uuid, migrated=False),
                record=write_outcome,
                heartbeat=lambda: None,
                semantic_digest_matches=lambda ns: semantic_digest(source, ns) == semantic_digest(target, ns),
            )

        with pytest.raises(RuntimeError, match="interrupted before outcome commit"):
            await apply(interrupt_before_record)
        assert attempts == [entries[0].queue_uuid]
        assert outcomes(run_id, db_path=journal) == []
        assert backend.replay_target_has_twin(entries[0].twin_uuid, migrated=False)
        assert not backend.replay_target_has_twin(entries[1].twin_uuid, migrated=False)

        assert await apply(record) == {
            "state": "APPLIED", "outcomes": {UNCHANGED: 2}, "misses": 0, "network_calls": 0,
            "semantic_digest_equal": True,
        }
        assert attempts == [entry.queue_uuid for entry in entries]
        stored = outcomes(run_id, db_path=journal)
        assert [row["outcome"] for row in stored if row["queue_uuid"] == entries[1].queue_uuid] == [UNCHANGED]
        queue_rows = target.execute(
            "MATCH (q:Episodic {namespace: $ns}) "
            "RETURN q.uuid AS queue, q.resolved_episode_uuid AS twin ORDER BY queue",
            {"ns": namespace},
        )
        assert [(row["queue"], row["twin"]) for row in queue_rows] == sorted(
            (entry.queue_uuid, entry.twin_uuid) for entry in entries
        )
        twin_rows = target.execute(
            "MATCH (t:Episodic {group_id: $ns}) RETURN t.uuid AS uuid ORDER BY uuid", {"ns": namespace}
        )
        assert [row["uuid"] for row in twin_rows] == sorted(entry.twin_uuid for entry in entries)

        target.execute(
            "MATCH (t:Episodic {uuid: $uuid}) SET t.content = $content",
            {"uuid": entries[0].twin_uuid, "content": "changed after publication"},
        )
        assert await apply(record) == {
            "state": "INCOMPLETE", "outcomes": {UNCHANGED: 2}, "misses": 0, "network_calls": 0,
            "semantic_digest_equal": False,
        }
        assert attempts == [entry.queue_uuid for entry in entries]
        assert outcomes(run_id, db_path=journal) == stored
    finally:
        embedded.close()
