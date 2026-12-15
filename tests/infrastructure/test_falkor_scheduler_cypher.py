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
from menhir.services.scheduler_tasks import retry_failed_enrichments


@pytest.mark.online
@pytest.mark.timeout(120)
def test_falkor_retry_candidates_and_linked_twin_artifact(tmp_path: Path) -> None:
    """Verify fetch_failed_episode_retry_candidates (tiers 0/1/2/3 + all eligibility edge cases)
    and linked_twin_artifact execute cleanly on live FalkorDBLite without Neo4j-only EXISTS{} or
    duration() syntax."""
    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "scheduler-retry.rdb"
    ns = f"ns-sched-{uuid4().hex[:8]}"
    now = datetime.now(UTC)
    # Straddle the 24h (86400s) park-recheck cutoff tightly (+/- 1 minute) so unit errors fail.
    old_parked = encode_instant(now - timedelta(hours=24, minutes=1))
    recent_parked = encode_instant(now - timedelta(hours=23, minutes=59))
    prior_failed = encode_instant(now - timedelta(hours=2))

    # Failure timestamps intentionally run OPPOSITE to retry tier (older tier-2, newer tier-0)
    # so the test proves tier-first ordering rather than timestamp-only ordering.
    failed_t2_recheck = encode_instant(now - timedelta(minutes=60))
    failed_t1_multi_ent = encode_instant(now - timedelta(minutes=50))
    failed_t1_outcome_only = encode_instant(now - timedelta(minutes=45))
    failed_t0_fresh = encode_instant(now - timedelta(minutes=40))
    failed_t0_refailed = encode_instant(now - timedelta(minutes=35))
    failed_t3_empty_twin = encode_instant(now - timedelta(minutes=30))
    failed_t3_exhausted = encode_instant(now - timedelta(minutes=25))
    failed_t3_missing_twin = encode_instant(now - timedelta(minutes=20))
    failed_erasure_marked = encode_instant(now - timedelta(minutes=15))

    ep_t0_fresh = f"ep-t0-fresh-{uuid4().hex}"
    ep_t0_refailed = f"ep-t0-refailed-{uuid4().hex}"
    ep_t1_multi = f"ep-t1-multi-{uuid4().hex}"
    twin_t1_multi = f"twin-t1-multi-{uuid4().hex}"
    ent_t1_a = f"ent-t1-a-{uuid4().hex}"
    ent_t1_b = f"ent-t1-b-{uuid4().hex}"
    ep_t1_outcome = f"ep-t1-outcome-{uuid4().hex}"
    twin_t1_outcome = f"twin-t1-outcome-{uuid4().hex}"
    ep_t2_recheck = f"ep-t2-recheck-{uuid4().hex}"
    ep_t3_empty = f"ep-t3-empty-{uuid4().hex}"
    twin_empty = f"twin-empty-{uuid4().hex}"
    ep_t3_exhausted = f"ep-t3-exhausted-{uuid4().hex}"
    twin_exhausted = f"twin-exhausted-{uuid4().hex}"
    ent_exhausted = f"ent-exhausted-{uuid4().hex}"
    ep_t3_missing = f"ep-t3-missing-{uuid4().hex}"
    ep_marked = f"ep-marked-{uuid4().hex}"

    repo = FalkorLiteRepository(db_file, database="menhir")
    try:
        backend = build_graph_backend(repo)
        adapter = build_graph_adapter(backend, MemorySettings())

        # Tier 0a: unparked FAILED episode.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't0-fresh', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1})",
            {"u": ep_t0_fresh, "ns": ns, "ts": failed_t0_fresh},
        )
        # Tier 0b: previously parked episode that subsequently failed again (retry_parked_for != failed_at).
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't0-refailed', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 2, "
            "retry_parked_for: $old_ts, retry_parked_at: $parked, retry_parked_reason: 'terminal'})",
            {"u": ep_t0_refailed, "ns": ns, "ts": failed_t0_refailed, "old_ts": prior_failed, "parked": recent_parked},
        )
        # Tier 1a: parked FAILED episode with completed twin mentioning MULTIPLE entities (must not duplicate).
        repo.execute(
            "CREATE (q:Episodic {uuid: $u, name: 't1-multi', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'terminal', "
            "resolved_episode_uuid: $twin}) "
            "CREATE (g:Episodic {uuid: $twin, name: 'twin-multi', namespace: $ns, group_id: $ns}) "
            "CREATE (e1:Entity {uuid: $e1, name: 'Linked Entity A', namespace: $ns, group_id: $ns}) "
            "CREATE (e2:Entity {uuid: $e2, name: 'Linked Entity B', namespace: $ns, group_id: $ns}) "
            "CREATE (g)-[:MENTIONS {uuid: 'm-t1-a'}]->(e1) "
            "CREATE (g)-[:MENTIONS {uuid: 'm-t1-b'}]->(e2)",
            {
                "u": ep_t1_multi,
                "ns": ns,
                "ts": failed_t1_multi_ent,
                "parked": recent_parked,
                "twin": twin_t1_multi,
                "e1": ent_t1_a,
                "e2": ent_t1_b,
            },
        )
        # Tier 1b: parked FAILED episode with recorded completion outcome ('policy_empty') and NO entities.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't1-outcome', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'terminal', "
            "resolved_episode_uuid: $twin, resolved_extraction_outcome: 'policy_empty'}) "
            "CREATE (:Episodic {uuid: $twin, name: 'twin-outcome', namespace: $ns, group_id: $ns})",
            {"u": ep_t1_outcome, "ns": ns, "ts": failed_t1_outcome_only, "parked": recent_parked, "twin": twin_t1_outcome},
        )
        # Tier 2: parked FAILED episode past 24h recheck cutoff.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't2', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'manual_review'})",
            {"u": ep_t2_recheck, "ns": ns, "ts": failed_t2_recheck, "parked": old_parked},
        )
        # Tier 3a: recently parked FAILED episode with an incomplete empty twin -> excluded.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't3-empty', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'manual_review', "
            "resolved_episode_uuid: $twin}) "
            "CREATE (:Episodic {uuid: $twin, name: 'twin-empty', namespace: $ns, group_id: $ns})",
            {"u": ep_t3_empty, "ns": ns, "ts": failed_t3_empty_twin, "parked": recent_parked, "twin": twin_empty},
        )
        # Tier 3b: parked as 'exhausted' even with a completed twin -> excluded until recheck.
        repo.execute(
            "CREATE (q:Episodic {uuid: $u, name: 't3-exhausted', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 5, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'exhausted', "
            "resolved_episode_uuid: $twin}) "
            "CREATE (g:Episodic {uuid: $twin, name: 'twin-exhausted', namespace: $ns, group_id: $ns}) "
            "CREATE (e:Entity {uuid: $ent, name: 'Exhausted Entity', namespace: $ns, group_id: $ns}) "
            "CREATE (g)-[:MENTIONS]->(e)",
            {
                "u": ep_t3_exhausted,
                "ns": ns,
                "ts": failed_t3_exhausted,
                "parked": recent_parked,
                "twin": twin_exhausted,
                "ent": ent_exhausted,
            },
        )
        # Tier 3c: parked episode pointing to a missing twin -> excluded.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 't3-missing', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "retry_parked_for: $ts, retry_parked_at: $parked, retry_parked_reason: 'terminal', "
            "resolved_episode_uuid: $missing})",
            {
                "u": ep_t3_missing,
                "ns": ns,
                "ts": failed_t3_missing_twin,
                "parked": recent_parked,
                "missing": f"missing-twin-{uuid4().hex}",
            },
        )
        # Excluded: unparked FAILED episode covered by an ErasureMarker.
        repo.execute(
            "CREATE (:Episodic {uuid: $u, name: 'marked', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1}) "
            "CREATE (:ErasureMarker {subject_uuid: $u})",
            {"u": ep_marked, "ns": ns, "ts": failed_erasure_marked},
        )

        # Bounded limit smaller than candidate count must preserve tier-first ordering and truncate.
        limited = adapter.fetch_failed_episode_retry_candidates(limit=3)
        assert [row["uuid"] for row in limited] == [
            ep_t0_fresh,
            ep_t0_refailed,
            ep_t1_multi,
        ]

        candidates = adapter.fetch_failed_episode_retry_candidates(limit=20)
        returned_uuids = [row["uuid"] for row in candidates]
        assert returned_uuids == [
            ep_t0_fresh,
            ep_t0_refailed,
            ep_t1_multi,
            ep_t1_outcome,
            ep_t2_recheck,
        ]
        # Multi-entity twin must not duplicate the retry candidate.
        assert returned_uuids.count(ep_t1_multi) == 1

        artifact_multi = adapter.linked_twin_artifact(ep_t1_multi)
        assert artifact_multi is not None
        assert artifact_multi["resolved_episode_uuid"] == twin_t1_multi
        assert artifact_multi["completed"] is True
        assert set(artifact_multi["entity_uuids"]) == {ent_t1_a, ent_t1_b}
        assert set(artifact_multi["episodic_edge_uuids"]) == {"m-t1-a", "m-t1-b"}

        artifact_outcome = adapter.linked_twin_artifact(ep_t1_outcome)
        assert artifact_outcome is not None
        assert artifact_outcome["resolved_episode_uuid"] == twin_t1_outcome
        assert artifact_outcome["completed"] is True
        assert artifact_outcome["entity_uuids"] == []

        artifact_empty = adapter.linked_twin_artifact(ep_t3_empty)
        assert artifact_empty is not None
        assert artifact_empty["resolved_episode_uuid"] == twin_empty
        assert artifact_empty["completed"] is False
    finally:
        repo.close()


