"""Live FalkorDBLite tests for self-contained Phase 2 FalkorBackend OOP repositories."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest


@pytest.mark.online
def test_falkor_phase2_todo_artifacts_anchoring_and_watermarks(tmp_path):
    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
    from menhir.infrastructure.graph_backend import build_graph_backend

    repo = FalkorLiteRepository(tmp_path / "phase2.rdb")
    backend = build_graph_backend(repo)
    assert backend.name == "falkor"
    try:
        # 1. FalkorTodoRepository
        todos = backend.todos()
        t1 = todos.create_todo(
            content="Ship FalkorDBLite parity",
            priority="high",
            due_date="2026-12-31",
            namespace="ns1",
        )
        t2 = todos.create_todo(content="Old stale todo", priority="low", namespace="ns1")
        old_ts = encode_instant(datetime.now(UTC) - timedelta(days=45))
        repo.execute(
            "MATCH (n:Todo {uuid: $u}) SET n.created_at = $old",
            {"u": t2["uuid"], "old": old_ts},
        )
        listed = todos.list_todos(status="open", namespace="ns1")
        by_id = {r["uuid"]: r for r in listed}
        assert t1["uuid"] in by_id and by_id[t1["uuid"]]["stale"] is False
        assert t2["uuid"] in by_id and by_id[t2["uuid"]]["stale"] is True
        assert by_id[t2["uuid"]]["age_days"] >= 44

        fetched = todos.get_todo(t1["uuid"], namespace="ns1")
        assert fetched is not None and fetched["uuid"] == t1["uuid"]

        stale_res = todos.close_stale_todos(older_than_days=30, dry_run=False, namespace="ns1")
        assert stale_res["closed_count"] == 1
        assert todos.close_todo(t1["uuid"]) is True

        # 2. FalkorArtifactRepository
        arts = backend.artifacts()
        a1 = arts.create_artifact(
            artifact_id="art-1",
            artifact_type="decision",
            summary="Use FalkorDBLite",
            body="Details",
            status="candidate",
            source="agent",
            evidence=[{"kind": "log", "ref": "src/falkor.py", "note": "verified"}],
        )
        assert a1["status"] == "candidate"
        assert arts.promote_artifact("art-1") is True
        arts.create_artifact(
            artifact_id="art-2",
            artifact_type="decision",
            summary="Use FalkorDBLite v2",
            body="Updated",
            status="candidate",
            source="user",
            evidence=[{"kind": "log", "ref": "src/falkor.py", "note": "confirmed"}],
        )
        assert arts.promote_artifact("art-2") is True
        assert arts.supersede_artifact("art-1", "art-2") is True

        # 3. FalkorWorkArtifactRepository
        wa = backend.work_artifacts()
        schema_res = wa.activate_artifact_reconciliation_schema()
        assert schema_res["ready"] is True
        repo.execute(
            "CREATE (:ArtifactSource {locator_repository: 'menhir', medium: 'markdown', locator_path: 'README.md'})"
        )
        assert wa.backfill_source_uuids() == 1
        assert wa.backfill_current_locator_keys() == 1
        preflight = wa.artifact_reconciliation_preflight()
        assert preflight["sources"] == 1
        assert preflight["missing_source_uuids"] == 0

        # 4. FalkorPersonalMemoryRepository
        pm = backend.personal_memory()
        pm.mark_consolidated("ns1", at=encode_instant(datetime.now(UTC)))
        wm = repo.execute(
            "MATCH (w:ConsolidationWatermark {group_id: 'ns1'}) RETURN w.last_run_at AS at"
        )
        assert len(wm) == 1 and wm[0]["at"] is not None

        # 5. Structural anchoring via FalkorBackend
        repo.execute(
            """
            CREATE (:Entity {uuid: 'file-1', name: 'falkor.py', structure_role: 'file',
                             structure_project: 'menhir', structure_path: 'src/menhir/falkor.py'})
            CREATE (:Entity {uuid: 'sem-1', name: 'FalkorNote', group_id: 'ns1'})
            """
        )
        resolved = backend.resolve_structural_entities("menhir", ["falkor.py"])
        assert resolved == [{"uuid": "file-1", "project": "menhir", "path": "src/menhir/falkor.py"}]
        assert backend.create_anchor_edges("sem-1", ["file-1"]) == 1
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_phase2_candidates_verifiers_reversion_and_maintenance(tmp_path):
    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
    from menhir.infrastructure.graph_backend import build_graph_backend

    repo = FalkorLiteRepository(tmp_path / "phase2_b2.rdb")
    backend = build_graph_backend(repo)
    try:
        # 1. FalkorCandidateRepository
        cands = backend.candidates()
        c1 = cands.create_candidate(
            source="reflection",
            cluster_id="cluster-1",
            content="User prefers FalkorDBLite for local tests",
            label="FalkorDBLite pref",
            namespace="ns1",
        )
        assert c1["scope"] == "CANDIDATE"
        assert cands.promote_candidate(c1["uuid"], namespace="ns1", name_embedding=[0.1, 0.2]) is True

        # 2. FalkorVerifierRepository
        verifiers = backend.verifiers()
        now_iso = encode_instant(datetime.now(UTC))
        repo.execute(
            """
            CREATE (:Entity {uuid: 'reg-1', name: 'count', namespace: 'ns1', group_id: 'ns1'})
            CREATE (:Entity {uuid: 'belief-1', name: 'belief', namespace: 'ns1', group_id: 'ns1'})
            """
        )
        v_uuid = verifiers.upsert_verifier(
            kind="shell",
            params={"cmd": "echo 1"},
            register_subject="proj",
            register_counter="tests",
            namespace="ns1",
        )
        assert v_uuid
        assert verifiers.link_reference(belief_uuid="belief-1", register_uuid="reg-1") is True
        assert verifiers.ensure_verified_edge(register_uuid="reg-1", verifier_uuid=v_uuid) is True
        verifiers.stamp_verifier(verifier_uuid=v_uuid, value=42.0, display="42", at=now_iso)
        verifiers.stamp_probe(verifier_uuid=v_uuid, status="pending", at=now_iso)
        assert (
            verifiers.flag_referencing_beliefs(
                verifier_uuid=v_uuid, new_value=43.0, display="43", at=now_iso
            )
            == 1
        )

        # 3. FalkorReversionRepository
        rev = backend.reversion()
        repo.execute(
            """
            CREATE (h:TypedAssertionHead {source_key: 'sk-1', namespace: 'ns1'})
            CREATE (a:TypedAssertion {
                assertion_id: 'ta-1',
                episode_uuid: 'turn-1',
                subject_uuid: 'subj-1',
                namespace: 'ns1',
                group_id: 'ns1',
                perceiver_version: 'v1',
                perceiver_rank: 1,
                span_start: 0,
                span_end: 5
            })
            CREATE (h)-[:CURRENT]->(a)
            """
        )
        spans = rev.scalar_current_version_spans("ns1", ["turn-1"], perceiver_version="v1")
        assert len(spans) == 1 and spans[0]["assertion_id"] == "ta-1"
        ret_res = rev.retire_scalar_prior_version(
            "ns1", ["turn-1"], perceiver_rank=2, perceiver_version="v2"
        )
        assert ret_res["retired"] == 1
        assert ret_res["subjects"] == ["subj-1"]

        # 4. FalkorEpisodeMaintenanceRepository
        maint = backend.episode_maintenance()
        old_iso = encode_instant(datetime.now(UTC) - timedelta(days=30))
        repo.execute(
            """
            CREATE (:Episodic {
                uuid: 'ep-zero',
                scope: 'SESSION',
                content: 'non-empty',
                processing_state: 'READY',
                enriched_nodes_touched: 0,
                enriched_edges_touched: 0,
                created_at: $now
            })
            CREATE (:Episodic {
                uuid: 'ep-orphan',
                scope: 'SESSION',
                content: '',
                processing_state: 'READY',
                policy_empty_reason: 'empty',
                user_flagged: false,
                created_at: $old
            })
            """,
            {"now": now_iso, "old": old_iso},
        )
        assert maint.reset_zero_extraction_episodes() == 1
        assert maint.fetch_orphan_episode_uuids() == ["ep-orphan"]
        assert maint.cleanup_orphan_episodes(dry_run=True) == 1
        assert maint.cleanup_orphan_episodes(dry_run=False) == 1
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_phase2_typed_repairs_view_repairs_and_project_identity(tmp_path):
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.graph_backend import build_graph_backend

    repo = FalkorLiteRepository(tmp_path / "phase2_b3.rdb")
    backend = build_graph_backend(repo)
    try:
        # 1. FalkorTypedAssertionRepairRepository
        ta_repo = backend.typed_assertion_repairs()
        repo.execute(
            """
            CREATE (:TypedAssertion {
                assertion_id: 'ta-orphan',
                subject_uuid: 'missing-subj',
                namespace: 'ns1',
                superseded: false,
                binding_pending: false
            })
            CREATE (:Entity {uuid: 'live-subj', name: 'Live'})
            CREATE (:TypedAssertion {
                assertion_id: 'ta-live',
                subject_uuid: 'live-subj',
                namespace: 'ns1',
                superseded: false,
                binding_pending: false
            })
            """
        )
        assert ta_repo.orphaned_subject_uuids() == ["missing-subj"]
        assert ta_repo.orphaned_assertions(namespaces=["ns1"]) == [
            {"subject_uuid": "missing-subj", "namespace": "ns1"}
        ]

        # 2. FalkorViewProjectionRepairRepository
        vpr = backend.view_projection_repairs()
        subjects = vpr.list_scalar_rebuild_subjects(["ns1"])
        assert {"namespace": "ns1", "subject_uuid": "live-subj"} in subjects
        created = vpr.produce_scalar_rebuild_receipts(
            operation_id="op-vpr-1",
            targets=[{"kind": "scalar_state", "namespace": "ns1", "subject_uuid": "live-subj"}],
        )
        assert created == 1
        claims = vpr.claim_pending(
            owner_id="worker-1", lease_seconds=60, limit=5, operation_id="op-vpr-1"
        )
        assert len(claims) == 1
        assert vpr.fail(claims[0], "transient error") is True
        claims2 = vpr.claim_pending(
            owner_id="worker-1", lease_seconds=60, limit=5, operation_id="op-vpr-1"
        )
        assert len(claims2) == 1
        assert vpr.complete(claims2[0]) is True

        # 3. FalkorProjectIdentityBindingRepository
        pib = backend.project_identity_bindings()
        bound = pib.bind_project_identity(
            project_id="proj-1",
            root_path=str(tmp_path / "repo-a"),
            repository="Archolith/menhir",
        )
        assert bound.claim_generation == 1
    finally:
        repo.close()


@pytest.mark.online
def test_falkor_tier2_adapter_full_crud_parity(tmp_path) -> None:
    from menhir.domain.work_artifact import ArtifactSourceSpec
    """Exercise Tier 2 methods through MemoryGraphAdapter (todos, artifacts, work artifacts, candidates, verifiers)."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    repo = FalkorLiteRepository(tmp_path / "phase2_adapter.rdb")
    try:
        adapter = MemoryGraphAdapter(neo4j=repo)

        # Seed a PERSISTENT entity for todo resolution/reopen/links
        repo.execute(
            "CREATE (m:Entity {uuid: 'mem-1', name: 'Fix memory', scope: 'PERSISTENT', "
            "namespace: 'ns1', created_at: '2026-12-01T00:00:00+00:00'})"
        )

        # Todos through MemoryGraphAdapter
        t1 = adapter.create_todo(content="Investigate flaky cache eviction", namespace="ns1")
        t2 = adapter.create_todo(content="Replacement cache eviction todo", namespace="ns1")
        found = adapter.list_todos_matching_query("eviction", namespace="ns1")
        assert any(r["uuid"] == t1["uuid"] for r in found)

        link_res = adapter.link_memory_to_todo("mem-1", t1["uuid"], "addresses")
        assert link_res["linked"] is True
        inbound = adapter._todos.todo_inbound_links(t1["uuid"])
        assert len(inbound) == 1 and inbound[0]["relation"] == "ADDRESSES_TODO"

        resolved = adapter.resolve_todo(t1["uuid"], "mem-1")
        assert resolved["applied"] is True and resolved["status"] == "closed"
        reopened = adapter.reopen_todo(t1["uuid"], "mem-1")
        assert reopened["applied"] is True and reopened["status"] == "open"

        sup = adapter.supersede_todo(t1["uuid"], t2["uuid"])
        assert sup["applied"] is True and sup["superseded_by"] == t2["uuid"]
        lineage = adapter._todos.todo_supersession(t1["uuid"], ["ns1", "default"])
        assert t2["uuid"] in lineage["superseded_by"]
        assert adapter.delete_todo(t2["uuid"]) is True

        # Artifacts through MemoryGraphAdapter
        adapter.create_artifact(
            artifact_id="art-adapter-1",
            artifact_type="decision",
            summary="Cache eviction uses LRU policy",
            body="Detailed rationale",
            status="candidate",
            source="agent",
            anchors=["cache.py"],
            evidence=[{"kind": "git", "ref": "abc1234"}],
        )
        fetched_art = adapter.fetch_artifact("art-adapter-1")
        assert fetched_art is not None and fetched_art["artifact_id"] == "art-adapter-1"
        matched_arts = adapter.find_artifacts(tokens=["eviction"], anchors=["cache.py"])
        assert any(a["artifact_id"] == "art-adapter-1" for a in matched_arts)

        # WorkArtifact CRUD through MemoryGraphAdapter (inherited from BaseWorkArtifactRepository)
        wa = adapter._work_artifacts.create_artifact(
            artifact_type="plan",
            title="Falkor OOP Backend Plan",
            namespace="ns1",
            source=ArtifactSourceSpec(medium="file", locator={"path": "plans/falkor.md"}),
            code_refs="src/app.py:10-20",
        )
        got_wa = adapter.get_artifact(wa["artifact_uuid"], namespace="ns1")
        assert got_wa is not None and got_wa["title"] == "Falkor OOP Backend Plan"
        assert [source["locator_path"] for source in got_wa["embodiments"]] == ["plans/falkor.md"]
        assert [
            (location["path"], location["line_start"], location["line_end"])
            for location in got_wa["locations"]
        ] == [("src/app.py", 10, 20)]
        listed_wa = adapter.list_artifacts(namespace="ns1")
        assert any(a["artifact_uuid"] == wa["artifact_uuid"] for a in listed_wa)

        # Candidates through MemoryGraphAdapter
        cand = adapter.create_candidate(
            source="painscan",
            cluster_id="cl-adapter-1",
            content="Repeated timeout on batch sync",
            label="Batch timeout",
            namespace="ns1",
        )
        c_list = adapter.list_candidates(namespace="ns1")
        assert any(c["uuid"] == cand["uuid"] for c in c_list)
        c_one = adapter.fetch_candidate(cand["uuid"], namespace="ns1")
        assert c_one is not None and c_one["cluster_id"] == "cl-adapter-1"
        assert adapter.reject_candidate(cand["uuid"], namespace="ns1") is True

        # Verifiers list_verifiers
        verifiers = adapter._backend.verifiers()
        vid = verifiers.upsert_verifier(
            kind="git_count",
            params={"repo": "menhir"},
            register_subject="subj-1",
            register_counter="commits",
            namespace="ns1",
        )
        v_list = verifiers.list_verifiers()
        assert any(v["uuid"] == vid for v in v_list)

        # Todo shared-default visibility, 30-day age rule, supersedes_count, reminders, and locations
        repo.execute(
            "CREATE (:Entity {uuid: 'file-1', name: 'cache.py', structure_role: 'file', "
            "structure_project: 'menhir', structure_path: 'src/menhir/cache.py', namespace: 'ns1'})"
        )
        default_todo = adapter.create_todo(content="Shared default todo", namespace="default")
        silo_todo = adapter.create_todo(
            content="Silo ns1 todo",
            code_ref="src/menhir/cache.py",
            structure_project="menhir",
            due_date="2026-12-31",
            namespace="ns1",
        )
        assert silo_todo["reminder_uuid"] is not None
        assert len(silo_todo["locations"]) == 1
        assert len(silo_todo["linked_files"]) == 1
        assert silo_todo["linked_file_path"] == "src/menhir/cache.py"
        got_silo = adapter.get_todo(silo_todo["uuid"], namespace="ns1")
        assert got_silo is not None
        assert "inbound_links" in got_silo and "supersession" in got_silo
        assert len(got_silo["locations"]) == 1 and len(got_silo["linked_files"]) == 1
        rem_rows = repo.execute(
            "MATCH (:Todo {uuid: $u})-[:HAS_REMINDER]->(r:Entity {type: 'TEMPORAL'}) RETURN r.uuid AS u",
            {"u": silo_todo["uuid"]},
        )
        assert len(rem_rows) == 1 and rem_rows[0]["u"] == silo_todo["reminder_uuid"]

        silo_list = adapter.list_todos(status="open", namespace="ns1")
        silo_ids = {r["uuid"]: r for r in silo_list}
        assert default_todo["uuid"] in silo_ids and silo_todo["uuid"] in silo_ids
        assert silo_ids[silo_todo["uuid"]]["supersedes_count"] == 0
        assert silo_ids[silo_todo["uuid"]]["stale"] is False

        # Candidate & Artifact create_*/repeat-call `created` flag parity
        c_first = adapter.create_candidate(
            source="painscan", cluster_id="cl-idem-1", content="First", label="Idem", namespace="ns1"
        )
        c_second = adapter.create_candidate(
            source="painscan", cluster_id="cl-idem-1", content="Second", label="Idem", namespace="ns1"
        )
        assert c_first["created"] is True and c_second["created"] is False
        a_first = adapter.create_artifact(
            artifact_id="art-idem-1", artifact_type="decision", summary="First", body="B", source="agent", status="candidate"
        )
        a_second = adapter.create_artifact(
            artifact_id="art-idem-1", artifact_type="decision", summary="Second", body="B", source="agent", status="candidate"
        )
        assert a_first["created"] is True and a_second["created"] is False

        # ViewProjectionRepairClaim DTO + terminal_not_rebuildable
        from menhir.infrastructure.view_projection_repair import ViewProjectionRepairClaim

        vpr = adapter._backend.view_projection_repairs()
        vpr.produce_scalar_rebuild_receipts(
            operation_id="op-dto-1",
            targets=[{"kind": "scalar_state", "namespace": "ns1", "subject_uuid": "subj-dto"}],
        )
        dto_claims = vpr.claim_pending(
            owner_id="w-dto", lease_seconds=60, limit=5, operation_id="op-dto-1"
        )
        assert len(dto_claims) == 1 and isinstance(dto_claims[0], ViewProjectionRepairClaim)
        assert dto_claims[0].view_kind == "scalar_state"
        assert vpr.terminal_not_rebuildable(dto_claims[0], "legacy unsupported") is True
    finally:
        repo.close()
