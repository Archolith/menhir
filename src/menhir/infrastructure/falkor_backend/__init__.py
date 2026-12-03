"""Self-contained FalkorDBLite backend package (zero Neo4j driver/Cypher imports)."""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.graph_backend import GraphBackend


class FalkorBackend(GraphBackend):
    """Concrete ``GraphBackend`` producing self-contained FalkorDBLite repositories."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "falkor"

    @property
    def store(self) -> Any:
        return self._store

    def build_graphiti_driver(self) -> Any:
        return self._store.graphiti_driver()

    def prepare_runtime(self) -> None:
        from menhir.infrastructure.falkor import sweep_unlinked_reserved_twins

        sweep_unlinked_reserved_twins(self._store)

    def todos(self) -> Any:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository

        return FalkorTodoRepository(self._store)

    def artifacts(self) -> Any:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
            FalkorArtifactRepository,
        )

        return FalkorArtifactRepository(self._store)

    def work_artifacts(self) -> Any:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
            FalkorWorkArtifactRepository,
        )

        return FalkorWorkArtifactRepository(self._store)

    def personal_memory(self) -> Any:
        from menhir.infrastructure.falkor_backend.misc import FalkorPersonalMemoryRepository

        return FalkorPersonalMemoryRepository(self._store)

    def candidates(self) -> Any:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorCandidateRepository,
        )

        return FalkorCandidateRepository(self._store)

    def verifiers(self) -> Any:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorVerifierRepository,
        )

        return FalkorVerifierRepository(self._store)

    def reversion(self) -> Any:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorReversionRepository,
        )

        return FalkorReversionRepository(self._store)

    def episode_maintenance(self) -> Any:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorEpisodeMaintenanceRepository,
        )

        return FalkorEpisodeMaintenanceRepository(self._store)

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        return self.episode_maintenance().erasure_derived_preview(erased_uuids, twin_found=twin_found)

    def typed_assertion_repairs(self) -> Any:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorTypedAssertionRepairRepository,
        )

        return FalkorTypedAssertionRepairRepository(self._store)

    def view_projection_repairs(self) -> Any:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorViewProjectionRepairRepository,
        )

        return FalkorViewProjectionRepairRepository(self._store)

    def project_identity_bindings(self) -> Any:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorProjectIdentityBindingRepository,
        )

        return FalkorProjectIdentityBindingRepository(self._store)

    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> Any:
        from menhir.infrastructure.falkor_backend.publication_and_counting import (
            FalkorEvidencePublicationIntentRepository,
        )

        return FalkorEvidencePublicationIntentRepository(
            repo=self._store,
            tombstone_digests=tombstone_digests,
            artifact_manifests=artifact_manifests,
        )

    def count_decisions(self) -> Any:
        from menhir.infrastructure.falkor_backend.publication_and_counting import (
            FalkorCountDecisionRepository,
        )

        return FalkorCountDecisionRepository(self._store)

    def turn_evidence(self) -> Any:
        from menhir.infrastructure.falkor_backend.turn_evidence import (
            FalkorTurnEvidenceRepository,
        )

        return FalkorTurnEvidenceRepository(self._store)

    def build_reports(self) -> Any:
        from menhir.infrastructure.falkor_backend.turn_evidence import FalkorBuildReportQueries

        return FalkorBuildReportQueries(self._store)

    def consolidation(self) -> Any:
        from menhir.infrastructure.falkor_backend.consolidation import (
            FalkorConsolidationRepository,
        )

        return FalkorConsolidationRepository(self._store)

    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> Any:
        from menhir.infrastructure.falkor_backend.projection_lifecycle import (
            FalkorProjectionLifecycleRepository,
        )

        return FalkorProjectionLifecycleRepository(
            self._store, commit_timeout_s=commit_timeout_s
        )

    def read_snapshot_receipts(
        self,
        namespaces: list[str],
        *,
        max_embedding_failures: int,
        embedding_model: str | None = None,
    ) -> tuple[Any, Any]:
        from menhir.infrastructure.falkor_backend.turn_evidence import (
            read_snapshot_receipts_falkor,
        )

        return read_snapshot_receipts_falkor(
            self._store,
            namespaces,
            max_embedding_failures=max_embedding_failures,
            embedding_model=embedding_model,
        )

    def resolve_structural_entities(
        self,
        project: str | list[str] | None,
        file_paths: list[str],
        *,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.falkor_backend.misc import (
            resolve_structural_entities_falkor,
        )

        return resolve_structural_entities_falkor(
            self._store, project, file_paths, limit=limit
        )

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        from menhir.infrastructure.falkor_backend.misc import create_anchor_edges_falkor

        return create_anchor_edges_falkor(
            self._store,
            memory_uuid,
            structural_uuids,
            confidence=confidence,
            source=source,
            max_edges=max_edges,
        )

    def mark_structure_files_dirty(
        self,
        paths: list[str],
        project: str | None,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> int:
        from menhir.infrastructure.falkor_backend.queries import mark_structure_files_dirty_falkor

        return mark_structure_files_dirty_falkor(
            self._store, paths, project, op, after_hash, mtime, source_client
        )

    def mark_structure_files_dirty_unknown_project(
        self,
        paths: list[str],
        project: str,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[bool, int]:
        from menhir.infrastructure.falkor_backend.queries import (
            mark_structure_files_dirty_unknown_project_falkor,
        )

        return mark_structure_files_dirty_unknown_project_falkor(
            self._store, paths, project, op, after_hash, mtime, source_client
        )

    def _fetch_linked_entity_rows(self, episode_uuid: str) -> list[dict[str, Any]]:
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            fetch_linked_entities_for_episode_falkor,
        )

        return fetch_linked_entities_for_episode_falkor(self._store, episode_uuid)

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        from menhir.infrastructure.falkor_backend.queries import fetch_memory_overview_falkor

        return fetch_memory_overview_falkor(self._store, namespace=namespace)

    def fetch_recent_memories(
        self, limit: int = 10, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_recent_memories_impl(
            limit=limit, namespace=namespace, native=True
        )

    def fetch_flagged_memories(
        self,
        limit: int = 10,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_flagged_memories_impl(
            limit=limit, workspace=workspace, namespace=namespace, native=True
        )

    def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_flagged_pin_counts_impl(
            workspace=workspace, namespace=namespace, native=True
        )

    def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_flagged_memory_bootstrap_version_impl(
            workspace=workspace, namespace=namespace, native=True
        )

    def search_episode_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 10,
        namespace: str | None = None,
        model: str | None = None,
        subject_uuid: str | None = None,
        resolved_only: bool = False,
        sources: Any = None,
        include_retired: bool = False,
        vector_catalog: Any = None,
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(
            self._store, vector_catalog=vector_catalog
        )._search_episode_embeddings_impl(
            query_vector,
            limit=limit,
            namespace=namespace,
            model=model,
            subject_uuid=subject_uuid,
            resolved_only=resolved_only,
            sources=sources,
            include_retired=include_retired,
            native=True,
        )

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_temporal_facts_impl(
            node_uuids, namespace=namespace, native=True
        )

    def fetch_candidate_metadata(self, node_uuids: list[str]) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_candidate_metadata_impl(
            node_uuids, native=True
        )

    def fetch_candidate_fact_edges(self, node_uuids: list[str]) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_candidate_fact_edges_impl(
            node_uuids, native=True
        )

    def search_assertion_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 50,
        namespaces: list[str] | None = None,
        vector_catalog: Any = None,
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(
            self._store, vector_catalog=vector_catalog
        )._search_assertion_embeddings_impl(
            query_vector, limit=limit, namespaces=namespaces, native=True
        )

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_result_provenance_impl(
            uuids, namespace, native=True
        )

    def load_derived_rederive_item(self, item_kind: str, item_uuid: str) -> dict[str, Any] | None:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._load_derived_rederive_item_impl(
            item_kind, item_uuid, native=True
        )

    def phase_one_schema_ready(self, *, require_graphiti: bool = True) -> bool:
        from menhir.infrastructure.falkor_schema import phase_one_schema_ready

        return phase_one_schema_ready(self._store, require_graphiti=require_graphiti)

    def scalar_state_schema_ready(self) -> bool:
        from menhir.infrastructure.falkor_schema import scalar_state_schema_ready

        return scalar_state_schema_ready(self._store)

    def bootstrap_phase_one(self, *, require_graphiti: bool = False) -> Any:
        from menhir.infrastructure.falkor_schema import bootstrap_phase_one

        return bootstrap_phase_one(self._store, require_graphiti=require_graphiti)

    def retire_obsolete_indexes(self) -> list[str]:
        return []

    def ensure_vector_indexes(self, *, embedding_dimensions: int | None = None) -> dict[str, str]:
        return {}

    @staticmethod
    def _namespace_doomed_prefix() -> str:
        return """
            MATCH (n)
            OPTIONAL MATCH (n)-[:HAS_VERSION]->(ev:TypedEventAssertion)
            WITH n, collect(ev.namespace) AS _ev_ns
            WHERE n.group_id = $group_id
               OR (n:Episodic AND n.namespace = $namespace)
               OR (n:TypedAssertion AND n.namespace = $namespace)
               OR (n:TypedAssertionHead AND n.namespace = $namespace)
               OR (n:ScalarConsolidationWatermark AND n.namespace = $namespace)
               OR (n:TurnEvidence AND n.namespace = $namespace)
               OR (n:EventConsolidationWatermark AND n.group_id = $namespace)
               OR (n:TypedEventAssertion AND n.namespace = $namespace)
               OR (n:TypedEventAssertionHead
                   AND any(ns IN _ev_ns WHERE ns = $namespace)
                   AND NOT any(ns IN _ev_ns WHERE ns <> $namespace))
               OR (n:Todo AND n.namespace = $namespace)
               OR (n:WorkArtifact AND n.namespace = $namespace)
            WITH collect(DISTINCT n) AS direct
            CALL {
                WITH direct
                UNWIND CASE WHEN size(direct) = 0 THEN [null] ELSE direct END AS d
                OPTIONAL MATCH (d)-[:HAS_LOCATION|EMBODIED_IN|HAS_OPEN_QUESTION|DECLARES]->(s)
                OPTIONAL MATCH (o)-[:HAS_LOCATION|EMBODIED_IN|HAS_OPEN_QUESTION|DECLARES]->(s)
                WITH direct, d, s, collect(DISTINCT o) AS owners
                RETURN collect(DISTINCT CASE WHEN s IS NOT NULL AND (
                        (d:Todo AND s:TodoLocation)
                        OR (d:WorkArtifact AND (s:ArtifactSource OR s:ArtifactLocation
                                                OR s:OpenQuestion OR s:ArtifactDeclaration))
                      )
                  AND NOT (s IN direct)
                  AND NOT any(o IN owners WHERE NOT (o IN direct))
                THEN s ELSE null END) AS raw_subs
            }
            WITH direct, [x IN raw_subs WHERE x IS NOT NULL] AS subs
        """

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        rows = self._store.execute(
            self._namespace_doomed_prefix() + " RETURN size(direct) + size(subs) AS total",
            params={"group_id": group_id, "namespace": namespace},
        )
        return int(rows[0].get("total", 0)) if rows else 0

    def count_namespace_by_label(
        self, group_id: str, *, namespace: str | None = None
    ) -> dict[str, int]:
        from menhir.infrastructure.memory_queries import NAMESPACE_PRIMARY_LABEL_CASE

        rows = self._store.execute(
            self._namespace_doomed_prefix()
            + " UNWIND direct + subs AS n "
            "RETURN " + NAMESPACE_PRIMARY_LABEL_CASE + " AS label, count(n) AS total",
            params={"group_id": group_id, "namespace": namespace},
        )
        return {
            str(r["label"]): int(r.get("total", 0) or 0)
            for r in (rows or [])
            if r.get("label")
        }

    def capture_namespace_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        rows = self._store.execute(
            self._namespace_doomed_prefix()
            + " UNWIND direct + subs AS n "
            "WITH n WHERE n.uuid IS NOT NULL RETURN DISTINCT n.uuid AS uuid",
            params={"group_id": group_id, "namespace": namespace},
        )
        return [str(r.get("uuid")) for r in (rows or []) if r.get("uuid")]

    def write_project_structure(
        self,
        scan: Any,
        session_id: str,
        user_id: str,
    ) -> dict[str, int]:
        from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
        from menhir.infrastructure.structure_write_fence import (
            IdentityClaim,
            StaleStructureScan,
            admit_structure_writer,
            release_structure_writer,
        )

        if not getattr(scan, "project_id", None):
            raise ValueError(
                f"Refusing to write structure for {getattr(scan, 'name', '<unknown>')!r} with no "
                "structure_project_id. Callers must settle identity first "
                "(services.project_identity_service.settle_project_identity). An id-less node is "
                "invisible to the composite uniqueness constraint, so it erodes the invariant "
                "without failing."
            )
        claim = IdentityClaim(
            project_id=str(scan.project_id),
            root_key=root_key_for(str(getattr(scan, "root_path", "") or "")),
            generation=int(getattr(scan, "identity_generation", 0) or 0),
            host=binding_host(),
        )
        generation = getattr(scan, "scan_generation", None)
        if generation is None:
            raise StaleStructureScan(
                "Structure scan has no graph-issued generation. Begin a fresh scan before "
                "traversal; a captured payload cannot be authorized at write time."
            )
        handle = admit_structure_writer(
            self._store, label=str(getattr(scan, "name", "") or ""), claim=claim
        )
        try:
            return self._store.publish_project(claim, scan, session_id, user_id)
        finally:
            release_structure_writer(self._store, handle)

    def write_document(
        self,
        file_path: str,
        content: str,
        *,
        project: str,
        structure_path: str,
        project_id: str,
        identity_generation: int,
        identity_root: str,
        session_id: str,
        user_id: str,
        document_type: str = "generic",
    ) -> None:
        from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.structure_write_fence import (
            IdentityClaim,
            admit_structure_writer,
            release_structure_writer,
        )

        if not project_id:
            raise ValueError(
                f"Refusing to write document structure for {project!r} with no "
                "structure_project_id. Callers must settle identity first."
            )
        if not identity_root:
            raise ValueError(
                f"Refusing to write document structure for {project!r} with no identity root."
            )
        if identity_generation is None:
            raise ValueError(
                f"Refusing to write document structure for {project!r} with no identity "
                "generation."
            )
        claim = IdentityClaim(
            project_id=str(project_id),
            root_key=root_key_for(str(identity_root)),
            generation=int(identity_generation),
            host=binding_host(),
        )
        handle = admit_structure_writer(self._store, label=project, claim=claim)
        try:
            StructureGraphWriter(self._store).write_document(
                file_path, content, project=project, structure_path=structure_path,
                structure_project_id=str(project_id), session_id=session_id,
                user_id=user_id, document_type=document_type, claim=claim,
            )
        finally:
            release_structure_writer(self._store, handle)

    def refresh_indexed_binding(
        self,
        project_name: str,
        fingerprint: str,
        commit: str,
        repository: str,
        dirty: bool,
        *,
        claim: Any,
        scan_generation: int,
    ) -> bool:
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.structure_write_fence import (
            admit_structure_writer,
            release_structure_writer,
        )

        handle = admit_structure_writer(self._store, label=project_name, claim=claim)
        try:
            return StructureGraphWriter(self._store).refresh_indexed_binding(
                project_name, fingerprint, commit, repository, dirty,
                project_id=claim.project_id, claim=claim, scan_generation=scan_generation,
            )
        finally:
            release_structure_writer(self._store, handle)

    def stale_anchored_memories(
        self,
        *,
        project: str | None = None,
        limit: int = 200,
        namespace: str | None = None,
        memory_uuids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.tool_event_repository import ToolEventRepository

        return ToolEventRepository(self._store)._stale_anchored_memories_impl(
            project=project,
            limit=limit,
            namespace=namespace,
            memory_uuids=memory_uuids,
            native=True,
        )

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Any = None,
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.falkor_backend.queries import (
            get_session_episode_neighbors_falkor,
        )

        return get_session_episode_neighbors_falkor(
            self._store,
            session_id,
            anchor_uuid,
            window=window,
            namespace=namespace,
            sources=sources,
        )

    def timeline_page(
        self,
        *,
        namespace: str | None,
        subject_uuid: str | None = None,
        after: tuple[str, str | None, str] | None = None,
        before: tuple[str, str | None, str] | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.falkor_backend.queries import timeline_page_falkor

        return timeline_page_falkor(
            self._store,
            namespace=namespace,
            subject_uuid=subject_uuid,
            after=after,
            before=before,
            window_from=window_from,
            window_to=window_to,
            limit=limit,
        )

    def timeline_anchor(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        from menhir.infrastructure.falkor_backend.queries import timeline_anchor_falkor

        return timeline_anchor_falkor(
            self._store,
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
        )

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        from menhir.domain.namespace import (
            namespace_spellings,
            tenant_scope_cypher,
            tenant_scope_params,
            tenant_scope_prefilter_cypher,
        )
        from menhir.infrastructure.cypher import non_derived_view_cypher

        where = [
            "(n.uuid = $subject OR (n.name IS NOT NULL AND toLower(n.name) = toLower($subject)))",
            non_derived_view_cypher("n"),
            "coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE'",
            "coalesce(n.freshness, 'ACTIVE') <> 'GONE'",
        ]
        params: dict[str, Any] = {"subject": str(subject).strip(), "limit": 5}
        params.update(tenant_scope_params(namespace))
        if namespace_spellings(namespace) is not None:
            where.insert(0, tenant_scope_prefilter_cypher("n"))
        where.append(tenant_scope_cypher("n"))
        query = f"""
            MATCH (n:Entity)
            WHERE {" AND ".join(where)}
            RETURN n.uuid AS uuid, n.name AS name
            ORDER BY n.uuid
            LIMIT $limit
        """
        return self._store.execute(query, params=params)

    def explorer(self) -> Any:
        from menhir.infrastructure.falkor_backend.explorer import FalkorExplorerRepository

        return FalkorExplorerRepository(self._store)

    def nominate_retire_candidates(
        self,
        *,
        namespace: str | None,
        idle_days: int,
        max_edge_count: int,
        scan_cap: int,
    ) -> list[dict[str, Any]]:
        from menhir.domain.namespace import normalize_namespace, tenant_scope_params
        from menhir.infrastructure.falkor_backend.publication_and_counting import (
            nominate_retire_candidates_falkor,
        )
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        ns = normalize_namespace(namespace)
        return nominate_retire_candidates_falkor(
            self._store.execute,
            episode_pair_match=MemoryQueryRepository._EPISODE_PAIR_MATCH,
            tenant_params=tenant_scope_params(ns),
            idle_days=idle_days,
            max_edge_count=max_edge_count,
            scan_cap=scan_cap,
        )
