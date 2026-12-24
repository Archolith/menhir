"""Live FalkorDBLite tests for self-contained Phase 3 FalkorBackend OOP repositories."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest


class _StubDigests:
    def active_key_ids(self) -> tuple[str, ...]:
        return ("k1",)

    def probes_for_publication(
        self,
        *,
        namespace_key: str,
        queued_episode_uuid: str,
        remote_episode_uuid: str | None,
        operation_id: str,
    ):
        import hashlib
        from menhir.infrastructure.evidence_publication_intents_models import TombstoneProbe

        raw = f"{namespace_key}|{queued_episode_uuid}|{remote_episode_uuid or ''}|{operation_id}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return (TombstoneProbe(digest=digest, key_id="k1"),)


class _StubManifests:
    def created_artifacts(self, *, intent, remote_episode_uuid: str | None):
        from menhir.infrastructure.evidence_publication_intents_models import (
            GraphitiArtifactManifest,
        )

        nodes = (remote_episode_uuid,) if remote_episode_uuid else ()
        return GraphitiArtifactManifest(
            node_uuids=nodes,
            edge_uuids=(),
            complete=True,
            quarantine_safe=True,
        )


@pytest.mark.online
def test_falkor_phase3_publication_intents_counting_and_retire(tmp_path):
    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
    from menhir.infrastructure.graph_backend import build_graph_backend
    from menhir.services.retire_judge import nominate

    repo = FalkorLiteRepository(tmp_path / "phase3_b1.rdb")
    backend = build_graph_backend(repo)
    try:
        # 1. FalkorEvidencePublicationIntentRepository: full lifecycle + recovery + tombstone quarantine
        digests = _StubDigests()
        intents = backend.publication_intents(
            tombstone_digests=digests,
            artifact_manifests=_StubManifests(),
        )
        ref_t1 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
        created = intents.begin(
            episode_uuid="ep-pub-1",
            namespace="ns1",
            expected_name="ep-pub-1",
            source_description="test",
            reference_time=ref_t1,
        )
        assert created.episode_uuid == "ep-pub-1"
        assert created.dispatch_allowed is True
        fetched = intents.get("ep-pub-1")
        assert fetched is not None and fetched.episode_uuid == "ep-pub-1"

        # 1a. Finalize exact remote episode + fetch_episode_artifact
        repo.execute(
            """
            CREATE (:Episodic {
                uuid: 'remote-ep-1', name: 'ep-pub-1', namespace: 'ns1', group_id: 'ns1',
                source_description: 'test', valid_at: $ref_time
            })
            """,
            {"ref_time": ref_t1.isoformat()},
        )
        fin = intents.finalize_remote_outcome(created, remote_episode_uuid="remote-ep-1")
        assert fin.status == "FINALIZED" and fin.resolved_episode_uuid == "remote-ep-1"
        art = intents.fetch_episode_artifact(created, "remote-ep-1")
        assert art is not None and art.resolved_episode_uuid == "remote-ep-1"

        # 1b. Claim, release, stale-lease takeover, and reconcile_claim discovery
        ref_t2 = datetime(2026, 12, 1, 13, 0, 0, tzinfo=UTC)
        pending_intent = intents.begin(
            episode_uuid="ep-pub-2",
            namespace="ns1",
            expected_name="ep-pub-2",
            source_description="recovery-test",
            reference_time=ref_t2,
        )
        claimed1 = intents.claim_pending(owner_id="worker-a", limit=10, lease_seconds=60)
        assert len(claimed1) == 1 and claimed1[0].episode_uuid == "ep-pub-2"
        # No remote episode yet -> reconcile_claim releases back to PENDING
        assert intents.reconcile_claim(claimed1[0]) is None
        after_rel = intents.get("ep-pub-2")
        assert after_rel is not None and after_rel.status == "PENDING"
        # Claim again and simulate expired (stale) lease
        claimed2 = intents.claim_pending(owner_id="worker-a", limit=10, lease_seconds=60)
        assert len(claimed2) == 1
        repo.execute(
            "MATCH (i:EvidencePublicationIntent {intent_key: $k}) "
            "SET i.lease_expires_at = '2020-01-01T00:00:00.000000+00:00'",
            {"k": pending_intent.intent_key},
        )
        # Worker-b takes over the stale lease and reconciles once remote episode exists
        repo.execute(
            """
            CREATE (:Episodic {
                uuid: 'remote-ep-2', name: 'ep-pub-2', namespace: 'ns1', group_id: 'ns1',
                source_description: 'recovery-test', valid_at: $ref_time
            })
            """,
            {"ref_time": ref_t2.isoformat()},
        )
        claimed3 = intents.claim_pending(owner_id="worker-b", limit=10, lease_seconds=60)
        assert len(claimed3) == 1 and claimed3[0].lease_owner == "worker-b"
        rec_trans = intents.reconcile_claim(claimed3[0])
        assert rec_trans is not None and rec_trans.status == "FINALIZED"
        assert rec_trans.resolved_episode_uuid == "remote-ep-2"

        # 1c. Active tombstone quarantines instead of finalizing
        ref_t3 = datetime(2026, 12, 1, 14, 0, 0, tzinfo=UTC)
        tomb_intent = intents.begin(
            episode_uuid="ep-pub-3",
            namespace="ns1",
            expected_name="ep-pub-3",
            source_description="tomb-test",
            reference_time=ref_t3,
        )
        probe = digests.probes_for_publication(
            namespace_key="ns1",
            queued_episode_uuid="ep-pub-3",
            remote_episode_uuid="remote-ep-3",
            operation_id=tomb_intent.operation_id,
        )[0]
        repo.execute(
            """
            CREATE (:Episodic {
                uuid: 'remote-ep-3', name: 'ep-pub-3', namespace: 'ns1', group_id: 'ns1',
                source_description: 'tomb-test', valid_at: $ref_time
            }),
            (:EvidenceTombstone {
                digest: $digest, key_id: $key_id, status: 'ACTIVE', active: true
            })
            """,
            {"ref_time": ref_t3.isoformat(), "digest": probe.digest, "key_id": probe.key_id},
        )
        q_trans = intents.finalize_remote_outcome(tomb_intent, remote_episode_uuid="remote-ep-3")
        assert q_trans.status == "QUARANTINED" and q_trans.reason == "active_tombstone"

        # 2. FalkorCountDecisionRepository
        cdr = backend.count_decisions()
        old_ts = encode_instant(datetime.now(UTC) - timedelta(hours=2))
        repo.execute(
            """
            CREATE (:CountingConsolidationWatermark {
                group_id: 'ns1', owner: 'run-1', incarnation: '1', epoch: 1
            })
            CREATE (:TypedAssertion {
                assertion_id: 'a-1', namespace: 'ns1', group_id: 'ns1',
                subject_uuid: 'subj-1', attribute: 'visited', value_kind: 'count',
                value: '1', valid_at: $ts, episode_uuid: 'ep-1',
                perceiver_version: 'v1+m', operation: 'occurrence',
                claim_ordinal: 1, superseded: false, binding_pending: false,
                count_status: null, count_attempts: 0
            })
            CREATE (:TypedAssertion {
                assertion_id: 'a-2', namespace: 'ns1', group_id: 'ns1',
                subject_uuid: 'subj-1', attribute: 'visited', value_kind: 'count',
                value: '1', valid_at: $ts, episode_uuid: 'ep-2',
                perceiver_version: 'v1+m', operation: 'occurrence',
                claim_ordinal: 1, superseded: false, binding_pending: false,
                count_status: 'uncertain', count_attempts: 1,
                count_decided_at: $ts, count_run_id: 'prev-run'
            })
            """,
            {"ts": old_ts},
        )
        pending_ns = cdr.pending_decision_namespaces(
            perceiver_version="v1+m", max_attempts=3, cooldown_s=60, limit=10
        )
        assert "ns1" in pending_ns

        redec = cdr.redecide_occurrences(
            "ns1",
            perceiver_version="v1+m",
            exclude_run_id="run-1",
            max_attempts=3,
            limit=10,
            cooldown_s=60,
        )
        assert [r["assertion_id"] for r in redec] == ["a-2"]

        res = cdr.record_count_decisions(
            "ns1",
            perceiver_version="v1+m",
            run_id="run-1",
            incarnation=1,
            epoch=1,
            decisions=[
                {
                    "assertion_id": "a-1",
                    "status": "counted",
                    "family": "fam-1",
                    "vote": "yes",
                    "reason": "distinct",
                    "subject_uuid": "subj-1",
                }
            ],
            swaps=[],
        )
        assert res["fence_ok"] is True
        assert res["written"] == 1
        assert res["swapped"] == 0

        # 3. retire_judge.nominate
        old_created = encode_instant(datetime.now(UTC) - timedelta(days=120))
        repo.execute(
            """
            CREATE (:Entity {
                uuid: 'ent-idle-1', namespace: 'ns1', group_id: 'ns1',
                name: 'Old Note', summary: 'Stale note', content: 'Stale note',
                created_at: $ts, last_accessed: $ts, edge_count: 0,
                scope: 'PERSISTENT', user_flagged: false
            })
            """,
            {"ts": old_created},
        )
        nominated = nominate(repo.execute, "ns1", idle_days=90, max_edge_count=3, limit=10)
        assert any(c["uuid"] == "ent-idle-1" for c in nominated)
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_owed_rebuild_listing(tmp_path):
    """Listed while the rebuild list holds a subject, least recently claimed first."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_backend.turn_evidence import FalkorTurnEvidenceRepository

    repo = FalkorLiteRepository(tmp_path / "owed.rdb")
    try:
        evidence = FalkorTurnEvidenceRepository(repo)
        repo.execute(
            """
            CREATE (:CountingConsolidationWatermark {
                group_id: 'a-late', rebuild_subjects: ['s1'],
                last_claim_attempt_at: '2026-12-02T00:00:00.000000Z'}),
            (:CountingConsolidationWatermark {
                group_id: 'b-early', rebuild_subjects: ['s1', 's2'],
                last_claim_attempt_at: '2026-12-01T00:00:00.000000Z'}),
            (:CountingConsolidationWatermark {group_id: 'c-empty', rebuild_subjects: []}),
            (:CountingConsolidationWatermark {group_id: 'd-blank', rebuild_subjects: ['']}),
            (:CountingConsolidationWatermark {group_id: 'e-none'})
            """
        )
        assert evidence.list_counting_owed_namespaces(limit=10) == ["b-early", "a-late"]
        assert evidence.list_counting_owed_namespaces(limit=1) == ["b-early"]
        claim = evidence.claim_counting_namespace(
            "b-early", run_id="r", lease_seconds=60, now="2026-12-03T00:00:00+00:00")
        evidence.release_counting_claim(
            "b-early", run_id="r", incarnation=claim["incarnation"],
            rebuilt_subjects=claim["rebuild_subjects"])
        assert evidence.list_counting_owed_namespaces(limit=10) == ["a-late"]
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_phase3_turn_evidence_receipts_and_build_report(tmp_path):
    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
    from menhir.infrastructure.graph_backend import build_graph_backend

    repo = FalkorLiteRepository(tmp_path / "phase3_b2.rdb")
    backend = build_graph_backend(repo)
    try:
        # 1. FalkorTurnEvidenceRepository
        te = backend.turn_evidence()
        rec = te.record_turn_evidence(
            text="I have 42 Pokemon booster boxes.",
            role="user",
            namespace="ns1",
            source_kind="test",
            session_id="sess-1",
        )
        assert rec["created"] is True
        assert rec["turn_id"]

        loaded = te.load_user_evidence("ns1", limit=10)
        assert len(loaded) == 1 and loaded[0]["uuid"] == rec["turn_id"]

        now_iso = encode_instant(datetime.now(UTC))
        claim = te.claim_counting_namespace("ns1", run_id="run-1", lease_seconds=60, now=now_iso)
        assert claim is not None and claim["epoch"] == 1
        assert te.renew_counting_claim(
            "ns1",
            run_id="run-1",
            incarnation=claim["incarnation"],
            epoch=claim["epoch"],
            lease_seconds=120,
            now=now_iso,
        ) is True
        te.advance_counting_cursor(
            "ns1",
            cursor_at=rec["recorded_at"],
            cursor_uuid=rec["turn_id"],
            perceiver_version="v1+m",
            at=now_iso,
            run_id="run-1",
            incarnation=claim["incarnation"],
            epoch=claim["epoch"],
        )
        te.release_counting_claim(
            "ns1", run_id="run-1", incarnation=claim["incarnation"], rebuilt_subjects=[]
        )
        te.mark_counting_flag_state("ns1", enabled=True, at=now_iso, match=False)
        targets = te.counting_flag_sweep_targets(enabled=False, namespaces=["ns1"], limit=10)
        assert targets == ["ns1"]

        # 2. FalkorBackend.read_snapshot_receipts
        repo.execute(
            """
            CREATE (:Episodic {
                uuid: 'q-ep-1', namespace: 'ns1', group_id: 'ns1',
                source: 'user', processing_state: 'READY',
                content: 'hello', ingest_source_capture_version: 1,
                content_embedding: [0.1, 0.2],
                content_embedding_model: 'text-embedding-3-small',
                ingest_embedding_input_version: 1
            })
            """
        )
        inv, cov = backend.read_snapshot_receipts(
            ["ns1"],
            max_embedding_failures=3,
            embedding_model="text-embedding-3-small",
        )
        assert inv.by_namespace["ns1"] is not None
        assert inv.by_namespace["ns1"].queue_episodes == 1
        assert cov is not None

        # 3. FalkorBuildReportQueries
        br = backend.build_reports()
        counts = br.namespace_build_counts("ns1", submitted_epoch_millis=[])
        assert counts["state"]["ready"] == 1
        assert counts["integrity"]["assertions_unfounded"] == 0

        # 4. purge_namespace
        purged = te.purge_namespace("ns1")
        assert purged == 1
        assert te.count_namespace("ns1") == 0
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_phase3_consolidation_and_projection_lifecycle(tmp_path):
    from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
    from menhir.infrastructure.graph_backend import build_graph_backend

    repo = FalkorLiteRepository(tmp_path / "phase3_b3.rdb")
    backend = build_graph_backend(repo)
    try:
        # 1. FalkorConsolidationRepository
        cons = backend.consolidation()
        old_ts = encode_instant(datetime.now(UTC) - timedelta(days=60))
        repo.execute(
            """
            CREATE (a:Entity {
                uuid: 'e-1', namespace: 'ns1', group_id: 'ns1', name: 'A',
                content: 'Alpha details', summary: 'Alpha', scope: 'PERSISTENT',
                freshness: 'ACTIVE', created_at: $ts, last_accessed: $ts,
                edge_count: 1, sharpness: 0.2, user_flagged: false
            })
            CREATE (b:Entity {
                uuid: 'e-2', namespace: 'ns1', group_id: 'ns1', name: 'B',
                content: 'Beta details', summary: 'Beta', scope: 'PERSISTENT',
                freshness: 'ACTIVE', created_at: $ts, last_accessed: $ts,
                edge_count: 1, sharpness: 0.5, user_flagged: false
            })
            CREATE (s:Entity {
                uuid: 's-1', namespace: 'ns1', group_id: 'ns1', name: 'Sess',
                content: 'Session note', scope: 'SESSION',
                freshness: 'ACTIVE', created_at: $ts, session_id: 'sess-1',
                user_flagged: false
            })
            CREATE (a)-[:RELATES_TO {uuid: 'edge-1', weight: 1.0}]->(b)
            """,
            {"ts": old_ts},
        )

        assert cons.increment_edge_weight("edge-1") is True
        cands = cons.fetch_decay_candidates("ACTIVE", min_days_since_accessed=30, max_edge_count=5)
        assert any(c["uuid"] == "e-1" for c in cands)
        assert cons.mark_decay_candidates_selected(["e-1"]) == 1
        assert cons.compress_node(
            "e-1", "Compressed Alpha", read_content="Alpha details", min_days_since_accessed=30, read_epoch=0
        ) is True
        state = cons.fetch_rehydration_state("e-1")
        assert state["original_content"] == "Alpha details"
        assert cons.complete_rehydration(
            "e-1", "Restored Alpha", read_summary="Compressed Alpha", read_base="Alpha details", read_epoch=0
        ) is True

        sess_rows = cons.fetch_session_entities(session_id="sess-1", max_age_hours=1)
        assert [r["uuid"] for r in sess_rows] == ["s-1"]
        assert cons.set_demote_ttl(["s-1"], ttl_days=7) == ["s-1"]
        assert cons.promote_to_persistent(["s-1"]) == ["s-1"]

        gid, updated = cons.set_conflict("e-1", "e-2", "cg-1", initial_status="unresolved")
        assert gid == "cg-1" and updated == 2
        groups = cons.list_conflict_groups(status="unresolved", namespace="ns1")
        assert len(groups) == 1 and groups[0]["group_id"] == "cg-1"
        res = cons.resolve_conflict_group("cg-1", "keep_both", namespace="ns1")
        assert res["resolved"] == 2

        # 2. FalkorProjectionLifecycleRepository
        proj = backend.projection_lifecycle()
        proj.activate()
        defn = ProjectionDefinition(
            definition_id="def-1",
            version=1,
            input_assertion_types=frozenset({"scalar"}),
            output_view_kind="scalar_state",
            assertion_id_resolver=lambda a: str(a),
            assertion_type_resolver=lambda a: "scalar",
            target_resolver=lambda a: (),
            fold=lambda target, rows, as_of: None,
        )
        pub = proj.publish_definition(defn, semantic_hash="hash-v1")
        assert pub.changed is True

        target = ProjectionTarget(subject_id="subj-1", key=("k1",), namespace="ns1")
        tokens = proj.dirty_targets(defn, [target], reason="unit_test")
        assert len(tokens) == 1
        pending = proj.pending(definition_id="def-1", definition_version=1, limit=10)
        assert len(pending) == 1

        cert = proj.commit(
            pending[0],
            derivation_id="deriv-1",
            materialize=lambda tx, tok: "proj-hash-1",
        )
        assert cert.projection_hash == "proj-hash-1"

        fresh = proj.assess_freshness(
            definition_id="def-1",
            target=target,
            current_projection_hash="proj-hash-1",
        )
        assert fresh.state == "fresh"

        # 3. Staged-write atomicity: a materializer callback that stages a write and then
        # raises must dispatch nothing to FalkorDB, leaving zero partial writes.
        target2 = ProjectionTarget(subject_id="subj-2", key=("k2",), namespace="ns1")
        tokens2 = proj.dirty_targets(defn, [target2], reason="atomicity_test")
        assert len(tokens2) == 1

        def _mutating_then_failing(tx: object, tok: object) -> str:
            tx.execute("CREATE (p:PartialProjectionWrite {id: 'should-never-exist'})")  # type: ignore[attr-defined]
            raise RuntimeError("boom after partial write")

        with pytest.raises(RuntimeError, match="boom after partial write"):
            proj.commit(
                tokens2[0],
                derivation_id="deriv-bad",
                materialize=_mutating_then_failing,
            )
        partial = repo.execute(
            "MATCH (p:PartialProjectionWrite {id: 'should-never-exist'}) RETURN count(p) AS c"
        )
        assert partial[0]["c"] == 0
        still_pending = proj.pending(definition_id="def-1", definition_version=1, limit=10)
        assert any(t.work_key == tokens2[0].work_key for t in still_pending)

        # 4. Read-only query with write keyword inside a string literal must succeed in commit()
        def _readonly_literal(tx: object, tok: object) -> str:
            res = tx.execute("RETURN 'set' AS value")  # type: ignore[attr-defined]
            assert res == [{"value": "set"}]
            return "proj-hash-ro-2"

        cert2 = proj.commit(
            tokens2[0],
            derivation_id="deriv-ro-2",
            materialize=_readonly_literal,
        )
        assert cert2.projection_hash == "proj-hash-ro-2"

        # 5. reconcile_all_targets + retained-work migrate/retire + retry after refusal
        target3 = ProjectionTarget(subject_id="subj-3", key=("k3",), namespace="ns1")
        reconciled = proj.reconcile_all_targets(defn, [target, target3], reason="reconcile_v1")
        by_subj = {t.target.subject_id: t for t in reconciled}
        assert by_subj["subj-3"].target_present is True
        assert by_subj["subj-2"].target_present is False

        # Publish v2 while subj-3 and subj-2 are still pending -> both are retained for review
        defn_v2 = ProjectionDefinition(
            definition_id="def-1",
            version=2,
            input_assertion_types=frozenset({"scalar"}),
            output_view_kind="scalar_state",
            assertion_id_resolver=lambda a: str(a),
            assertion_type_resolver=lambda a: "scalar",
            target_resolver=lambda a: (),
            fold=lambda target, rows, as_of: None,
        )
        pub2 = proj.publish_definition(defn_v2, semantic_hash="hash-v2")
        assert pub2.changed is True

        # Refused migration (wrong generation) must NOT consume the retained-work marker
        from menhir.domain.projection_lifecycle import ProjectionWorkToken, StaleProjectionWorkError

        wrong_gen_tok = ProjectionWorkToken(
            work_key=by_subj["subj-3"].work_key,
            definition_id="def-1",
            definition_version=1,
            target=target3,
            generation=by_subj["subj-3"].generation + 99,
            target_present=True,
            reason="wrong",
        )
        with pytest.raises(StaleProjectionWorkError):
            proj.migrate_retained_work(defn_v2, wrong_gen_tok, reason="should_fail")

        # Subsequent valid migration & retirement succeed atomically
        migrated = proj.migrate_retained_work(defn_v2, by_subj["subj-3"], reason="migrate_to_v2")
        assert migrated.definition_version == 2 and migrated.target_present is True
        retired = proj.retire_retained_work(defn_v2, by_subj["subj-2"], reason="retire_in_v2")
        assert retired.definition_version == 2 and retired.target_present is False
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_tier3_adapter_evidence_counting_and_decay_sweep(tmp_path) -> None:
    """Exercise TurnEvidence discovery, CountDecision routing, and Consolidation sync_edge_counts via MemoryGraphAdapter."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    repo = FalkorLiteRepository(tmp_path / "phase3_adapter.rdb")
    try:
        adapter = MemoryGraphAdapter(neo4j=repo)

        # 1. TurnEvidence discovery/batch/stats + validation + CountingFenceLost
        from menhir.infrastructure.turn_evidence_repository import CountingFenceLost

        with pytest.raises(ValueError):
            adapter.record_turn_evidence(text="bad role", role="unsupported", namespace="ns1")
        with pytest.raises(ValueError):
            adapter.record_turn_evidence(
                text="bad date", role="user", occurred_at="not-a-date", namespace="ns1"
            )
        with pytest.raises(CountingFenceLost):
            adapter._turn_evidence.advance_counting_cursor(
                "ns1",
                cursor_at="2026-12-01T00:00:00+00:00",
                cursor_uuid="t1",
                perceiver_version="1.0.0",
                at="2026-12-01T00:00:00+00:00",
                run_id="no-owner",
                incarnation="inc-0",
                epoch=99,
            )

        rec = adapter.record_turn_evidence(
            text="I ran 3 marathons in 2025",
            role="user",
            declarant="user",
            session_id="sess-ev-1",
            namespace="ns1",
            source_kind="claude-hook",
        )
        assert adapter.evidence_exists() is True
        assert "ns1" in adapter.list_dirty_namespaces()
        assert adapter.fetch_turn_evidence(rec["turn_id"]) is not None
        assert "ns1" in adapter.list_scalar_dirty_namespaces(perceiver_version="1.0.0")
        batch = adapter.load_next_scalar_batch("ns1", perceiver_version="1.0.0", limit=10)
        assert any(r["uuid"] == rec["turn_id"] for r in batch)
        stats = adapter.turn_evidence_stats()
        assert stats["total_turns"] >= 1

        # 2. CountDecision through MemoryGraphAdapter (proves GraphBackend routing, not Neo4j repo)
        repo.execute(
            """
            CREATE (a1:TypedAssertion {
                assertion_id: 'cd-1', subject_uuid: 'subj-cd', namespace: 'ns1', group_id: 'ns1',
                operation: 'occurrence', claim_ordinal: 1, perceiver_version: '1.0.0+m',
                value_kind: 'event', count_family: 'marathon', count_object: 'race',
                attribute: 'marathons', valid_at: '2026-12-01T00:00:00+00:00',
                count_status: 'counted',
                count_key_embedding: [1.0, 0.0], count_key_embed_version: 'emb-v1'
            }),
            (a2:TypedAssertion {
                assertion_id: 'cd-2', subject_uuid: 'subj-cd', namespace: 'ns1', group_id: 'ns1',
                operation: 'occurrence', claim_ordinal: 1, perceiver_version: '1.0.0+m',
                value_kind: 'event', count_family: 'marathon', count_object: 'race',
                attribute: 'marathons', valid_at: '2026-12-02T00:00:00+00:00'
            })
            """
        )
        counted = adapter.counted_occurrences_for_subjects("ns1", ["subj-cd"], limit=10)
        assert [r["assertion_id"] for r in counted] == ["cd-1"]
        undecided = adapter.undecided_count_occurrences("ns1", perceiver_version="1.0.0+m", limit=10)
        assert [r["assertion_id"] for r in undecided] == ["cd-2"]
        related = adapter.related_counted_occurrences(
            "ns1",
            [{"id": "cd-2", "subject_uuid": "subj-cd", "value_kind": "event", "needles": ["marathon"]}],
            limit=10,
        )
        assert len(related) == 1 and related[0]["assertion_id"] == "cd-1"
        cos = adapter.cosine_related_counted(
            "ns1",
            [{"id": "cd-2", "subject_uuid": "subj-cd", "value_kind": "event", "vector": [0.6, 0.8]}],
            embed_version="emb-v1",
            min_cosine=0.75,
            per_probe=5,
        )
        # Neo4j vector.similarity.cosine([1,0], [0.6,0.8]) = (1 + 0.6) / 2 = 0.8 -> passes 0.75
        assert len(cos) == 1 and cos[0]["assertion_id"] == "cd-1"
        assert abs(cos[0]["cosine"] - 0.8) < 1e-6
        cos_strict = adapter.cosine_related_counted(
            "ns1",
            [{"id": "cd-2", "subject_uuid": "subj-cd", "value_kind": "event", "vector": [0.6, 0.8]}],
            embed_version="emb-v1",
            min_cosine=0.85,
            per_probe=5,
        )
        assert cos_strict == []

        # 3. Consolidation sync_edge_counts + freshness + persistent edges via MemoryGraphAdapter
        repo.execute(
            """
            CREATE (e1:Entity {uuid: 'dec-1', name: 'Node 1', scope: 'PERSISTENT', freshness: 'ACTIVE', namespace: 'ns1'}),
                   (e2:Entity {uuid: 'dec-2', name: 'Node 2', scope: 'PERSISTENT', freshness: 'ACTIVE', namespace: 'ns1'}),
                   (e1)-[:RELATES_TO {uuid: 'rel-dec-1', fact: 'old fact'}]->(e2)
            """
        )
        synced = adapter.sync_edge_counts()
        assert synced >= 2
        freshness = adapter.fetch_node_freshness(["dec-1", "dec-2"])
        assert freshness["dec-1"] == "ACTIVE"
        assert adapter.count_persistent_edges("dec-1") == 1
        assert adapter.update_edge_facts([{"uuid": "rel-dec-1", "fact": "new fact", "fact_source": "test"}]) == 1
    finally:
        repo.close()


def _falkor_conflict_group(repo, tag: str, specs: dict[str, dict]) -> tuple[str, str, dict[str, str]]:
    """Create one conflict group of :Entity members; returns (namespace, group_id, uuids)."""
    ns = f"falkor-conflict-{tag}"
    gid = f"g-{tag}"
    ids = {name: f"{name}-{tag}" for name in specs}
    for name, props in specs.items():
        repo.execute(
            """
            CREATE (:Entity {uuid: $uuid, name: $uuid, namespace: $ns, group_id: $ns,
                             scope: 'PERSISTENT', freshness: 'ACTIVE',
                             conflict_group_id: $gid, conflict_status: 'unresolved',
                             conflict_created_at: '2026-12-01T00:00:00+00:00',
                             created_at: '2026-12-01T00:00:00+00:00'})
            """,
            {"uuid": ids[name], "ns": ns, "gid": gid},
        )
        for key, value in props.items():
            repo.execute(
                f"MATCH (n:Entity {{uuid: $u}}) SET n.{key} = $v",
                {"u": ids[name], "v": value},
            )
    return ns, gid, ids


def _falkor_conflict_props(repo, node_uuid: str) -> dict:
    rows = repo.execute(
        "MATCH (n:Entity {uuid: $u}) RETURN properties(n) AS p", {"u": node_uuid}
    )
    return dict(rows[0]["p"])


def _falkor_hide_member(repo, node_uuid: str, hidden: str) -> None:
    """Hide one member from the conflict lifecycle: retired bit or erasure marker."""
    if hidden == "retired":
        repo.execute(
            "MATCH (n:Entity {uuid: $u}) SET n.memory_retired = true", {"u": node_uuid}
        )
        return
    repo.execute(
        "CREATE (:ErasureMarker {subject_uuid: $u, namespace_key: $ns, op_id: $op})",
        {"u": node_uuid, "ns": f"falkor-conflict-{node_uuid}", "op": f"op-{node_uuid}"},
    )


def _falkor_protect_with_live_fact_view(repo, node_uuid: str, namespace: str) -> None:
    """A live FACT View in the member's own namespace, so the group cleanup removes it."""
    view = f"view-{node_uuid}"
    repo.execute(
        """
        CREATE (v:Entity {uuid: $v, name: $v, namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                          freshness: 'ACTIVE', is_view: true, view_class: 'FACT',
                          view_audience: 'RECALL', view_current: true,
                          created_at: '2026-12-01T00:00:00+00:00'})
        WITH v
        MATCH (c:Entity {uuid: $u})
        CREATE (c)-[:MENTIONS]->(v)
        """,
        {"v": view, "ns": namespace, "u": node_uuid},
    )


