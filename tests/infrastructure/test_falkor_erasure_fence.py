"""Native FalkorDBLite erasure-fence, publish-fence, and crash-recovery contracts."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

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
        if "AS node_key" in query and "AS q_found" not in query:
            return [{"node_key": "tenant-a"}]
        if "AS q_found" in query:
            return [
                {
                    "q_found": True,
                    "node_key": "tenant-a",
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


def test_falkor_orphan_sweep_holds_quarantined_needs_review_op(tmp_path, monkeypatch, caplog):
    """#893: a NEEDS_REVIEW journal row keeps its FalkorDB fence hold and warns once."""
    repo = FalkorLiteRepository(tmp_path / "orphan.rdb")
    queries: list[str] = []

    def fake_execute(query, params=None, **kwargs):
        queries.append(query)
        if "RETURN DISTINCT op" in query:
            return [{"op": "op-quarantined"}]
        return []

    monkeypatch.setattr(repo, "execute", fake_execute)
    journal = SimpleNamespace(
        get=lambda _op_id: {"op_id": "op-quarantined", "state": "NEEDS_REVIEW"}
    )
    release = Mock(return_value=["tenant-a"])
    monkeypatch.setattr(ef, "release_memory", release)

    with caplog.at_level(logging.WARNING):
        released = ef.release_orphaned_erasing_ops(repo, journal, absent_grace_s=0)

    assert released == []
    release.assert_not_called()
    assert any("RETURN DISTINCT op" in q for q in queries)
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "op-quarantined" in r.getMessage()
    ]
    assert len(warnings) == 1, warnings
    assert "NEEDS_REVIEW" in warnings[0]
    assert "menhir saga complete-erasure" in warnings[0]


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

        # Stale-epoch copy veto: erasing_ops is empty, but caller's gate epoch is stale.
        with pytest.raises(pf.CopyFenced, match="epoch"):
            await asyncio.to_thread(
                pf.execute_copy_fenced,
                repo,
                "tenant-a",
                gate_before.epoch,
                ["q-1"],
                lambda _tx: pytest.fail("stale-epoch copy must be vetoed"),
            )

        # 3. A publish that raises before its command is sent writes nothing (#1483: the fenced
        #    publish is one composed command). The shared edge keeps the twin uuid an older
        #    version's partial publish left in it; the startup sweep is what cleans that up.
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
            {"eps": ["older-ep", "twin-1"]}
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
                pf.read_copy_epoch(repo, "tenant-a"),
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
            "MATCH (f:EvidenceNamespaceFence {namespace_key: 'tenant-a'}) SET f.last_seal_at = $t",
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
            CREATE (g2:Episodic {uuid: 'twin-crash', group_id: 'tenant-a', valid_at: '2026-12-01T12:00:00+00:00'})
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


