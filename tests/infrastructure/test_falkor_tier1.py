"""Live FalkorDBLite tests for Phase 1 Tier-1 query, lifecycle, and invalidation paths."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest


@pytest.mark.online
def test_falkor_tier1_memory_queries_retire_rederive_and_invalidation(tmp_path):
    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
    from menhir.infrastructure.graphiti_edge_invalidation import (
        KeptEdge,
        kept_conflict_statement,
    )
    from menhir.infrastructure.memory_queries import MemoryQueryRepository
    from menhir.infrastructure.tool_event_repository import ToolEventRepository

    repo = FalkorLiteRepository(tmp_path / "tier1.rdb")
    try:
        mq = MemoryQueryRepository(repo)
        now_iso = encode_instant(datetime.now(UTC))
        old_iso = encode_instant(datetime.now(UTC) - timedelta(days=5))

        repo.execute(
            """
            CREATE (e1:Entity {
                uuid: 'ent-1',
                name: 'Alpha',
                type: 'FACT',
                scope: 'PERSISTENT',
                namespace: 'ns1',
                group_id: 'ns1',
                summary: 'Alpha summary',
                user_flagged: true,
                bootstrap_scope: 'general',
                pin_priority: 10,
                created_at: $now,
                last_accessed: $now
            })
            CREATE (e2:Entity {
                uuid: 'ent-2',
                name: 'Beta',
                type: 'FACT',
                scope: 'PERSISTENT',
                namespace: 'ns1',
                group_id: 'ns1',
                summary: 'Beta summary',
                created_at: $now,
                last_accessed: $now
            })
            CREATE (ep:Episodic {
                uuid: 'ep-1',
                name: 'ep-1',
                content: 'Alpha and Beta worked together',
                source: 'user',
                namespace: 'ns1',
                group_id: 'ns1',
                processing_state: 'READY',
                created_at: $now,
                last_accessed: $now
            })
            CREATE (ep)-[:MENTIONS]->(e1)
            CREATE (ep)-[:MENTIONS]->(e2)
            CREATE (e1)-[:RELATES_TO {
                uuid: 'edge-1',
                name: 'WORKS_WITH',
                fact: 'Alpha works with Beta',
                episodes: ['ep-1'],
                group_id: 'ns1',
                rederive_pending: true,
                rederive_flagged_at: $now
            }]->(e2)
            CREATE (:DerivedRederiveRepair {
                repair_key: 'op-1\u001fedge-1',
                item_uuid: 'edge-1',
                item_kind: 'fact',
                namespace: 'ns1',
                status: 'pending',
                created_at: $old
            })
            CREATE (:DerivedRederiveRepair {
                repair_key: 'op-2\u001fent-2',
                item_uuid: 'ent-2',
                item_kind: 'entity',
                namespace: 'ns1',
                status: 'failed',
                attempts: 3,
                last_attempt_at: $old,
                created_at: $old
            })
            """,
            {"now": now_iso, "old": old_iso},
        )

        # Listing, flagged pins, scope/type queries
        recent = mq.fetch_recent_memories(limit=10, namespace="ns1")
        assert {r["uuid"] for r in recent} >= {"ent-1", "ent-2", "ep-1"}

        flagged = mq.fetch_flagged_memories(limit=10, workspace="archolith", namespace="ns1")
        assert [r["uuid"] for r in flagged] == ["ent-1"]
        assert mq.fetch_flagged_pin_counts(workspace="archolith", namespace="ns1") == {"general": 1}
        version = mq.fetch_flagged_memory_bootstrap_version(workspace="archolith", namespace="ns1")
        assert ":1:" in version

        by_scope = mq.fetch_memories_by_scope("PERSISTENT", limit=10, namespace="ns1")
        assert {r["uuid"] for r in by_scope} == {"ent-1", "ent-2"}
        by_type = mq.fetch_memories_by_type("FACT", limit=10, namespace="ns1")
        assert {r["uuid"] for r in by_type} == {"ent-1", "ent-2"}

        listed = mq.list_namespace_records("ns1", kind="memory", limit=10)
        assert [r["id"] for r in listed] == ["ep-1"]

        # Retire & restore (ent-2 is unflagged, ent-1 is flagged -> refused)
        refused = mq.retire_memory("ent-1", reason="test", retired_by="tester")
        assert refused["status"] == "refused" and refused["code"] == "user_flagged"

        retired = mq.retire_memory("ent-2", reason="test", retired_by="tester")
        assert retired["status"] == "retired"
        assert retired["retired_at"] is not None

        restored = mq.restore_memory("ent-2")
        assert restored["status"] == "restored"

        # DerivedRederiveRepair full lifecycle
        pending = mq.list_pending_derived_rederive(limit=10)
        assert [r["repair_key"] for r in pending] == ["op-1\u001fedge-1"]

        loaded = mq.load_derived_rederive_item("fact", "edge-1")
        assert loaded is not None and loaded["pending"] is True
        assert mq.defer_derived_rederive("op-1\u001fedge-1") is True
        assert mq.apply_derived_rederive(
            repair_key="op-1\u001fedge-1",
            item_kind="fact",
            item_uuid="edge-1",
            flagged_at=loaded["flagged_at"],
            episodes=loaded["episodes"],
            new_text="Alpha collaborated with Beta",
            embedding=[0.1, 0.2], read_epoch=0
        ) is True

        requeued = mq.requeue_failed_derived_rederive(cooldown_days=1.0, limit=10, max_requeues=3)
        assert [r["repair_key"] for r in requeued] == ["op-2\u001fent-2"]
        assert mq.record_derived_rederive_failure("op-2\u001fent-2", "TimeoutError", max_attempts=2) == "pending"
        assert mq.mark_derived_rederive_status("op-2\u001fent-2", "obsolete") is True

        # ToolEventRepository.dirty_stats on Falkor
        te = ToolEventRepository(repo)
        stats = te.dirty_stats(namespace="ns1")
        assert stats == {"dirty_files": 0, "stale_anchors": 0}

        # Graphiti edge invalidation conflict write on Falkor
        stmt = kept_conflict_statement(
            [
                KeptEdge(
                    reason="contradiction",
                    kept_edge_uuid="edge-1",
                    kept_group_id="ns1",
                    kept_fact="Alpha works with Beta",
                    cause_edge_uuid="edge-2",
                    cause_fact="Alpha never met Beta",
                    cause_source="agent",
                )
            ],
            cause_episode_uuid="ep-1",
            native=True,
        )
        assert stmt is not None
        cypher, params = stmt
        res = repo.execute(cypher, params)
        assert res == [{"recorded": 1}]
    finally:
        repo.close()

@pytest.mark.online
@pytest.mark.parametrize("embed_on_retry", [False, True], ids=["rewrite", "embed-retry"])
async def test_falkor_rederived_fact_remains_vector_searchable(tmp_path, embed_on_retry: bool) -> None:
    from graphiti_core.search.search_filters import SearchFilters
    from graphiti_core.search.search_utils import edge_similarity_search

    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    repo = FalkorLiteRepository(tmp_path / "rederive-vector.rdb")
    try:
        queries = MemoryQueryRepository(repo)
        repo.execute(
            """
            CREATE (a:Entity {uuid: 'entity-a'}), (b:Entity {uuid: 'entity-b'})
            CREATE (a)-[:RELATES_TO {
                uuid: 'fact-1', name: 'WORKS_WITH', fact: 'Old fact', episodes: [],
                group_id: 'research', created_at: $now, rederive_pending: true,
                fact_embedding: vecf32([0.0, 1.0]),
                rederive_flagged_at: $now
            }]->(b)
            CREATE (:DerivedRederiveRepair {
                repair_key: 'repair-1', item_uuid: 'fact-1', item_kind: 'fact',
                namespace: 'research', status: 'pending'
            })
            """,
            {"now": encode_instant(datetime.now(UTC))},
        )
        loaded = queries.load_derived_rederive_item("fact", "fact-1", namespace="research")
        assert loaded is not None and loaded["pending"] is True
        vector = [1.0, 0.0]
        apply_args = dict(
            repair_key="repair-1",
            item_kind="fact",
            item_uuid="fact-1",
            flagged_at=loaded["flagged_at"],
            episodes=loaded["episodes"],
            new_text="Rewritten fact",
            namespace="research",
            fence_key=loaded["fence_key"],
            read_epoch=loaded["epoch"],
        )
        assert queries.apply_derived_rederive(
            **apply_args, embedding=None if embed_on_retry else vector, embedding_missing=embed_on_retry,
        )
        if embed_on_retry:
            # A failed embedding leaves the text usable and the vector absent until it is retried.
            assert [r["repair_key"] for r in queries.list_embed_pending_derived_rederive(1)] == ["repair-1"]
            assert repo.execute(
                "MATCH ()-[r:RELATES_TO {uuid: 'fact-1'}]->() RETURN r.fact_embedding IS NULL AS absent",
            ) == [{"absent": True}]
            assert queries.apply_derived_rederive(**apply_args, embedding=vector, reembed=True)
        assert not queries.list_embed_pending_derived_rederive(1)

        # The production Graphiti vector primitive has no keyword fallback. A list-valued
        # fact_embedding fails its Falkor cosine-distance query rather than returning this edge.
        driver = repo.graphiti_driver()
        try:
            matches = await edge_similarity_search(
                driver, vector, None, None, SearchFilters(),
                group_ids=["research"], min_score=0.99,
            )
            assert [(edge.uuid, edge.fact) for edge in matches] == [("fact-1", "Rewritten fact")]
        finally:
            await driver.close()
    finally:
        repo.close()
