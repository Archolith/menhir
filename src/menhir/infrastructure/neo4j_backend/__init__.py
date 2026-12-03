"""Self-contained Neo4j backend package (zero FalkorDB imports or branches)."""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.graph_backend import GraphBackend


class Neo4jBackend(GraphBackend):
    """Concrete ``GraphBackend`` producing pure Neo4j repository implementations."""

    @staticmethod
    def _probe_connection(uri: str, user: str, password: str) -> bool:
        from menhir.infrastructure.neo4j import (
            DRIVER_NOTIFICATION_CONFIG,
            GraphDatabase,
        )

        if GraphDatabase is None:
            raise RuntimeError("Neo4j driver is unavailable")
        driver = GraphDatabase.driver(uri, auth=(user, password), **DRIVER_NOTIFICATION_CONFIG)
        try:
            with driver.session() as session:
                row = session.run("RETURN 1 AS ok").single()
                return bool(row and row.get("ok") == 1)
        finally:
            driver.close()

    def __init__(self, store: Any) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "neo4j"

    @property
    def store(self) -> Any:
        return self._store

    def build_graphiti_driver(self) -> Any:
        from graphiti_core.driver.neo4j_driver import Neo4jDriver

        from menhir.infrastructure.graphiti_vector_search import MenhirSearchInterface

        driver = Neo4jDriver(
            uri=self._store.uri,
            user=self._store.user,
            password=self._store.password,
            database=self._store.database,
        )
        driver.search_interface = MenhirSearchInterface()
        return driver

    def snapshot_store_identity(self) -> tuple[str, str | None] | None:
        rows = self._store.execute(
            "CALL db.info() YIELD id, creationDate RETURN id, toString(creationDate) AS created",
        )
        if not rows:
            return None
        created = rows[0].get("created")
        return str(rows[0]["id"]), str(created) if created is not None else None

    def todos(self) -> Any:
        from menhir.infrastructure.todo_repository import TodoRepository

        return TodoRepository(self._store)

    def artifacts(self) -> Any:
        from menhir.infrastructure.artifact_repository import ArtifactRepository

        return ArtifactRepository(self._store)

    def work_artifacts(self) -> Any:
        from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository

        return WorkArtifactRepository(self._store)

    def personal_memory(self) -> Any:
        from menhir.infrastructure.personal_memory_queries import PersonalMemoryRepository

        return PersonalMemoryRepository(self._store)

    def candidates(self) -> Any:
        from menhir.infrastructure.candidate_repository import CandidateRepository

        return CandidateRepository(self._store)

    def verifiers(self) -> Any:
        from menhir.infrastructure.verifier_repository import VerifierRepository

        return VerifierRepository(self._store)

    def reversion(self) -> Any:
        from menhir.infrastructure.reversion_repository import PerceptionReversionRepository

        return PerceptionReversionRepository(self._store)

    def episode_maintenance(self) -> Any:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        repo = EpisodeRepository(self._store)

        class _Neo4jEpisodeMaintenanceFacade:
            def reset_zero_extraction_episodes(self) -> int:
                return repo.reset_zero_extraction_episodes()

            def fetch_orphan_episode_uuids(
                self, *, session_id: str | None = None, min_age_days: int = 7
            ) -> list[str]:
                return repo.fetch_orphan_episode_uuids(session_id=session_id)

            def cleanup_orphan_episodes(
                self, *, session_id: str | None = None, min_age_days: int = 7, dry_run: bool = False
            ) -> int:
                return repo.cleanup_orphan_episodes(session_id=session_id, dry_run=dry_run)

        return _Neo4jEpisodeMaintenanceFacade()

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        return EpisodeRepository(self._store).erasure_derived_preview(
            erased_uuids, twin_found=twin_found
        )

    def typed_assertion_repairs(self) -> Any:
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

        repo = TypedAssertionRepository(self._store)

        class _Neo4jTypedAssertionRepairFacade:
            def orphaned_subject_uuids(self, *, limit: int = 200) -> list[str]:
                return repo.orphaned_subject_uuids(limit=limit)

            def orphaned_assertions(
                self, *, namespaces: list[str] | None = None, limit: int = 200
            ) -> list[dict[str, Any]]:
                return repo.orphaned_assertions(namespaces=namespaces, limit=limit)

        return _Neo4jTypedAssertionRepairFacade()

    def view_projection_repairs(self) -> Any:
        from menhir.infrastructure.view_projection_repair import ViewProjectionRepairRepository

        return ViewProjectionRepairRepository(self._store)

    def project_identity_bindings(self) -> Any:
        from menhir.infrastructure.project_identity_binding import bind_project_identity

        store = self._store

        class _Neo4jProjectIdentityBindingFacade:
            def bind_project_identity(
                self,
                *,
                project_id: str,
                root_path: str,
                rebind: bool = False,
                resolve_conflict: bool = False,
                repository: str | None = None,
            ) -> Any:
                return bind_project_identity(
                    store,
                    project_id=project_id,
                    root_path=root_path,
                    rebind=rebind,
                    resolve_conflict=resolve_conflict,
                    repository=repository,
                )

        return _Neo4jProjectIdentityBindingFacade()

    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> Any:
        from menhir.infrastructure.evidence_publication_intents import (
            EvidencePublicationIntentRepository,
        )

        return EvidencePublicationIntentRepository(
            neo4j=self._store,
            tombstone_digests=tombstone_digests,
            artifact_manifests=artifact_manifests,
        )

    def count_decisions(self) -> Any:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository

        return CountDecisionRepository(self._store)

    def turn_evidence(self) -> Any:
        from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

        return TurnEvidenceRepository(self._store)

    def build_reports(self) -> Any:
        from menhir.infrastructure.build_report_queries import BuildReportQueries

        return BuildReportQueries(self._store)

    def consolidation(self) -> Any:
        from menhir.infrastructure.consolidation_queries import ConsolidationRepository

        return ConsolidationRepository(self._store)

    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> Any:
        from menhir.infrastructure.projection_lifecycle_repository import (
            ProjectionLifecycleRepository,
        )

        if commit_timeout_s is not None:
            return ProjectionLifecycleRepository(self._store, commit_timeout_s=commit_timeout_s)
        return ProjectionLifecycleRepository(self._store)

    def read_snapshot_receipts(
        self,
        namespaces: list[str],
        *,
        max_embedding_failures: int,
        embedding_model: str | None = None,
    ) -> tuple[Any, Any]:
        from menhir.infrastructure.ingest_receipt_inventory import read_snapshot_receipts

        return read_snapshot_receipts(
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
        from menhir.infrastructure.structural_anchoring import resolve_structural_entities

        results = resolve_structural_entities(
            self._store,
            file_paths,
            project_filter=project,
        )
        return results if limit is None else results[: int(limit)]

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        from menhir.infrastructure.structural_anchoring import create_anchor_edges

        semantic_uuids = [memory_uuid] if isinstance(memory_uuid, str) else list(memory_uuid)
        return create_anchor_edges(
            self._store,
            semantic_uuids,
            structural_uuids,
            anchor_source=source,
            weight=confidence,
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
        rows = self._store.execute(
            """
            UNWIND $paths AS p
            MATCH (f:Entity {structure_role: 'file', structure_path: p})
            WHERE $project IS NULL OR f.structure_project = $project
            SET f.structure_dirty = true,
                f.dirty_at = datetime(),
                f.last_event_op = $op,
                f.last_event_after_hash = $after_hash,
                f.last_event_mtime = $mtime,
                f.last_event_source_client = $source_client
            RETURN count(f) AS matched
            """,
            params={
                "paths": paths,
                "project": project,
                "op": op,
                "after_hash": after_hash,
                "mtime": mtime,
                "source_client": source_client,
            },
        )
        return int(rows[0]["matched"]) if rows else 0

    def mark_structure_files_dirty_unknown_project(
        self,
        paths: list[str],
        project: str,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[bool, int]:
        rows = self._store.execute(
            """
            // structure_path IS NOT NULL lets the (project, path) index serve this; without it: label scan
            WITH EXISTS {
                MATCH (k:Entity {structure_project: $project}) WHERE k.structure_path IS NOT NULL
            } AS known
            CALL {
                WITH known
                MATCH (f:Entity {structure_role: 'file'})
                WHERE NOT known AND f.structure_path IN $paths
                RETURN collect(f) AS files,
                       count(DISTINCT coalesce(f.structure_project, '')) AS nproj
            }
            FOREACH (f IN CASE WHEN nproj = 1 THEN files ELSE [] END |
                SET f.structure_dirty = true,
                    f.dirty_at = datetime(),
                    f.last_event_op = $op,
                    f.last_event_after_hash = $after_hash,
                    f.last_event_mtime = $mtime,
                    f.last_event_source_client = $source_client
            )
            RETURN known, CASE WHEN nproj = 1 THEN size(files) ELSE 0 END AS matched
            """,
            params={
                "paths": paths,
                "project": project,
                "op": op,
                "after_hash": after_hash,
                "mtime": mtime,
                "source_client": source_client,
            },
        )
        if not rows:
            return False, 0
        row = rows[0]
        return bool(row.get("known")), int(row.get("matched") or 0)

    def _fetch_linked_entity_rows(self, episode_uuid: str) -> list[dict[str, Any]]:
        from menhir.infrastructure.cypher import non_derived_view_cypher

        return self._store.execute(
            f"""
            MATCH (a:Episodic)
            WHERE a.uuid = $episode_uuid
               OR EXISTS {{ (a)-[:ADMITTED_ON]->(:TurnEvidence {{turn_id: $episode_uuid}}) }}
            OPTIONAL MATCH (g:Episodic {{uuid: a.resolved_episode_uuid}})
            WITH collect(DISTINCT a) + collect(DISTINCT g) AS anchors
            UNWIND anchors AS e
            MATCH (e)-[]-(n:Entity)
            WHERE {non_derived_view_cypher("n")}
            RETURN DISTINCT n.uuid AS uuid, n.name AS name,
                   coalesce(n.is_view, false) AS is_view,
                   coalesce(n.is_quantstate, false) AS is_quantstate,
                   n.view_kind AS view_kind
            """,
            params={"episode_uuid": episode_uuid},
        )

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_memory_overview_neo4j(namespace=namespace)

    def fetch_recent_memories(
        self, limit: int = 10, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_recent_memories_impl(
            limit=limit, namespace=namespace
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
            limit=limit, workspace=workspace, namespace=namespace
        )

    def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_flagged_pin_counts_impl(
            workspace=workspace, namespace=namespace
        )

    def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_flagged_memory_bootstrap_version_impl(
            workspace=workspace, namespace=namespace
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
        )

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_temporal_facts_impl(
            node_uuids, namespace=namespace
        )

    def fetch_candidate_metadata(self, node_uuids: list[str]) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_candidate_metadata_impl(
            node_uuids
        )

    def fetch_candidate_fact_edges(self, node_uuids: list[str]) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_candidate_fact_edges_impl(
            node_uuids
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
            query_vector, limit=limit, namespaces=namespaces
        )

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None
    ) -> list[dict[str, object]]:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._fetch_result_provenance_impl(
            uuids, namespace
        )

    def load_derived_rederive_item(self, item_kind: str, item_uuid: str) -> dict[str, Any] | None:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._load_derived_rederive_item_impl(
            item_kind, item_uuid
        )

    def phase_one_schema_ready(self, *, require_graphiti: bool = True) -> bool:
        from menhir.infrastructure.schema import (
            GRAPHITI_OWNED_INDEXES,
            PHASE_ONE_REQUIRED_CONSTRAINTS,
            PHASE_ONE_REQUIRED_INDEXES,
        )

        required = [
            name
            for name in PHASE_ONE_REQUIRED_INDEXES
            if require_graphiti or name not in GRAPHITI_OWNED_INDEXES
        ]
        rows = self._store.execute(
            """
            SHOW INDEXES YIELD name, state
            WHERE name IN $names AND state = 'ONLINE'
            RETURN collect(name) AS names
            """,
            params={"names": required},
        )
        online = {str(name) for name in (rows[0].get("names", []) if rows else [])}
        if not all(name in online for name in required):
            return False

        required_constraints = {
            name: (constraint_type, entity_type, labels, properties)
            for name, constraint_type, entity_type, labels, properties
            in PHASE_ONE_REQUIRED_CONSTRAINTS
        }
        constraint_rows = self._store.execute(
            """
            SHOW CONSTRAINTS
            YIELD name, type, entityType, labelsOrTypes, properties
            WHERE name IN $names
            RETURN name, type, entityType, labelsOrTypes, properties
            """,
            params={"names": list(required_constraints)},
        )
        actual_constraints = {
            str(row.get("name") or ""): (
                str(row.get("type") or ""),
                str(row.get("entityType") or ""),
                tuple(str(value) for value in (row.get("labelsOrTypes") or [])),
                tuple(str(value) for value in (row.get("properties") or [])),
            )
            for row in constraint_rows
        }
        return all(
            actual_constraints.get(name) == expected
            for name, expected in required_constraints.items()
        )

    def scalar_state_schema_ready(self) -> bool:
        from menhir.infrastructure.schema import SCALAR_STATE_REQUIRED_INDEXES

        rows = self._store.execute(
            """
            SHOW INDEXES YIELD name, state
            WHERE name IN $names AND state = 'ONLINE'
            RETURN collect(name) AS names
            """,
            params={"names": list(SCALAR_STATE_REQUIRED_INDEXES)},
        )
        online = {str(name) for name in (rows[0].get("names", []) if rows else [])}
        return all(name in online for name in SCALAR_STATE_REQUIRED_INDEXES)

    def bootstrap_phase_one(self, *, require_graphiti: bool = False) -> Any:
        from menhir.infrastructure.memory_graph_adapter import PhaseOneSchemaResult
        from menhir.infrastructure.schema import get_phase1_bootstrap_queries

        queries = get_phase1_bootstrap_queries()
        failures: list[str] = []
        for query in queries:
            try:
                self._store.execute(query)
            except Exception as exc:  # pragma: no cover - external dependency behavior
                failures.append(str(exc))
        return PhaseOneSchemaResult(
            success=len(failures) == 0,
            queries_executed=len(queries),
            failures=failures,
        )

    def retire_obsolete_indexes(self) -> list[str]:
        from menhir.infrastructure.schema import get_retired_index_queries

        failures: list[str] = []
        for query in get_retired_index_queries():
            try:
                self._store.execute(query)
            except Exception as exc:  # pragma: no cover - external dependency behavior
                failures.append(str(exc))
        return failures

    def ensure_vector_indexes(self, *, embedding_dimensions: int | None = None) -> dict[str, str]:
        import logging

        from menhir.infrastructure.vector_indexes import (
            ensure_vector_indexes,
            resolve_vector_dimensions,
        )

        try:
            dimensions = resolve_vector_dimensions(embedding_dimensions, self._store.execute)
        except Exception as exc:  # pragma: no cover - external dependency behavior
            logging.getLogger(__name__).warning("Vector index dimension lookup failed: %s", exc)
            dimensions = None
        return ensure_vector_indexes(self._store.execute, dimensions)

    def write_project_structure(
        self,
        scan: Any,
        session_id: str,
        user_id: str,
    ) -> dict[str, int]:
        from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.structure_write_fence import (
            IdentityClaim,
            StaleStructureScan,
            admit_structure_writer,
            lock_structure_project,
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
            def _publish(tx: Any) -> dict[str, int]:
                lock_structure_project(tx, claim, scan_generation=int(generation))
                return StructureGraphWriter(tx).write_project(scan, session_id, user_id)

            return self._store.execute_write(_publish)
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
            lock_structure_project,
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
            def _publish_document(tx: Any) -> None:
                lock_structure_project(tx, claim)
                StructureGraphWriter(tx).write_document(
                    file_path, content, project=project, structure_path=structure_path,
                    structure_project_id=str(project_id), session_id=session_id,
                    user_id=user_id, document_type=document_type,
                )

            self._store.execute_write(_publish_document)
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
            lock_structure_project,
            release_structure_writer,
        )

        handle = admit_structure_writer(self._store, label=project_name, claim=claim)
        try:
            def _refresh(tx: Any) -> bool:
                lock_structure_project(tx, claim, scan_generation=scan_generation)
                return StructureGraphWriter(tx).refresh_indexed_binding(
                    project_name, fingerprint, commit, repository, dirty,
                    project_id=claim.project_id,
                )

            return self._store.execute_write(_refresh)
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
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._get_session_episode_neighbors_neo4j(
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
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._timeline_page_neo4j(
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
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store)._timeline_anchor_neo4j(
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
        )

    def explorer(self) -> Any:
        from menhir.infrastructure.neo4j_backend.explorer import Neo4jExplorerRepository

        return Neo4jExplorerRepository(self._store)

    def nominate_retire_candidates(
        self,
        *,
        namespace: str | None,
        idle_days: int,
        max_edge_count: int,
        scan_cap: int,
    ) -> list[dict[str, Any]]:
        from menhir.domain.namespace import normalize_namespace, tenant_scope_params
        from menhir.services.retire_judge import NOMINATION_QUERY

        ns = normalize_namespace(namespace)
        return self._store.execute(
            NOMINATION_QUERY,
            {
                **tenant_scope_params(ns),
                "idle_days": int(idle_days),
                "max_edge_count": int(max_edge_count),
                "scan_cap": int(scan_cap),
            },
        )

    def carry_verbatim_replay(self, target: GraphBackend, namespace: str) -> int:
        from menhir.domain.verbatim_skip_status import verbatim_skipped_cypher

        loose = [
            r["turn"]
            for r in self.store.execute(
                "MATCH (t:TurnEvidence {namespace: $ns}) WHERE NOT (t)<-[:ADMITTED_ON]-() "
                "AND t.turn_id IS NOT NULL RETURN properties(t) AS turn",
                params={"ns": namespace},
            ) or []
        ]
        if loose:
            target.store.execute(
                "UNWIND $turns AS turn MERGE (t:TurnEvidence {turn_id: turn.turn_id}) SET t += turn",
                params={"turns": loose},
            )
        rows = self.store.execute(
            f"MATCH (n:Episodic {{namespace: $ns}}) WHERE {verbatim_skipped_cypher('n')} "
            "OPTIONAL MATCH (n)-[:ADMITTED_ON]->(t:TurnEvidence) "
            "RETURN properties(n) AS node, [x IN collect(t) WHERE x IS NOT NULL | properties(x)] AS turns",
            params={"ns": namespace},
        ) or []
        if not rows:
            return len(loose)
        ready = {
            r["uuid"]
            for r in target.store.execute(
                "UNWIND $us AS u MATCH (p:Episodic {uuid: u}) WHERE p.processing_state = 'READY' "
                "RETURN p.uuid AS uuid",
                params={"us": sorted({r["node"]["extraction_skipped_for"] for r in rows})},
            ) or []
        }
        batch = [
            {"node": r["node"], "turns": [t for t in r["turns"] if t.get("turn_id")]}
            for r in rows
            if r["node"].get("extraction_skipped_for") in ready
        ]
        if batch:
            target.store.execute(
                "UNWIND $rows AS row MERGE (n:Episodic {uuid: row.node.uuid}) SET n = row.node "
                "WITH n, row UNWIND row.turns AS turn "
                "MERGE (t:TurnEvidence {turn_id: turn.turn_id}) SET t += turn "
                "MERGE (n)-[:ADMITTED_ON]->(t)",
                params={"rows": batch},
            )
        return len(batch) + len(loose)