@pytest.mark.online
@pytest.mark.asyncio
async def test_falkor_native_concurrent_contention_and_reopen_recovery(tmp_path):
    """Verify real concurrent lock contention in both orderings and close/reopen startup sweep."""
    import asyncio
    import threading
    import time

    from menhir.infrastructure import erasure_fence as ef
    from menhir.infrastructure import publish_fence as pf
    from menhir.infrastructure.evidence_lifecycle_schema import (
        ensure_evidence_lifecycle_schema,
        evidence_lifecycle_schema_ready,
    )
    from menhir.infrastructure.falkor import (
        FalkorLiteRepository,
        encode_instant,
        sweep_unlinked_reserved_twins,
    )
    from menhir.infrastructure.falkor_schema import bootstrap_phase_one

    db_path = tmp_path / "falkor_contention_reopen.rdb"
    repo = FalkorLiteRepository(db_path)
    driver = None
    try:
        bootstrap_phase_one(repo, require_graphiti=False)
        ensure_evidence_lifecycle_schema(repo)
        started_at = encode_instant(datetime.now(UTC))
        repo.execute(
            """
            CREATE (:Episodic {
                uuid: 'q-race-1',
                name: 'race-1',
                content: 'race one',
                namespace: 'tenant-race',
                group_id: 'tenant-race',
                processing_state: 'ENRICHING',
                processing_owner: 'worker-1',
                processing_started_at: $started_at,
                publish_protocol_claimed_at: $started_at,
                reserved_twin_uuids: ['twin-race-1']
            })
            CREATE (:Episodic {
                uuid: 'q-race-2',
                name: 'race-2',
                content: 'race two',
                namespace: 'tenant-race',
                group_id: 'tenant-race',
                processing_state: 'ENRICHING',
                processing_owner: 'worker-1',
                processing_started_at: $started_at,
                publish_protocol_claimed_at: $started_at,
                reserved_twin_uuids: ['twin-race-2']
            })
            """,
            {"started_at": started_at},
        )
        driver = repo.graphiti_driver()
        session = driver.session()

        # Ordering A: publish holds namespace lock; concurrent seal_memory contends and waits.
        gate1 = pf.read_gate_fence(repo, "tenant-race")
        claim1 = pf.ClaimFence(
            q_uuid="q-race-1",
            worker_id="worker-1",
            claim_started_at=started_at,
            namespace_key="tenant-race",
            reserved_twin_uuid="twin-race-1",
        )
        fence1 = pf.MenhirPublishFence(claim1, gate1)
        publish_entered = asyncio.Event()
        release_publish = asyncio.Event()
        timestamps: dict[str, float] = {}

        async def slow_publish(tx, *, publish_fence, fence_episode_uuid):
            await publish_fence.before_write(
                tx, episode_uuid=fence_episode_uuid, previous_episode_uuids=[]
            )
            publish_entered.set()
            await release_publish.wait()
            await tx.run(
                "CREATE (:Episodic {uuid: $u, name: 'twin-race-1', group_id: 'tenant-race'})",
                u=fence_episode_uuid,
            )
            await publish_fence.after_write(
                tx,
                episode_uuid=fence_episode_uuid,
                entity_node_uuids=[],
                entity_edge_uuids=[],
                previous_episode_uuids=[],
            )
            timestamps["publish_done"] = time.monotonic()

        publish_task = asyncio.create_task(
            session.execute_write(
                slow_publish, publish_fence=fence1, fence_episode_uuid="twin-race-1"
            )
        )
        await asyncio.wait_for(publish_entered.wait(), timeout=5.0)

        def _timed_seal_memory():
            res = ef.seal_memory(repo, "op-race-1", ["q-race-1"], caller_namespace="tenant-race")
            timestamps["seal_done"] = time.monotonic()
            return res

        seal_task = asyncio.create_task(asyncio.to_thread(_timed_seal_memory))
        await asyncio.sleep(0.15)
        assert not seal_task.done(), "seal_memory must block while publish holds namespace lock"
        release_publish.set()
        await publish_task
        seal_res = await seal_task
        assert timestamps["publish_done"] <= timestamps["seal_done"]
        assert {"q-race-1", "twin-race-1"} <= set(seal_res.closure_uuids)
        assert await asyncio.to_thread(ef.release_memory, repo, "op-race-1") == ["tenant-race"]

        # Ordering B: seal_namespace holds namespace lock; concurrent publish contends and is vetoed.
        gate2 = pf.read_gate_fence(repo, "tenant-race")
        claim2 = pf.ClaimFence(
            q_uuid="q-race-2",
            worker_id="worker-1",
            claim_started_at=started_at,
            namespace_key="tenant-race",
            reserved_twin_uuid="twin-race-2",
        )
        fence2 = pf.MenhirPublishFence(claim2, gate2)
        seal_entered = threading.Event()
        release_seal = threading.Event()
        publish_body_entered = asyncio.Event()
        orig_execute = repo.execute

        def _gated_execute(query, params=None, **kwargs):
            result = orig_execute(query, params=params, **kwargs)
            if params and params.get("op_id") == "op-race-2" and "erasing_ops" in query:
                seal_entered.set()
                release_seal.wait(timeout=5.0)
            return result

        repo.execute = _gated_execute  # type: ignore[method-assign]
        try:
            seal_task2 = asyncio.create_task(
                asyncio.to_thread(ef.seal_namespace, repo, "op-race-2", "tenant-race")
            )
            assert await asyncio.to_thread(seal_entered.wait, 5.0)

            async def contending_publish(tx, *, publish_fence, fence_episode_uuid):
                publish_body_entered.set()
                await publish_fence.before_write(
                    tx, episode_uuid=fence_episode_uuid, previous_episode_uuids=[]
                )
                await tx.run("CREATE (:Episodic {uuid: $u})", u=fence_episode_uuid)

            publish_task2 = asyncio.create_task(
                session.execute_write(
                    contending_publish, publish_fence=fence2, fence_episode_uuid="twin-race-2"
                )
            )
            await asyncio.sleep(0.15)
            assert not publish_task2.done(), "publish must block while seal holds namespace lock"
            assert not publish_body_entered.is_set()
            release_seal.set()
            await seal_task2
            with pytest.raises(pf.PublishFenced, match="epoch_moved"):
                await publish_task2
        finally:
            repo.execute = orig_execute  # type: ignore[method-assign]
        assert repo.execute("MATCH (g:Episodic {uuid: 'twin-race-2'}) RETURN count(g) AS cnt") == [
            {"cnt": 0}
        ]
        assert await asyncio.to_thread(ef.release_memory, repo, "op-race-2") == ["tenant-race"]

        # Persisted partial publish across close() and reopen -> startup sweep cleans orphan only,
        # also when an earlier start has stamped it (#1823).
        repo.execute(
            """
            CREATE (q3:Episodic {
                uuid: 'q-reopen',
                namespace: 'tenant-race',
                group_id: 'tenant-race',
                processing_state: 'ENRICHING',
                reserved_twin_uuids: ['twin-reopen']
            })
            CREATE (g3:Episodic {uuid: 'twin-reopen', group_id: 'tenant-race',
                                 valid_at: '2026-12-01T12:00:00+00:00', processing_state: 'READY'})
            CREATE (e:Entity {uuid: 'ent-reopen', name: 'Ent', group_id: 'tenant-race'})
            CREATE (g3)-[:MENTIONS]->(e)
            CREATE (e)-[:RELATES_TO {uuid: 'edge-reopen-shared', episodes: ['older-ep', 'twin-reopen']}]->(e)
            """
        )
        await driver.close()
        driver = None
        repo.close()
    finally:
        if driver is not None:
            await driver.close()
        if not repo._closed:
            repo.close()

    reopened = FalkorLiteRepository(db_path)
    try:
        assert evidence_lifecycle_schema_ready(reopened) is True
        swept = sweep_unlinked_reserved_twins(reopened)
        assert swept["twins_deleted"] == 1
        assert reopened.execute(
            "MATCH (g:Episodic {uuid: 'twin-reopen'}) RETURN count(g) AS cnt"
        ) == [{"cnt": 0}]
        assert reopened.execute(
            "MATCH ()-[r:RELATES_TO {uuid: 'edge-reopen-shared'}]->() RETURN r.episodes AS eps"
        ) == [{"eps": ["older-ep"]}]
        assert reopened.execute(
            "MATCH (q:Episodic {uuid: 'q-race-1'}) RETURN q.resolved_episode_uuid AS resolved"
        ) == [{"resolved": "twin-race-1"}]
    finally:
        reopened.close()