@pytest.mark.online
@pytest.mark.timeout(120)
def test_falkor_orphaned_assertions_fairness_and_namespace_isolation(tmp_path: Path) -> None:
    """Verify TypedAssertionRepository.orphaned_assertions and orphaned_subject_uuids preserve
    multi-namespace filtering, exclude non-orphans/excluded silos, and rotate past attempted rows
    under a bounded limit without starving remaining orphans."""
    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "scheduler-orphans.rdb"
    ns_a = f"ns-a-{uuid4().hex[:8]}"
    ns_b = f"ns-b-{uuid4().hex[:8]}"
    ns_excluded = f"ns-excl-{uuid4().hex[:8]}"

    live_subject = f"ent-live-{uuid4().hex}"
    orphan_a1 = f"ent-orphan-a1-{uuid4().hex}"
    orphan_a2 = f"ent-orphan-a2-{uuid4().hex}"
    orphan_b1 = f"ent-orphan-b1-{uuid4().hex}"
    orphan_excl = f"ent-orphan-excl-{uuid4().hex}"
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
            {"e": live_subject, "ns": ns_a, "a1": f"a-live-{uuid4().hex}"},
        )
        # 3 orphans across ns_a and ns_b + 1 orphan in excluded namespace.
        for idx, (subj, ns) in enumerate(
            [
                (orphan_a1, ns_a),
                (orphan_a2, ns_a),
                (orphan_b1, ns_b),
                (orphan_excl, ns_excluded),
            ]
        ):
            repo.execute(
                "CREATE (:TypedAssertion {assertion_id: $aid, subject_uuid: $s, namespace: $ns, "
                "superseded: false, binding_pending: false})",
                {"aid": f"a-orphan-{idx}-{uuid4().hex}", "s": subj, "ns": ns},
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
                "ns": ns_a,
                "a3": f"a-pend-{uuid4().hex}",
                "a4": f"a-sup-{uuid4().hex}",
            },
        )

        # Bounded pass 1 (limit=2) across [ns_a, ns_b]: excludes ns_excluded.
        pass1 = adapter.orphaned_assertions(namespaces=[ns_a, ns_b], limit=2)
        assert len(pass1) == 2
        assert all(item["namespace"] in {ns_a, ns_b} for item in pass1)
        pass1_subjects = {item["subject_uuid"] for item in pass1}
        assert orphan_excl not in pass1_subjects

        # Stamp pass 1 as attempted -> pass 2 must surface the unattempted 3rd orphan first.
        now_iso = datetime.now(UTC).isoformat()
        stamped = adapter.mark_orphan_repair_attempted(pass1, at=now_iso)
        assert stamped == 2

        pass2 = adapter.orphaned_assertions(namespaces=[ns_a, ns_b], limit=2)
        assert len(pass2) == 2
        remaining = {orphan_a1, orphan_a2, orphan_b1} - pass1_subjects
        assert len(remaining) == 1
        assert pass2[0]["subject_uuid"] == next(iter(remaining))

        # Unscoped query sees all 4 real orphans (excluding live, pending, superseded).
        all_orphans = adapter.orphaned_assertions(namespaces=None, limit=20)
        assert {item["subject_uuid"] for item in all_orphans} == {
            orphan_a1,
            orphan_a2,
            orphan_b1,
            orphan_excl,
        }
        assert set(ta_repo.orphaned_subject_uuids(limit=20)) == {
            orphan_a1,
            orphan_a2,
            orphan_b1,
            orphan_excl,
        }
    finally:
        repo.close()


