"""Native FalkorDBLite erasure-fence, publish-fence, and crash-recovery contracts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from menhir.infrastructure import erasure_fence as ef
from menhir.infrastructure import falkor_schema
from menhir.infrastructure import publish_fence as pf
from menhir.infrastructure.evidence_lifecycle_schema import (
    ensure_evidence_lifecycle_schema,
    evidence_lifecycle_schema_ready,
)
from menhir.infrastructure.falkor import (
    FalkorLiteRepository,
    cleanup_unlinked_twin,
    encode_instant,
    sweep_unlinked_reserved_twins,
)


def test_falkor_erasure_and_publish_fence_offline_dispatch(tmp_path, monkeypatch):
    repo = FalkorLiteRepository(tmp_path / "fence.rdb")
    queries: list[tuple[str, dict]] = []

    def fake_execute(query, params=None, **kwargs):
        queries.append((query, dict(params or {})))
        if "f.erasure_epoch" in query and "erasing_ops" in query and "RETURN f.namespace_key AS key, f.erasure_epoch" in query:
            return [{"key": "tenant-a", "epoch": 1}]
        if "RETURN f.namespace_key AS key" in query:
            return [{"key": "tenant-a"}]
        if "COPY_RECHECK" in query or "AS marked" in query:
            return [{"epoch": 2, "erasing_ops": 0, "marked": []}]
        if "AS q_found" in query:
            return [
                {
                    "q_found": True,
                    "state": "ENRICHING",
                    "owner": "w1",
                    "instant_ok": True,
                    "no_marker": True,
                    "epoch": 1,
                    "erasing_ops": 0,
                    "resolved": None,
                    "reserved": ["twin-1"],
                }
            ]
        return [{"ok": 1}]

    monkeypatch.setattr(repo, "execute", fake_execute)

    sealed = ef.seal_namespace(repo, "op-1", "tenant-a")
    assert sealed.namespace_keys == ["tenant-a"] and sealed.sealed_epoch == 1
    assert any("$fence_now" in q for q, _ in queries)

    released = ef.release_memory(repo, "op-1")
    assert released == ["tenant-a"]

    claim = pf.ClaimFence(
        q_uuid="q-1",
        worker_id="w1",
        claim_started_at="2026-12-01T00:00:00+00:00",
        namespace_key="tenant-a",
        reserved_twin_uuid="twin-1",
    )
    gate = pf.GateFence(epoch=1)
    out = pf.run_fenced(repo, claim, gate, [("RETURN 1 AS ok", {})])
    assert out == [[{"ok": 1}]]

    with pytest.raises(pf.CopyFenced, match="epoch_moved"):
        pf.execute_copy_fenced(
            repo,
            "tenant-a",
            read_epoch=1,
            source_uuids=["q-1"],
            work=lambda _tx: pytest.fail("vetoed copy must not execute work"),
        )


def test_falkor_evidence_lifecycle_schema_ready_checks_all_four_constraints(tmp_path, monkeypatch):
    repo = FalkorLiteRepository(tmp_path / "schema.rdb")
    index_rows = [
        {
            "label": "ErasureMarker",
            "entitytype": "NODE",
            "status": "OPERATIONAL",
            "types": {"subject_uuid": ["RANGE"], "op_id": ["RANGE"]},
        }
    ]
    constraint_rows = [
        {
            "type": "UNIQUE",
            "entitytype": "NODE",
            "label": label,
            "properties": list(props),
            "status": "OPERATIONAL",
        }
        for label, props in falkor_schema.EVIDENCE_LIFECYCLE_UNIQUE_NODES
    ]

    def fake_exec(q, *a, **k):
        return index_rows if q == "CALL db.indexes()" else constraint_rows

    monkeypatch.setattr(repo, "execute", fake_exec)
    assert evidence_lifecycle_schema_ready(repo)
    constraint_rows[0]["status"] = "PENDING"
    assert not evidence_lifecycle_schema_ready(repo)


@pytest.mark.online
@pytest.mark.asyncio
async def test_falkor_native_erasure_publish_fence_and_recovery(tmp_path: Path):
    import asyncio

    pytest.importorskip("redislite.falkordb_client")

    repo = FalkorLiteRepository(tmp_path / "erasure_fence.rdb", database="menhir_fence_test")
    driver = None
    try:
        # 1. Native evidence-lifecycle uniqueness constraints come online cleanly.
        ensured = ensure_evidence_lifecycle_schema(repo)
        assert ensured["status"] == "ok" and not ensured["skipped"]
        assert evidence_lifecycle_schema_ready(repo)
        assert ensure_evidence_lifecycle_schema(repo)["skipped"]

        # Seed a claimed ENRICHING queue episode with a reserved twin UUID.
        claimed_at = encode_instant(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
        repo.execute(
            """
            CREATE (q:Episodic {
                uuid: 'q-1',
                name: 'queue-1',
                namespace: 'tenant-a',
                group_id: 'tenant-a',
                processing_state: 'ENRICHING',
                processing_owner: 'worker-1',
                processing_started_at: $claimed_at,
                reserved_twin_uuids: ['twin-1'],
                publish_protocol: 2,
                publish_protocol_claimed_at: $claimed_at
            })
            """,
            {"claimed_at": claimed_at},
        )

        claim = pf.ClaimFence(
            q_uuid="q-1",
            worker_id="worker-1",
            claim_started_at=claimed_at,
            namespace_key="tenant-a",
            reserved_twin_uuid="twin-1",
        )
        gate_before = pf.read_gate_fence(repo, "tenant-a")
        assert gate_before.epoch == 0

        # 2. Race 1 (Seal wins): seal_namespace bumps epoch and blocks publish with 0 writes.
        ns_seal = await asyncio.to_thread(ef.seal_namespace, repo, "op-ns-1", "tenant-a")
        assert ns_seal.sealed_epoch == 1

        driver = repo.graphiti_driver()
        fence = pf.MenhirPublishFence(claim, gate_before)

        async def publish_body(tx, *, publish_fence, fence_episode_uuid):
            await publish_fence.before_write(
                tx, episode_uuid=fence_episode_uuid, previous_episode_uuids=[]
            )
            await tx.run("CREATE (:Episodic {uuid: $u})", u=fence_episode_uuid)
            await publish_fence.after_write(
                tx,
                episode_uuid=fence_episode_uuid,
                entity_node_uuids=[],
                entity_edge_uuids=[],
                previous_episode_uuids=[],
            )

        session = driver.session()
        with pytest.raises(pf.PublishFenced, match="epoch_moved"):
            await session.execute_write(
                publish_body, publish_fence=fence, fence_episode_uuid="twin-1"
            )
        assert repo.execute("MATCH (g:Episodic {uuid: 'twin-1'}) RETURN count(g) AS cnt") == [
            {"cnt": 0}
        ]

        # Copy fence also refuses while erasing_ops is active.
        with pytest.raises(pf.CopyFenced, match="erasing_ops"):
            await asyncio.to_thread(
                pf.execute_copy_fenced,
                repo,
                "tenant-a",
                ns_seal.sealed_epoch,
                ["q-1"],
                lambda _tx: pytest.fail("copy must be vetoed"),
            )

        # Release namespace seal -> epoch bumps to 2, erasing_ops cleared.
        assert await asyncio.to_thread(ef.release_memory, repo, "op-ns-1") == ["tenant-a"]
        gate_after = pf.read_gate_fence(repo, "tenant-a")
        assert gate_after.epoch == 2

        # 3. Mid-publish exception triggers unlinked-twin cleanup while preserving shared Entity
        #    and scrubbing the unlinked twin from shared RELATES_TO.episodes.
        repo.execute("CREATE (:Entity {uuid: 'shared-entity', name: 'Shared', group_id: 'tenant-a'})")
        repo.execute(
            """
            MATCH (e:Entity {uuid: 'shared-entity'})
            CREATE (e)-[:RELATES_TO {uuid: 'edge-shared', episodes: ['older-ep', 'twin-1']}]->(e)
            """
        )
        failing_fence = pf.MenhirPublishFence(claim, gate_after)

        async def failing_publish(tx, *, publish_fence, fence_episode_uuid):
            await publish_fence.before_write(
                tx, episode_uuid=fence_episode_uuid, previous_episode_uuids=[]
            )
            await tx.run(
                """
                MATCH (e:Entity {uuid: 'shared-entity'})
                CREATE (g:Episodic {uuid: $u, name: 'twin-1', group_id: 'tenant-a'})
                CREATE (g)-[:MENTIONS]->(e)
                CREATE (e)-[:RELATES_TO {uuid: 'edge-exclusive', episodes: [$u]}]->(e)
                """,
                u=fence_episode_uuid,
            )
            raise RuntimeError("boom before link")

        with pytest.raises(RuntimeError, match="boom before link"):
            await session.execute_write(
                failing_publish, publish_fence=failing_fence, fence_episode_uuid="twin-1"
            )
        assert repo.execute("MATCH (g:Episodic {uuid: 'twin-1'}) RETURN count(g) AS cnt") == [
            {"cnt": 0}
        ]
        assert repo.execute("MATCH ()-[r:RELATES_TO {uuid: 'edge-exclusive'}]->() RETURN count(r) AS cnt") == [
            {"cnt": 0}
        ]
        assert repo.execute("MATCH ()-[r:RELATES_TO {uuid: 'edge-shared'}]->() RETURN r.episodes AS eps") == [
            {"eps": ["older-ep"]}
        ]
        assert repo.execute("MATCH (e:Entity {uuid: 'shared-entity'}) RETURN count(e) AS cnt") == [
            {"cnt": 1}
        ]

        # 4. Race 2 (Publish wins) with candidate_capture + previous_episode_uuids (exercises
        #    PUBLISH_SEQ_CYPHER, PENDING_FINALIZE_CYPHER, READ_CONTEXT_EPISODES_CYPHER_NATIVE,
        #    and LINK_CYPHER running LAST).
        repo.execute("CREATE (:Episodic {uuid: 'prev-ep-1', name: 'prev', group_id: 'tenant-a'})")
        fake_capture = SimpleNamespace(
            capture_id="cap-1",
            summary=lambda: {
                "status": "complete",
                "universe_sha256": "a" * 64,
                "incomplete_reasons": [],
            },
        )
        ok_fence = pf.MenhirPublishFence(claim, gate_after, candidate_capture=fake_capture)

        async def succeeding_publish(tx, *, publish_fence, fence_episode_uuid):
            await publish_fence.before_write(
                tx, episode_uuid=fence_episode_uuid, previous_episode_uuids=["prev-ep-1"]
            )
            await tx.run(
                "CREATE (:Episodic {uuid: $u, name: 'twin-1', group_id: 'tenant-a'})",
                u=fence_episode_uuid,
            )
            await publish_fence.after_write(
                tx,
                episode_uuid=fence_episode_uuid,
                entity_node_uuids=["shared-entity"],
                entity_edge_uuids=[],
                previous_episode_uuids=["prev-ep-1"],
            )

        await session.execute_write(
            succeeding_publish, publish_fence=ok_fence, fence_episode_uuid="twin-1"
        )
        assert repo.execute(
            "MATCH (q:Episodic {uuid: 'q-1'}) RETURN q.resolved_episode_uuid AS resolved"
        ) == [{"resolved": "twin-1"}]
        assert repo.execute(
            "MATCH (g:Episodic {uuid: 'twin-1'})-[:READ_CONTEXT]->(p:Episodic {uuid: 'prev-ep-1'}) "
            "RETURN g.ingest_graphiti_publish_seq AS seq, count(p) AS ctx"
        ) == [{"seq": 1, "ctx": 1}]

        mem_seal = await asyncio.to_thread(
            ef.seal_memory, repo, "op-mem-1", ["q-1"], caller_namespace="tenant-a"
        )
        assert mem_seal.namespace_keys == ["tenant-a"]
        assert {"q-1", "twin-1"} <= set(mem_seal.closure_uuids)
        assert mem_seal.unfenced_inflight == []

        # Marked queue node cannot be requeued or copy-fenced.
        assert not await asyncio.to_thread(pf.requeue_fenced, repo, claim, "post_seal")
        with pytest.raises(pf.CopyFenced):
            await asyncio.to_thread(
                pf.execute_copy_fenced,
                repo,
                "tenant-a",
                None,
                ["q-1"],
                lambda _tx: pytest.fail("marked source must be vetoed"),
            )

        # 5. Orphaned seal recovery: recent absent journal op is held; old op is released.
        empty_journal = SimpleNamespace(get=lambda _op_id: None)
        assert (
            await asyncio.to_thread(
                ef.release_orphaned_erasing_ops, repo, empty_journal, absent_grace_s=3600.0
            )
            == []
        )
        old_time = encode_instant(datetime.now(UTC) - timedelta(hours=2))
        repo.execute(
            "MATCH (m:ErasureMarker {op_id: 'op-mem-1'}) SET m.sealed_at = $t",
            {"t": old_time},
        )
        assert await asyncio.to_thread(
            ef.release_orphaned_erasing_ops, repo, empty_journal, absent_grace_s=60.0
        ) == ["op-mem-1"]

        # 6. 0-marker orphan seal recovery (crash between _lock_and_bump and _marker_cypher).
        await asyncio.to_thread(ef.seal_namespace, repo, "op-zero-marker", "tenant-a")
        repo.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: 'tenant-a'}) SET f.locked_at = $t",
            {"t": old_time},
        )
        assert await asyncio.to_thread(
            ef.release_orphaned_erasing_ops, repo, empty_journal, absent_grace_s=60.0
        ) == ["op-zero-marker"]

        # 7. Startup sweep removes unlinked reserved twins even on FAILED/PENDING queue nodes.
        repo.execute(
            """
            CREATE (q2:Episodic {
                uuid: 'q-crash',
                namespace: 'tenant-a',
                group_id: 'tenant-a',
                processing_state: 'FAILED',
                reserved_twin_uuids: ['twin-crash']
            })
            CREATE (g2:Episodic {uuid: 'twin-crash', group_id: 'tenant-a'})
            """
        )
        swept = sweep_unlinked_reserved_twins(repo)
        assert swept["twins_deleted"] == 1
        assert repo.execute("MATCH (g:Episodic {uuid: 'twin-crash'}) RETURN count(g) AS cnt") == [
            {"cnt": 0}
        ]
        # Linked twin is never touched by cleanup_unlinked_twin.
        assert cleanup_unlinked_twin(repo, q_uuid="q-1", episode_uuid="twin-1") == {
            "twins_deleted": 0,
            "pruned_edges": 0,
        }

        # 8. Real native single-memory and namespace erasure via MemoryQueryRepository.
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        mq = MemoryQueryRepository(repo)
        del_mem = await asyncio.to_thread(
            mq.delete_memory_with_scalar_cascade,
            "q-1",
            operation_id="op-mem-1",
            erased_uuids=["q-1", "twin-1"],
            scope_namespace="tenant-a",
        )
        assert del_mem["touched"] is True
        assert del_mem["memory_touched"] >= 1
        del_ns = await asyncio.to_thread(
            mq.delete_namespace_with_scalar_cascade,
            "tenant-a",
            "tenant-a",
            operation_id="op-ns-2",
        )
        assert del_ns["deleted"] >= 1
    finally:
        if driver is not None:
            await driver.close()
        repo.close()