@pytest.mark.online
@pytest.mark.parametrize("hidden", ["retired", "erased"])
def test_falkor_conflict_removal_ignores_a_hidden_member(tmp_path, hidden) -> None:
    """A retired or erasure-marked member is not counted, so the reviewed pair is removed."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_backend.consolidation import FalkorConsolidationRepository

    repo = FalkorLiteRepository(tmp_path / f"conflict_removal_{hidden}.rdb")
    try:
        ns, gid, ids = _falkor_conflict_group(
            repo,
            f"rm-{hidden}",
            {
                "a": {"conflict_status": "pending_llm_review"},
                "b": {"conflict_status": "pending_llm_review"},
                "c": {"conflict_status": "pending_llm_review"},
            },
        )
        _falkor_hide_member(repo, ids["c"], hidden)
        before = _falkor_conflict_props(repo, ids["c"])

        out = FalkorConsolidationRepository(repo).remove_conflict_member(
            gid,
            ids["a"],
            from_status="pending_llm_review",
            namespace=ns,
            reviewed_uuids=[ids["b"]],
        )

        assert out["removed"] is True and out["dissolved"] is True
        assert ids["c"] not in out["remaining_uuids"]
        assert _falkor_conflict_props(repo, ids["a"]).get("conflict_group_id") is None
        assert _falkor_conflict_props(repo, ids["b"]).get("conflict_group_id") is None
        assert _falkor_conflict_props(repo, ids["a"])["conflict_status"] == "false_positive"
        assert _falkor_conflict_props(repo, ids["b"])["conflict_status"] == "false_positive"
        assert _falkor_conflict_props(repo, ids["c"]) == before
    finally:
        repo.close()


@pytest.mark.online
@pytest.mark.parametrize("hidden", ["retired", "erased"])
def test_falkor_conflict_ageing_ignores_a_hidden_pending_member(tmp_path, hidden) -> None:
    """A pending retired or erasure-marked member is not counted, so the confirmed pair ages out."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_backend.consolidation import FalkorConsolidationRepository

    repo = FalkorLiteRepository(tmp_path / f"conflict_ageing_{hidden}.rdb")
    try:
        _ns, gid, ids = _falkor_conflict_group(
            repo,
            f"age-{hidden}",
            {
                "a": {"conflict_status": "unresolved"},
                "b": {"conflict_status": "unresolved"},
                "c": {"conflict_status": "pending_llm_review"},
            },
        )
        _falkor_hide_member(repo, ids["c"], hidden)
        before = _falkor_conflict_props(repo, ids["c"])

        resolved = FalkorConsolidationRepository(repo).auto_resolve_settled_conflict_group(gid)

        assert sorted(resolved) == sorted([ids["a"], ids["b"]])
        assert _falkor_conflict_props(repo, ids["a"])["conflict_status"] == "auto-resolved"
        assert _falkor_conflict_props(repo, ids["b"])["conflict_status"] == "auto-resolved"
        assert _falkor_conflict_props(repo, ids["c"]) == before
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_conflict_a_view_protected_member_is_still_counted(tmp_path) -> None:
    """A live FACT View protects a member from automatic lifecycle writes, but it is still
    counted: an unreviewed one refuses the removal and a pending one blocks the ageing out."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_backend.consolidation import FalkorConsolidationRepository

    repo = FalkorLiteRepository(tmp_path / "conflict_protected.rdb")
    try:
        ns, gid, ids = _falkor_conflict_group(
            repo,
            "prot",
            {
                "a": {"conflict_status": "pending_llm_review"},
                "b": {"conflict_status": "pending_llm_review"},
                "c": {"conflict_status": "pending_llm_review"},
            },
        )
        _falkor_protect_with_live_fact_view(repo, ids["c"], ns)
        consolidation = FalkorConsolidationRepository(repo)

        out = consolidation.remove_conflict_member(
            gid,
            ids["a"],
            from_status="pending_llm_review",
            namespace=ns,
            reviewed_uuids=[ids["b"]],
        )

        assert out["removed"] is False
        assert out["reason"] == "unreviewed_members"
        assert out["unreviewed_uuids"] == [ids["c"]]
        repo.execute(
            "MATCH (n:Entity {uuid: $u}) SET n.conflict_status = 'unresolved'", {"u": ids["a"]}
        )
        repo.execute(
            "MATCH (n:Entity {uuid: $u}) SET n.conflict_status = 'unresolved'", {"u": ids["b"]}
        )
        assert consolidation.auto_resolve_settled_conflict_group(gid) == []
        assert _falkor_conflict_props(repo, ids["c"])["conflict_status"] == "pending_llm_review"
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_conflict_removal_dissolves_when_every_other_member_is_retired(tmp_path) -> None:
    """With every other member retired, the removal counts none of them and dissolves the group."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_backend.consolidation import FalkorConsolidationRepository

    repo = FalkorLiteRepository(tmp_path / "conflict_all_retired.rdb")
    try:
        ns, gid, ids = _falkor_conflict_group(
            repo,
            "allret",
            {
                "a": {"conflict_status": "pending_llm_review"},
                "b": {"conflict_status": "pending_llm_review"},
                "c": {"conflict_status": "pending_llm_review"},
            },
        )
        _falkor_hide_member(repo, ids["b"], "retired")
        _falkor_hide_member(repo, ids["c"], "retired")

        out = FalkorConsolidationRepository(repo).remove_conflict_member(
            gid,
            ids["a"],
            from_status="pending_llm_review",
            namespace=ns,
            reviewed_uuids=[],
        )

        assert out["removed"] is True and out["dissolved"] is True
        assert out["remaining_uuids"] == []
        assert _falkor_conflict_props(repo, ids["a"]).get("conflict_group_id") is None
        assert _falkor_conflict_props(repo, ids["a"])["conflict_status"] == "false_positive"
    finally:
        repo.close()
