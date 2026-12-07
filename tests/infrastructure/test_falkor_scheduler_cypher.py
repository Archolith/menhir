"""Live FalkorDBLite qualification tests for maintenance scheduler Cypher queries (#109)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from menhir.config import MemorySettings
from menhir.core.bootstrap import build_graph_adapter
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend


@pytest.mark.online
@pytest.mark.timeout(120)
def test_falkor_retry_candidates_and_linked_twin_artifact(tmp_path: Path) -> None:
    """Verify fetch_failed_episode_retry_candidates (tiers 0/1/2/3) and linked_twin_artifact
    execute cleanly on live FalkorDBLite without Neo4j-only EXISTS{} or duration() syntax."""
    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "scheduler-retry.rdb"
    ns = f"ns-sched-{uuid4().hex[:8]}"
    now = datetime.now(UTC)
    old_parked = encode_instant(now - timedelta(hours=48))
    recent_parked = encode_instant(now - timedelta(minutes=5))
    failed_t0 = encode_instant(now - timedelta(minutes=40))
    failed_t1 = encode_instant(now - timedelta(minutes=30))
    failed_t2 = encode_instant(now - timedelta(minutes=20))
    failed_t3 = encode_instant(now - timedelta(minutes=10))

    ep_t0 = f"ep-t0-{uuid4().hex}"
    ep_t1 = f"ep-t1-{uuid4().hex}"
    twin_t1 = f"twin-t1-{uuid4().hex}"
    ent_t1 = f"ent-t1-{uuid4().hex}"
    ep_t2 = f"ep-t2-{uuid4().hex}"
    ep_t3 = f"ep-t3-{uuid4().hex}"
    twin_empty = f"twin-empty-{uuid4().hex}"

    repo = FalkorLiteRepository(db_file, database="menhir")
    try:
        backend = build_graph_backend(repo)
        adapter = build_graph_adapter(backend, MemorySettings())

        # Tier 0: unparked FAILED episode.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't0', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1})",
            {"u": ep_t0, "ns": ns, "ts": failed_t0},
        )
        # Tier 1: parked FAILED episode with completed twin (:Episodic)-[:MENTIONS]->(:Entity).
        repo.execute(
            "CREATE (q:Episodic {uuid: $u, name: 't1', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'transient', "
            "resolved_episode_uuid: $twin}) "
            "CREATE (g:Episodic {uuid: $twin, name: 'twin1', namespace: $ns, group_id: $ns}) "
            "CREATE (e:Entity {uuid: $ent, name: 'Linked Entity', namespace: $ns, group_id: $ns}) "
            "CREATE (g)-[:MENTIONS]->(e)",
            {"u": ep_t1, "ns": ns, "ts": failed_t1, "parked": recent_parked, "twin": twin_t1, "ent": ent_t1},
        )
        # Tier 2: parked FAILED episode past 24h recheck cutoff.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't2', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'manual_review'})",
            {"u": ep_t2, "ns": ns, "ts": failed_t2, "parked": old_parked},
        )
        # Tier 3: recently parked FAILED episode with an incomplete empty twin -> excluded.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't3', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'manual_review', "
            "resolved_episode_uuid: $twin}) "
            "CREATE (:Episodic {uuid: $twin, name: 'twin-empty', namespace: $ns, group_id: $ns})",
            {"u": ep_t3, "ns": ns, "ts": failed_t3, "parked": recent_parked, "twin": twin_empty},
        )

        candidates = adapter.fetch_failed_episode_retry_candidates(limit=10)
        returned_uuids = [row["uuid"] for row in candidates]
        assert returned_uuids == [ep_t0, ep_t1, ep_t2]

        artifact_ok = adapter.linked_twin_artifact(ep_t1)
        assert artifact_ok is not None
        assert artifact_ok["resolved_episode_uuid"] == twin_t1
        assert artifact_ok["completed"] is True
        assert ent_t1 in artifact_ok["entity_uuids"]

        artifact_empty = adapter.linked_twin_artifact(ep_t3)
        assert artifact_empty is not None
        assert artifact_empty["resolved_episode_uuid"] == twin_empty
        assert artifact_empty["completed"] is False
    finally:
        repo.close()


@pytest.mark.online
@pytest.mark.timeout(120)
def test_falkor_orphaned_assertions_and_subject_uuids(tmp_path: Path) -> None:
    """Verify TypedAssertionRepository.orphaned_assertions and orphaned_subject_uuids execute
    cleanly on live FalkorDBLite without Neo4j-only NOT EXISTS { MATCH ... } syntax."""
    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "scheduler-orphans.rdb"
    ns = f"ns-orphan-{uuid4().hex[:8]}"
    live_subject = f"ent-live-{uuid4().hex}"
    orphan_subject = f"ent-orphan-{uuid4().hex}"
    pending_subject = f"unbound:{uuid4().hex}"
    superseded_subject = f"ent-superseded-{uuid4().hex}"

    repo = FalkorLiteRepository(db_file, database="menhir")
    try:
        backend = build_graph_backend(repo)
        adapter = build_graph_adapter(backend, MemorySettings())
        ta_repo = backend.typed_assertions()

        # Live entity + bound assertion -> NOT an orphan.
        repo.execute(
            "CREATE (:Entity {uuid: $e, name: 'Alive', namespace: $ns, group_id: $ns}) "
            "CREATE (:TypedAssertion {assertion_id: $a1, subject_uuid: $e, namespace: $ns, "
            "superseded: false, binding_pending: false})",
            {"e": live_subject, "ns": ns, "a1": f"a-live-{uuid4().hex}"},
        )
        # Bound assertion whose entity no longer exists -> ORPHAN.
        repo.execute(
            "CREATE (:TypedAssertion {assertion_id: $a2, subject_uuid: $s, namespace: $ns, "
            "superseded: false, binding_pending: false})",
            {"s": orphan_subject, "ns": ns, "a2": f"a-orphan-{uuid4().hex}"},
        )
        # Pending advisory & superseded assertions without entity -> EXCLUDED.
        repo.execute(
            "CREATE (:TypedAssertion {assertion_id: $a3, subject_uuid: $p, namespace: $ns, "
            "superseded: false, binding_pending: true}) "
            "CREATE (:TypedAssertion {assertion_id: $a4, subject_uuid: $sup, namespace: $ns, "
            "superseded: true, binding_pending: false})",
            {
                "p": pending_subject,
                "sup": superseded_subject,
                "ns": ns,
                "a3": f"a-pend-{uuid4().hex}",
                "a4": f"a-sup-{uuid4().hex}",
            },
        )

        # Verify through both MemoryGraphAdapter (used by scheduler_consolidate_personal_memory)
        # and backend.typed_assertions() directly, with both scoped and unscoped namespaces.
        assert adapter.orphaned_assertions(namespaces=[ns], limit=10) == [
            {"subject_uuid": orphan_subject, "namespace": ns}
        ]
        assert adapter.orphaned_assertions(namespaces=None, limit=10) == [
            {"subject_uuid": orphan_subject, "namespace": ns}
        ]
        assert ta_repo.orphaned_subject_uuids(limit=10) == [orphan_subject]
    finally:
        repo.close()