@pytest.mark.online
@pytest.mark.timeout(120)
async def test_falkor_scheduler_retry_and_orphan_repair_end_to_end_transitions(
    tmp_path: Path,
) -> None:
    """Execute the real maintenance scheduler recovery entry points (retry_failed_enrichments
    and scalar_state_service.repair_orphaned_assertions) against live FalkorDBLite and assert
    durable graph state transitions."""
    pytest.importorskip("redislite.falkordb_client")

    db_file = tmp_path / "scheduler-e2e.rdb"
    ns = f"ns-sched-e2e-{uuid4().hex[:8]}"
    old_failed_at = encode_instant(datetime.now(UTC) - timedelta(hours=1))

    ep_retryable = f"ep-retryable-{uuid4().hex}"
    ep_terminal = f"ep-terminal-{uuid4().hex}"
    absorbed_uuid = f"ent-absorbed-{uuid4().hex}"
    survivor_uuid = f"ent-survivor-{uuid4().hex}"
    unresolvable_uuid = f"ent-unresolvable-{uuid4().hex}"
    merge_op_id = f"merge-op-{uuid4().hex}"

    repo = FalkorLiteRepository(db_file, database="menhir")
    try:
        backend = build_graph_backend(repo)
        adapter = build_graph_adapter(backend, MemorySettings())

        # 1. Seed a transient retryable FAILED episode and a terminal FAILED episode.
        repo.execute(
            "CREATE (:Episodic {uuid: $u1, name: 'retryable', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "processing_error: 'TimeoutError: provider timed out'}) "
            "CREATE (:Episodic {uuid: $u2, name: 'terminal', namespace: $ns, group_id: $ns, "
            "processing_state: 'FAILED', processing_completed_at: $ts, processing_attempts: 1, "
            "processing_error: 'relationless_extraction retryable=false'})",
            {"u1": ep_retryable, "u2": ep_terminal, "ns": ns, "ts": old_failed_at},
        )

        class _LiveRetryIngestStub:
            def __init__(self) -> None:
                self.requeued: list[str] = []

            def get_max_enrichment_attempts(self) -> int:
                return 5

            def get_context_window_retry_attempts(self) -> int:
                return 5

            def get_queue_depth(self) -> int:
                return len(self.requeued)

            def get_llm_session_window_seconds(self) -> int:
                return 900

            async def requeue_failed_episode(self, episode_uuid: str) -> bool:
                ok = adapter.mark_episode_pending(episode_uuid)
                if ok:
                    self.requeued.append(episode_uuid)
                return ok

        ingest_stub = _LiveRetryIngestStub()
        retry_res = await retry_failed_enrichments(ingest_stub, adapter, failed_retry_limit=20)
        assert retry_res["requeued"] == 1
        assert retry_res["terminal"] == 1
        assert ingest_stub.requeued == [ep_retryable]

        # Verify durable FalkorDBLite state transitions: retryable -> PENDING, terminal -> parked.
        retryable_row = adapter.fetch_episode_processing(ep_retryable)
        assert retryable_row is not None
        assert retryable_row.get("processing_state") == "PENDING"

        parked_rows = repo.execute(
            "MATCH (n:Episodic {uuid: $u}) "
            "RETURN n.processing_state AS state, n.retry_parked_reason AS reason, "
            "n.retry_parked_for AS parked_for",
            {"u": ep_terminal},
        )
        assert parked_rows and parked_rows[0]["state"] == "FAILED"
        assert parked_rows[0]["reason"] == "terminal"
        assert parked_rows[0]["parked_for"] is not None

        # Second scheduler tick must skip the parked terminal episode.
        retry_res_2 = await retry_failed_enrichments(ingest_stub, adapter, failed_retry_limit=20)
        assert retry_res_2["candidates"] == 0

        # 2. Seed an orphaned assertion with committed merge lineage to a live survivor,
        #    plus an unresolvable orphan without lineage.
        now_iso = datetime.now(UTC).isoformat()
        repo.execute(
            "CREATE (:Entity {uuid: $surv, name: 'Survivor Entity', namespace: $ns, group_id: $ns}) "
            "CREATE (:TypedAssertion {assertion_id: $a1, assertion_key: $k1, subject_uuid: $abs, "
            "subject_display: 'Absorbed', namespace: $ns, attribute: 'role', scope: 'global', "
            "value_kind: 'string', operation: 'set', value_json: '\"lead\"', "
            "valid_at: $ts, learned_at: $ts, superseded: false, binding_pending: false}) "
            "CREATE (:TypedAssertion {assertion_id: $a2, assertion_key: $k2, subject_uuid: $unres, "
            "subject_display: 'Ghost', namespace: $ns, attribute: 'role', scope: 'global', "
            "value_kind: 'string', operation: 'set', value_json: '\"none\"', "
            "valid_at: $ts, learned_at: $ts, superseded: false, binding_pending: false})",
            {
                "surv": survivor_uuid,
                "abs": absorbed_uuid,
                "unres": unresolvable_uuid,
                "ns": ns,
                "a1": f"ta-rebind-{uuid4().hex}",
                "k1": f"k-rebind-{uuid4().hex}",
                "a2": f"ta-unres-{uuid4().hex}",
                "k2": f"k-unres-{uuid4().hex}",
                "ts": now_iso,
            },
        )

        scalar_svc = adapter.scalar_state_service()
        orphan_res = scalar_svc.repair_orphaned_assertions(
            committed_merges=[
                {
                    "op_id": merge_op_id,
                    "absorbed_uuid": absorbed_uuid,
                    "survivor_uuid": survivor_uuid,
                }
            ],
            allowed_namespaces={ns},
            limit=20,
        )
        assert orphan_res["orphans"] == 2
        assert orphan_res["repaired"] == [absorbed_uuid]
        assert orphan_res["unresolved"] == [unresolvable_uuid]
        assert orphan_res["errored"] == []

        # Verify durable rebind onto survivor and stamped attempt timestamp on unresolvable orphan.
        rebound = repo.execute(
            "MATCH (a:TypedAssertion {subject_uuid: $surv, namespace: $ns}) "
            "RETURN count(a) AS c",
            {"surv": survivor_uuid, "ns": ns},
        )
        assert rebound and int(rebound[0]["c"]) == 1

        stamped_unres = repo.execute(
            "MATCH (a:TypedAssertion {subject_uuid: $u, namespace: $ns}) "
            "RETURN a.orphan_repair_attempted_at AS attempted",
            {"u": unresolvable_uuid, "ns": ns},
        )
        assert stamped_unres and stamped_unres[0]["attempted"] is not None
    finally:
        repo.close()
