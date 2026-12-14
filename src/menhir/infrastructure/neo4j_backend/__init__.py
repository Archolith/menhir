"""Self-contained Neo4j backend package (zero FalkorDB imports or branches)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, ClassVar

from menhir.domain.namespace import TenancyScheme, tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.base.graph_writes import (
    REPLAY_SEED_INSTANTS,
    REPLAY_TURN_INSTANTS,
    carry_replay_evidence,
    map_replay_instants,
    write_replay_loose_turns,
    write_replay_verbatim_episodes,
)
from menhir.infrastructure.graph_backend import GraphBackend, GraphOperationNotImplemented

if TYPE_CHECKING:
    from menhir.infrastructure.hosted_repository_registry import HostedRepositoryRegistry
    from menhir.domain.facet_candidate_source import FacetGraphReader
    from menhir.infrastructure.erasure_fence import ErasureFenceRepository
    from menhir.infrastructure.project_identity_binding import RootBinding
    from menhir.infrastructure.projection_lifecycle_types import ProjectionLifecycle
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence


# Match the namespace precedence used by merge eligibility and tenancy predicates.
_SUBJECT_EXPORT_NAMESPACE = "coalesce({var}.namespace, {var}.group_id, 'default')"


def _portable_replay_properties(properties: dict[str, Any]) -> dict[str, Any]:
    """Translate typed instants to the portable Python representation for another engine."""
    from neo4j.time import DateTime

    def portable(value: Any) -> Any:
        if isinstance(value, DateTime):
            if value.nanosecond % 1000:
                raise ValueError("Cross-engine replay cannot preserve a timestamp finer than microseconds")
            return value.to_native()
        if isinstance(value, list):
            return [portable(item) for item in value]
        return value

    return {key: portable(value) for key, value in properties.items()}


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
        driver = GraphDatabase.driver(
            uri, auth=(user, password), connection_timeout=5.0, **DRIVER_NOTIFICATION_CONFIG
        )
        try:
            with driver.session() as session:
                row = session.run("RETURN 1 AS ok").single()
                return bool(row and row.get("ok") == 1)
        finally:
            driver.close()

    cypher_engine: ClassVar[str] = "neo4j"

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
                self, session_id: str | None = None, *, min_age_days: int = 7
            ) -> list[str]:
                return repo.fetch_orphan_episode_uuids(session_id, min_age_days=min_age_days)

            def cleanup_orphan_episodes(
                self, session_id: str | None = None, *, min_age_days: int = 7, dry_run: bool = False
            ) -> int:
                return repo.cleanup_orphan_episodes(session_id, dry_run=dry_run, min_age_days=min_age_days)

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

    def hosted_repositories(self) -> HostedRepositoryRegistry:
        from menhir.infrastructure.hosted_repository_registry import HostedRepositoryRegistry

        return HostedRepositoryRegistry(self._store)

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
                publication_pending: bool = False,
                repository: str | None = None,
                host: str | None = None,
            ) -> Any:
                return bind_project_identity(
                    store,
                    project_id=project_id,
                    root_path=root_path,
                    rebind=rebind,
                    resolve_conflict=resolve_conflict,
                    publication_pending=publication_pending,
                    repository=repository,
                    host=host,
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

    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> ProjectionLifecycle:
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

    def read_graphiti_coverage(
        self,
        namespaces: list[str],
        *,
        declared_version: str,
    ) -> Any:
        from menhir.infrastructure.ingest_receipt_inventory import read_graphiti_coverage

        return read_graphiti_coverage(
            self._store,
            namespaces,
            declared_version=declared_version,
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

    def phase_one_schema_ready(self, *, require_graphiti: bool = True, schema_only: bool = False) -> bool:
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

    def bootstrap_phase_one(self, *, require_graphiti: bool = False, schema_only: bool = False) -> Any:
        from menhir.infrastructure.memory_graph_adapter import PhaseOneSchemaResult
        from menhir.infrastructure.schema import get_phase1_bootstrap_queries

        queries = get_phase1_bootstrap_queries(schema_only=schema_only)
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
        *,
        host: str | None = None,
        observation_at: int | None = None,
        attribution: object | None = None,
    ) -> dict[str, int]:
        from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.structure_write_fence import (
            WRITE_AUTH_SYSTEM,
            IdentityClaim,
            StaleStructureScan,
            WriteAttribution,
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
            host=host or binding_host(),
        )
        generation = getattr(scan, "scan_generation", None)
        if generation is None:
            raise StaleStructureScan(
                "Structure scan has no graph-issued generation. Begin a fresh scan before "
                "traversal; a captured payload cannot be authorized at write time."
            )
        if attribution is None:
            attribution = WriteAttribution(by=user_id, source=session_id, auth=WRITE_AUTH_SYSTEM)
        handle = admit_structure_writer(
            self._store, label=str(getattr(scan, "name", "") or ""), claim=claim
        )
        try:
            def _publish(tx: Any) -> dict[str, int]:
                lock_structure_project(
                    tx, claim, scan_generation=int(generation),
                    structure_name=str(getattr(scan, "name", "") or ""),
                    observation_at=observation_at,
                    attribution=attribution,
                )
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
        observation_at: int | None = None,
        attribution: object | None = None,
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
                lock_structure_project(
                    tx, claim, scan_generation=scan_generation, structure_name=project_name,
                    observation_at=observation_at, attribution=attribution,
                )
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
        from menhir.infrastructure.neo4j_backend.operator_reads import NOMINATION_QUERY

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

    def extraction_candidate_names(self, namespace: str) -> list[str]:
        rows = self._store.execute(
            f"MATCH (n:Entity) WHERE {tenant_scope_cypher('n', scheme=TenancyScheme.GRAPHITI_GROUP)} "
            "AND n.scope = 'PERSISTENT' RETURN DISTINCT n.name AS name",
            params={"tenant_namespaces": [namespace]},
        )
        return [str(row["name"]) for row in rows if row.get("name")]

    def secret_scan_page(self, namespace: str, *, after: str, limit: int) -> list[dict[str, Any]]:
        from menhir.infrastructure.neo4j_backend.operator_reads import SECRET_SCAN_QUERY

        return self._store.execute(
            SECRET_SCAN_QUERY, {"after": after, **tenant_scope_params(namespace), "batch": limit}
        )

    def carry_verbatim_replay(self, target: GraphBackend, namespace: str) -> int:
        from menhir.domain.verbatim_skip_status import verbatim_skipped_cypher

        loose = [
            r["turn"]
            for r in self.store.execute(
                f"MATCH (t:TurnEvidence) WHERE {tenant_scope_cypher('t')} AND NOT (t)<-[:ADMITTED_ON]-() "
                "AND t.turn_id IS NOT NULL RETURN properties(t) AS turn",
                params=tenant_scope_params(namespace),
            ) or []
        ]
        rows = self._store.execute(
            f"MATCH (n:Episodic) WHERE {tenant_scope_cypher('n')} AND {verbatim_skipped_cypher('n')} "
            "OPTIONAL MATCH (n)-[:ADMITTED_ON]->(t:TurnEvidence) "
            "RETURN properties(n) AS node, [x IN collect(t) WHERE x IS NOT NULL | properties(x)] AS turns",
            params=tenant_scope_params(namespace),
        ) or []
        portable = _portable_replay_properties if target.name != self.name else dict
        return carry_replay_evidence(target, loose, rows, episode_properties=portable, turn_properties=portable)

    def write_replay_loose_turns(self, turns: list[dict[str, Any]]) -> None:
        write_replay_loose_turns(self._store.execute, turns)

    def ready_replay_projections(self, uuids: list[str]) -> set[str]:
        rows = self._store.execute(
            "UNWIND $us AS u MATCH (p:Episodic {uuid: u}) WHERE p.processing_state = 'READY' "
            "RETURN p.uuid AS uuid",
            params={"us": uuids},
        )
        return {r["uuid"] for r in (rows or [])}

    def write_replay_verbatim_episodes(self, batch: list[dict[str, Any]]) -> None:
        write_replay_verbatim_episodes(self._store.execute, batch)

    def close(self) -> None:
        self._store.close()

    def prepare_runtime(self) -> None:
        """Run backend-specific recovery before starting graph writers."""

    def scheduler_projection_lifecycle(self) -> ProjectionLifecycle:
        from menhir.infrastructure.neo4j import SAGA_MUTATION_TIMEOUT_S

        return self.projection_lifecycle(commit_timeout_s=SAGA_MUTATION_TIMEOUT_S)

    def embedding_dimension_health(self, expected_dim: int) -> dict[str, object]:
        from menhir.infrastructure.embedding_dimensions import (
            embedding_dimension_health,
        )

        return embedding_dimension_health(self._store, expected_dim=expected_dim, use_cache=True)

    def client_read_timeout_seconds(self) -> float | None:
        probe = getattr(self._store, "client_read_timeout_seconds", None)
        if not callable(probe):
            raise GraphOperationNotImplemented(self.name, "connection.client_read_timeout")
        return probe()

    def subject_export_nodes(self, namespace: str | None) -> list[dict[str, Any]]:
        ns_node = _SUBJECT_EXPORT_NAMESPACE.format(var="n")
        node_rows = self._store.execute(
            f"""
            MATCH (n)
            WHERE {tenant_scope_cypher("n")}
            RETURN coalesce(n.uuid, '') AS uuid, labels(n) AS labels,
                   {ns_node} AS namespace,
                   n.structure_role IS NOT NULL AS structural,
                   properties(n) AS properties
            """,
            tenant_scope_params(namespace or None),
        )
        return [dict(row) for row in node_rows]

    def subject_export_relationships(self, namespace: str | None) -> list[dict[str, Any]]:
        start_namespace = _SUBJECT_EXPORT_NAMESPACE.format(var="n")
        end_namespace = _SUBJECT_EXPORT_NAMESPACE.format(var="m")
        rel_rows = self._store.execute(
            f"""
            MATCH (n)-[r]->(m)
            WHERE {tenant_scope_cypher("n")} AND {tenant_scope_cypher("m")}
            RETURN type(r) AS type, coalesce(n.uuid, '') AS start_uuid,
                   coalesce(m.uuid, '') AS end_uuid,
                   {start_namespace} AS start_namespace,
                   {end_namespace} AS end_namespace,
                   properties(r) AS properties
            """,
            tenant_scope_params(namespace or None),
        )
        return [dict(row) for row in rel_rows]

    def list_merge_survivors(self) -> list[dict[str, Any]]:
        graph_rows = self._store.execute(
            """
            MATCH (s:Entity)
            WHERE s.merged_from IS NOT NULL AND size(s.merged_from) > 0
            RETURN s.uuid AS survivor_uuid,
                   s.merged_from AS merged_from,
                   coalesce(s.merge_audit, []) AS merge_audit
            """
        )
        return [dict(row) for row in graph_rows]

    def read_bench_graph_snapshot(self, namespace: str) -> dict[str, list[dict[str, Any]]]:
        from menhir.infrastructure.bench_graph_reads import read_bench_graph_snapshot

        return read_bench_graph_snapshot(self._store, namespace)

    def read_gate_fence(self, namespace_key: str) -> GateFence:
        from menhir.infrastructure.publish_fence import read_gate_fence

        return read_gate_fence(self._store, namespace_key)

    def check_publish_fence(self, claim: ClaimFence, gate: GateFence | None) -> None:
        from menhir.infrastructure.publish_fence import check_fence

        check_fence(self._store, claim, gate)

    def run_publish_fenced[T](
        self, claim: ClaimFence, gate: GateFence | None, call: Callable[[Any], T]
    ) -> T:
        from menhir.infrastructure.publish_fence import run_fenced_call

        return run_fenced_call(self._store, claim, gate, call)

    def requeue_fenced(self, claim: ClaimFence, reason: str) -> bool:
        from menhir.infrastructure.publish_fence import requeue_fenced

        return requeue_fenced(self._store, claim, reason)

    def erasure_fence(self) -> ErasureFenceRepository:
        from menhir.infrastructure.erasure_fence import ErasureFenceRepository

        store = self._store
        if not callable(getattr(store, "execute_write", None)):
            raise GraphOperationNotImplemented(self.name, "erasure.fence")
        return ErasureFenceRepository(store)

    def facet_graph_reader(self) -> FacetGraphReader:
        from menhir.infrastructure.facet_graph_reader import Neo4jFacetGraphReader

        return Neo4jFacetGraphReader(self._store)

    def suppressible_provenance(
        self, *, namespace: str, candidate_uuids: list[str]
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.typed_assertion_repository import (
            TypedAssertionRepository,
        )

        return TypedAssertionRepository(self._store).suppressible_provenance(
            namespace=namespace, candidate_uuids=candidate_uuids
        )

    def find_conflict_scan_candidates(
        self, *, limit: int, cursor: str | None, namespace: str
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.cypher import Cypher

        query = (
            Cypher()
            .match("(n:Entity)")
            .where("n.scope = 'PERSISTENT'", "n.freshness <> 'GONE'", "n.conflict_group_id IS NULL")
            .where_if(cursor is not None, "n.uuid > $cursor")
            .where(tenant_scope_cypher("n"))
            .return_raw(
                "n.uuid AS uuid, n.name AS name, coalesce(n.summary, n.content, '') AS content, "
                "coalesce(n.namespace, 'default') AS namespace"
            )
            .order_by("n.uuid")
            .limit()
            .build()
        )
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        params.update(tenant_scope_params(namespace or None))
        return [dict(row) for row in self._store.execute(query, params=params)]

    def read_turn_evidence_roles(self, turn_ids: list[str]) -> dict[str, str]:
        if not turn_ids:
            return {}
        rows = self._store.execute(
            "MATCH (t:TurnEvidence) WHERE t.turn_id IN $ids "
            "RETURN t.turn_id AS turn_id, t.role AS role",
            params={"ids": turn_ids},
        )
        return {str(row["turn_id"]): str(row.get("role") or "").strip().lower() for row in rows}

    def list_project_identity_candidates(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._store.execute(
                """
                MATCH (p:Entity {structure_role: 'project'})
                WHERE p.root_path IS NOT NULL AND p.structure_project_id IS NOT NULL
                OPTIONAL MATCH (n:Entity {structure_project_id: p.structure_project_id})
                RETURN p.structure_project_id AS id, p.structure_project AS name,
                       p.root_path AS root, toString(p.last_accessed) AS last_scan, count(n) AS entities
                """,
                {},
            )
        ]

    def lookup_project_root_binding(
        self, root_path: str, host: str | None = None
    ) -> RootBinding | None:
        from menhir.infrastructure.project_identity_binding import root_binding

        return root_binding(self._store, root_path, host=host)

    def active_project_id_for_root(self, root_path: str, host: str | None = None) -> str | None:
        from menhir.infrastructure.project_identity_binding import binding_for_root

        return binding_for_root(self._store, root_path, host=host)

    def replay_source_access(self, queue_uuid: str, twin_uuid: str) -> dict[str, Any]:
        rows = self._store.execute(
            "OPTIONAL MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN q.erased_at AS qe, q.processing_substage AS qs, t.erased_at AS te, "
            "t.processing_substage AS ts, t.ingest_graphiti_publish_seq AS seq, t.uuid AS tu",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        return dict(rows[0]) if rows else {}

    def replay_published_sources(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (t:Episodic) WHERE {tenant_scope_cypher('t')} "
            "AND t.ingest_graphiti_publish_seq IS NOT NULL "
            "OPTIONAL MATCH (q:Episodic) WHERE q.resolved_episode_uuid = t.uuid "
            "RETURN properties(t) AS twin, properties(q) AS queue ORDER BY t.ingest_graphiti_publish_seq",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def count_replay_erased_twins(self, namespace: str) -> int:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (t:Episodic) WHERE {tenant_scope_cypher('t')} "
            "AND t.processing_substage = 'deleted_by_user' RETURN count(t) AS n",
            params=tenant_scope_params(namespace),
        )
        return int(rows[0]["n"]) if rows else 0

    def replay_admitted_turns(self, queue_uuid: str) -> tuple[dict[str, Any], ...]:
        rows = self._store.execute(
            "MATCH (:Episodic {uuid: $u})-[:ADMITTED_ON]->(t:TurnEvidence) RETURN properties(t) AS t",
            params={"u": queue_uuid},
        )
        return tuple(dict(row["t"]) for row in rows)

    def replay_target_is_empty(self) -> bool:
        rows = self._store.execute("MATCH (n) RETURN count(n) AS n")
        return bool(rows) and not rows[0]["n"]

    def replay_target_has_twin(self, twin_uuid: str, *, migrated: bool) -> bool:
        marker = "migrated_from" if migrated else "replayed_from"
        rows = self._store.execute(
            f"MATCH (t:Episodic {{uuid: $u}}) WHERE t.ingest_graphiti_{marker} "
            "IS NOT NULL RETURN count(t) AS n",
            params={"u": twin_uuid},
        )
        return bool(rows and rows[0]["n"])

    def replay_semantic_nodes(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (n) WHERE {tenant_scope_cypher('n')} "
            "RETURN labels(n) AS labels, properties(n) AS node",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def replay_semantic_edges(self, namespace: str) -> list[dict[str, Any]]:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (a)-[r]->(b) WHERE {tenant_scope_cypher('a')} "
            "RETURN type(r) AS type, a.uuid AS a, b.uuid AS b, properties(r) AS rel",
            params=tenant_scope_params(namespace),
        )
        return [dict(row) for row in rows]

    def prepare_replay_seed(
        self, episode: Mapping[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> tuple[dict[str, Any], tuple[Mapping[str, Any], ...]]:
        from menhir.domain.temporal import parse_iso8601

        def typed(value: Any) -> Any:
            if not isinstance(value, str):
                return value
            instant = parse_iso8601(value)
            if instant is None:
                raise ValueError("Invalid ISO timestamp in replay seed")
            return instant

        return (
            map_replay_instants(episode, REPLAY_SEED_INSTANTS, typed),
            tuple(map_replay_instants(turn, REPLAY_TURN_INSTANTS, typed) for turn in turns),
        )

    def replay_queue_link_state(self, queue_uuid: str) -> str | None:
        """The queue node's state when its publish already linked a twin, else None (read-only)."""
        rows = self._store.execute(
            "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NOT NULL "
            "RETURN coalesce(n.processing_state, 'UNKNOWN') AS state",
            params={"u": queue_uuid},
        )
        return str(rows[0]["state"]) if rows else None

    def reset_incomplete_replay_episode(self, queue_uuid: str) -> None:
        self._store.execute(
            "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NULL DETACH DELETE n",
            params={"u": queue_uuid},
        )

    def restore_replay_episode_metadata(
        self, queue_uuid: str, carried: dict[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> None:
        if carried:
            self._store.execute(
                "MATCH (n:Episodic {uuid: $u}) SET n += $props", params={"u": queue_uuid, "props": carried}
            )
        for turn in turns:
            self._store.execute(
                "MATCH (n:Episodic {uuid: $u}) MERGE (t:TurnEvidence {turn_id: $turn_id}) "
                "SET t += $props MERGE (n)-[:ADMITTED_ON]->(t)",
                params={"u": queue_uuid, "turn_id": turn["turn_id"], "props": dict(turn)},
            )

    def read_replay_output(self, queue_uuid: str, twin_uuid: str) -> tuple[str | None, str | None]:
        rows = self._store.execute(
            "MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN t.ingest_graphiti_output_sha256 AS out, q.processing_state AS state",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        return (rows[0].get("out"), rows[0].get("state")) if rows else (None, None)

    def reextract_queue_state(self, queue_uuid: str) -> dict[str, Any] | None:
        """In-place re-extraction (#469): where one queue node stands. None when it is gone."""
        rows = self._store.execute(
            "MATCH (q:Episodic {uuid: $u}) RETURN q.processing_state AS state, "
            "q.resolved_episode_uuid AS resolved, q.reextract_run_id AS run_id, "
            "coalesce(q.reextracted_from, []) AS reextracted_from",
            params={"u": queue_uuid},
        )
        return dict(rows[0]) if rows else None

    def reextract_run_queues(self, namespace: str, run_id: str) -> list[dict[str, Any]]:
        """Queue nodes run ``run_id`` detached in ``namespace`` (their old twin is gone)."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        rows = self._store.execute(
            f"MATCH (q:Episodic) WHERE {tenant_scope_cypher('q')} "
            "AND q.reextract_run_id = $run_id RETURN properties(q) AS queue",
            params={**tenant_scope_params(namespace), "run_id": run_id},
        )
        return [dict(row["queue"]) for row in rows]

    def namespace_entity_scopes(self, namespace: str) -> dict[str, int]:
        """``{scope: count}`` of the entities ``promote_namespace_scope`` would touch."""
        from menhir.domain.namespace import namespace_to_group_id
        from menhir.infrastructure.build_report_queries import ENTITY_SCOPE_COUNT_QUERY

        rows = self._store.execute(
            ENTITY_SCOPE_COUNT_QUERY, params={"ns": namespace_to_group_id(namespace)}
        )
        return {str(row["scope"]): int(row["c"]) for row in rows}

    def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Find one entity or episode, optionally scoped to a namespace."""
        from menhir.infrastructure.cypher import Cypher, MEMORY_RETURN_FIELDS

        where = ["(n:Entity OR n:Episodic)", "n.uuid = $node_uuid"]
        params: dict[str, Any] = {"node_uuid": node_uuid}
        where.append(tenant_scope_cypher("n"))
        params.update(tenant_scope_params(namespace.strip() or None if namespace is not None else None))
        query = (
            Cypher().match("(n)").where(*where).return_fields(MEMORY_RETURN_FIELDS).limit("1").build()
        )
        rows = self._store.execute(query, params=params)
        return rows[0] if rows else None

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Find real entities linked to an episode or its admission turn, including its twin."""
        rows = self._fetch_linked_entity_rows(episode_uuid)
        return [
            {"uuid": str(row["uuid"]), "name": str(row.get("name") or "")}
            for row in rows
            if row.get("uuid") and not (row.get("is_view") or row.get("is_quantstate") or row.get("view_kind"))
        ]

    def lookup_entities_by_normalized_names(
        self, namespace: str, spellings: list[str],
    ) -> list[dict[str, str]]:
        """Exact same-namespace :Entity lookup by bounded normalized name spellings."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.infrastructure.cypher import non_derived_view_cypher

        safe_spellings = [s for s in (spellings or []) if isinstance(s, str) and s.strip()]
        if not (namespace and namespace.strip()) or not safe_spellings:
            return []
        rows = self._store.execute(
            f"""
            MATCH (n:Entity)
            WHERE {tenant_scope_cypher("n")}
              AND toLower(trim(n.name)) IN $spellings
              AND n.uuid IS NOT NULL AND trim(toString(n.uuid)) <> ''
              AND {non_derived_view_cypher("n")}
            RETURN DISTINCT n.uuid AS uuid, n.name AS name,
                   coalesce(n.is_view, false) AS is_view,
                   coalesce(n.is_quantstate, false) AS is_quantstate,
                   n.view_kind AS view_kind
            """,
            params={
                **tenant_scope_params(namespace),
                "spellings": [s.strip().lower() for s in safe_spellings],
            },
        )
        out: list[dict[str, str]] = []
        for row in rows:
            if not row.get("uuid"):
                continue
            if row.get("is_view") or row.get("is_quantstate") or row.get("view_kind"):
                continue
            out.append({"uuid": str(row["uuid"]), "name": str(row.get("name") or "")})
        return out

    def get_project_root_path(self, project_name: str) -> str | None:
        """Read the last scanned root. A cross-project reference alone has no root."""
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_project: $name, structure_role: 'project'})
            RETURN n.root_path AS root_path
            """,
            {"name": project_name},
        )
        return str(rows[0]["root_path"]) if rows and rows[0].get("root_path") else None

    def list_structure_projects(self) -> list[dict[str, Any]]:
        """Return all ingested structural project entities."""
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_role: 'project'})
            OPTIONAL MATCH (pi:ProjectIdentity {project_id: n.structure_project_id})
            RETURN n.structure_project AS name, n.content AS description,
                   pi.last_write_by AS lw_by, pi.last_write_source AS lw_source,
                   pi.last_write_auth AS lw_auth, pi.last_write_at AS lw_at,
                   coalesce(properties(n)['stack'], '') AS stack,
                   coalesce(properties(n)['root_path'], '') AS root_path,
                   properties(n)['files_eligible'] AS files_eligible,
                   properties(n)['files_indexed'] AS files_indexed,
                   coalesce(properties(n)['partial_index'], false) AS partial_index
            ORDER BY name
            """,
        )
        return [
            {
                "name": str(r["name"]),
                "description": str(r.get("description", "")),
                "stack": str(r.get("stack", "")),
                "root_path": str(r.get("root_path", "")),
                "files_eligible": r.get("files_eligible"),
                "files_indexed": r.get("files_indexed"),
                "partial_index": bool(r.get("partial_index")),
                "last_write": (
                    {
                        "by": r.get("lw_by"),
                        "source": r.get("lw_source"),
                        "auth": r.get("lw_auth"),
                        "at": r.get("lw_at"),
                    }
                    if r.get("lw_by") is not None
                    else None
                ),
            }
            for r in rows
            if r.get("name")
        ]

    def remote_structure_project_names(self) -> set[str]:
        """Names of structure projects whose identity is bound to a remote host (any state)."""
        from menhir.infrastructure.project_identity_binding import REMOTE_HOST_PREFIX

        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_role: 'project'})
            MATCH (p:ProjectIdentity {project_id: n.structure_project_id})
            WHERE p.bound_host STARTS WITH $remote_prefix
            RETURN DISTINCT n.structure_project AS name
            """,
            {"remote_prefix": REMOTE_HOST_PREFIX},
        )
        return {str(r["name"]) for r in rows if r.get("name")}

    def list_orphan_structure_projects(self) -> list[dict[str, Any]]:
        """Return structure_project values that have entities but no project entity."""
        rows = self._store.execute(
            """
            MATCH (n:Entity)
            WHERE n.structure_project IS NOT NULL
            WITH n.structure_project AS name,
                 collect(DISTINCT n.structure_role) AS roles,
                 count(*) AS entities
            WHERE NOT ('project' IN roles)
            RETURN name, entities
            ORDER BY entities DESC, name
            """,
        )
        return [
            {"name": str(r["name"]), "entities": int(r.get("entities", 0))}
            for r in rows
        ]

    def query_symbols(self, project: str, path: str = "") -> dict[str, Any]:
        """Return symbols for a normalized file path, directory prefix (trailing /), or whole project."""
        if not path:
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.structure_path, sym.symbol_line
                """,
                {"p": project},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, symbols_truncated: true})
                RETURN count(f) > 0 AS any_truncated
                """,
                {"p": project},
            )
        elif path.endswith("/"):
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                WHERE sym.structure_path STARTS WITH $prefix
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.structure_path, sym.symbol_line
                """,
                {"p": project, "prefix": path},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, symbols_truncated: true})
                WHERE f.structure_path STARTS WITH $prefix
                RETURN count(f) > 0 AS any_truncated
                """,
                {"p": project, "prefix": path},
            )
        else:
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                WHERE sym.structure_path STARTS WITH $prefix
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.symbol_line
                """,
                {"p": project, "prefix": path + "::"},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, structure_path: $file_path})
                RETURN coalesce(f.symbols_truncated, false) AS any_truncated
                """,
                {"p": project, "file_path": path},
            )

        symbols = [
            {
                "name": str(r.get("name", "")),
                "kind": str(r.get("kind", "")),
                "sig": str(r.get("sig", "")),
                "doc": str(r.get("doc", "")),
                "line": int(r["line"]) if r.get("line") is not None else 0,
                "parent": str(r.get("parent", "")),
                "decorator": str(r.get("decorator", "")),
            }
            for r in sym_rows
        ]
        any_truncated = (
            bool(trunc_rows[0].get("any_truncated", False)) if trunc_rows else False
        )
        return {"symbols": symbols, "truncated": any_truncated}

    def list_dirty_files(
        self, *, project: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Files currently marked dirty by a filesystem/tool event."""
        rows = self._store.execute(
            """
            MATCH (f:Entity {structure_role: 'file'})
            WHERE f.structure_dirty = true
              AND ($project IS NULL OR f.structure_project = $project)
            RETURN f.structure_project AS project, f.structure_path AS path,
                   toString(f.dirty_at) AS dirty_at, f.last_event_op AS operation,
                   f.last_event_source_client AS source_client
            ORDER BY f.dirty_at DESC
            LIMIT $limit
            """,
            params={"project": project, "limit": int(limit)},
        )
        return [dict(r) for r in rows]

    def count_pending_episodes(self, session_id: str | None = None) -> int:
        """Count SESSION-scoped episodes currently in PENDING or ENRICHING state."""
        from menhir.infrastructure.cypher import Cypher

        params: dict[str, Any] = {}
        if session_id is not None:
            params["session_id"] = session_id
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where("n.scope = 'SESSION'", "n.processing_state IN ['PENDING', 'ENRICHING']")
            .where_if(session_id is not None, "n.session_id = $session_id")
            .return_raw("count(n) AS pending")
            .build()
        )
        rows = self._store.execute(query, params=params)
        return int(rows[0].get("pending", 0)) if rows else 0

    def fetch_assertion_candidate_metadata(
        self, assertion_ids: list[str]
    ) -> list[dict[str, object]]:
        """Hydrate scoring/display fields for surfaced :TypedAssertion observations by id."""
        if not assertion_ids:
            return []
        return self._store.execute(
            """
            MATCH (a:TypedAssertion)
            WHERE a.assertion_id IN $ids
              AND NOT coalesce(a.superseded, false)
              AND NOT coalesce(a.binding_pending, false)
            RETURN a.assertion_id AS assertion_id, a.stated_span AS stated_span,
                   a.subject_uuid AS subject_uuid, a.subject_display AS subject_display,
                   a.attribute AS attribute, a.scope AS scope, a.value_kind AS value_kind,
                   a.unit AS unit, a.namespace AS namespace, a.evidence_tier AS evidence_tier,
                   a.operation AS operation, a.value AS value, toString(a.valid_at) AS valid_at
            """,
            params={"ids": list(assertion_ids)},
        )

    def fetch_candidate_provenance(self, node_uuids: list[str]) -> list[dict[str, object]]:
        """Raw per-candidate provenance for the frontier oracle/warden path (evidence + scope)."""
        if not node_uuids:
            return []
        query = """
            MATCH (n:Entity) WHERE n.uuid IN $uuids
            WITH n,
                 [ (n)-[r]-()
                   WHERE type(r) = $relates_to_type
                     AND r[$fact_key] IS NOT NULL AND trim(toString(r[$fact_key])) <> ''
                     AND NOT coalesce(r[$rederive_pending_key], false)
                     AND (
                       (coalesce(r.namespace, r.group_id, '') IN ['', 'default']
                        AND coalesce(n.namespace, n.group_id, '') IN ['', 'default'])
                       OR coalesce(r.namespace, r.group_id, '') = coalesce(n.namespace, n.group_id, '')
                     )
                   | {
                       valid_at: toString(r[$valid_at_key]),
                       invalid_at: toString(r[$invalid_at_key]),
                       expired_at: toString(r[$expired_at_key])
                     } ] AS _fe
            WITH n, _fe, [e IN _fe WHERE e.expired_at IS NULL] AS _active_fe
            RETURN n.uuid AS uuid,
                   [ (n)-[supported_by]->(ev:Evidence)
                     WHERE type(supported_by) = $supported_by_type
                     | ev[$evidence_kind_key] ] AS evidence_node_kinds,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_project ] AS anchor_projects,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_path ] AS anchor_paths,
                   [ (epi:Episodic)-[:MENTIONS]->(n) | epi.source ] AS episode_sources,
                   [ (wa)-[about_rel]->(n)
                     WHERE type(about_rel) = $about_type
                       AND $wa_label IN labels(wa)
                       AND (
                         (coalesce(wa[$wa_ns_key], '') IN ['', 'default']
                          AND coalesce(n.namespace, n.group_id, '') IN ['', 'default'])
                         OR coalesce(wa[$wa_ns_key], '') = coalesce(n.namespace, n.group_id, '')
                       )
                     | {
                         status: wa[$wa_status_key],
                         artifact_type: wa[$wa_type_key],
                         superseded_by: head([ (rep)-[sup_rel]->(wa)
                                               WHERE type(sup_rel) = $supersedes_type
                                                 AND $wa_label IN labels(rep)
                                               | rep[$wa_uuid_key] ])
                       } ] AS work_artifacts,
                   {
                     total: size(_fe),
                     active: size(_active_fe),
                     expired: size(_fe) - size(_active_fe),
                     valid_ats: CASE
                       WHEN size(_active_fe) > 0 AND size(_active_fe) <= 64
                            AND all(e IN _active_fe WHERE e.valid_at IS NOT NULL)
                       THEN [e IN _active_fe | e.valid_at]
                       ELSE []
                     END,
                     invalid_ats: CASE
                       WHEN size(_active_fe) > 0 AND size(_active_fe) <= 64
                            AND all(e IN _active_fe WHERE e.invalid_at IS NOT NULL)
                       THEN [e IN _active_fe | e.invalid_at]
                       ELSE []
                     END
                   } AS fact_temporal
        """
        return self._store.execute(
            query,
            params={
                "uuids": node_uuids,
                "relates_to_type": "RELATES_TO",
                "fact_key": "fact",
                "rederive_pending_key": "rederive_pending",
                "valid_at_key": "valid_at",
                "invalid_at_key": "invalid_at",
                "expired_at_key": "expired_at",
                "supported_by_type": "SUPPORTED_BY",
                "evidence_kind_key": "kind",
                "wa_label": "WorkArtifact",
                "about_type": "ABOUT",
                "supersedes_type": "SUPERSEDES",
                "wa_ns_key": "namespace",
                "wa_status_key": "status",
                "wa_type_key": "artifact_type",
                "wa_uuid_key": "artifact_uuid",
            },
        )

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Resolve a subject thread anchor among visible non-View :Entity nodes in scope."""
        from menhir.domain.namespace import (
            namespace_spellings,
            tenant_scope_cypher,
            tenant_scope_params,
            tenant_scope_prefilter_cypher,
        )
        from menhir.domain.recall_visibility import default_recall_visibility_cypher
        from menhir.infrastructure.cypher import non_derived_view_cypher

        where = [
            "(n.uuid = $subject OR (n.name IS NOT NULL AND toLower(n.name) = toLower($subject)))",
            non_derived_view_cypher("n"),
            default_recall_visibility_cypher("n", include_retired=True, native=False),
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

    def list_pending_derived_rederive(self, limit: int) -> list[dict[str, Any]]:
        """Pending DerivedRederiveRepair nodes, oldest first; deferred items go behind the rest."""
        rows = self._store.execute(
            """
            MATCH (rr:DerivedRederiveRepair)
            WHERE rr.status = 'pending'
            RETURN rr.repair_key AS repair_key, rr.item_uuid AS item_uuid,
                   rr.item_kind AS item_kind, rr.namespace AS namespace,
                   coalesce(rr.attempts, 0) AS attempts
            ORDER BY coalesce(rr.deferred_at, rr.created_at) ASC, rr.repair_key ASC
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [dict(row) for row in rows]

    def fetch_node_receipts(self, node_uuid: str) -> dict[str, object] | None:
        """Receipts for one node: mentioning episodes, SUPPORTED_BY evidence, and ANCHORED_TO paths."""
        query = """
            MATCH (n:Entity {uuid: $uuid})
            OPTIONAL MATCH (epi:Episodic)-[:MENTIONS]->(n)
            OPTIONAL MATCH (receipt:Episodic)
              WHERE epi IS NOT NULL AND receipt.resolved_episode_uuid = epi.uuid
            WITH n,
                 [ e IN collect(
                     CASE WHEN epi IS NULL THEN null ELSE
                       {uuid: epi.uuid, source: epi.source, content: epi.content,
                        created_at: epi.created_at, episode_id: receipt.uuid}
                     END
                   ) WHERE e IS NOT NULL ] AS episodes
            RETURN n.uuid AS uuid,
                   coalesce(n['view_name'], n.name) AS name,
                   n.view_kind AS view_kind,
                   episodes,
                   [ (n)-[supported_by]->(ev:Evidence)
                     WHERE type(supported_by) = $supported_by_type
                     | {kind: ev[$evidence_kind_key], ref: ev[$evidence_ref_key]} ] AS evidence,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_path ] AS anchor_paths
        """
        rows = self._store.execute(
            query,
            params={
                "uuid": node_uuid,
                "supported_by_type": "SUPPORTED_BY",
                "evidence_kind_key": "kind",
                "evidence_ref_key": "ref",
            },
        )
        return dict(rows[0]) if rows else None

    def timeline_facts(
        self, *, episode_uuids: list[str], namespace: str | None
    ) -> dict[str, list[dict[str, Any]]]:
        """RELATES_TO facts attached to the page's episodes, grouped per episode."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.infrastructure.cypher import FACT_NOT_REDERIVE_PENDING

        safe_uuids = [u for u in episode_uuids if u][:50]
        if not safe_uuids:
            return {}
        query = f"""
            UNWIND $episode_uuids AS episode_uuid
            MATCH (ep:Episodic {{uuid: episode_uuid}})-[:MENTIONS]->(:Entity)
                  -[r:RELATES_TO]-(:Entity)
            WHERE episode_uuid IN coalesce(r.episodes, [])
              AND {FACT_NOT_REDERIVE_PENDING}
              AND {tenant_scope_cypher("r")}
            WITH DISTINCT episode_uuid, r
            ORDER BY r.valid_at
            WITH episode_uuid, collect({{
                fact: r.fact,
                valid_at: toString(r.valid_at),
                invalid_at: toString(r.invalid_at),
                expired_at: toString(r.expired_at)
            }})[0..20] AS facts
            RETURN episode_uuid, facts
        """
        params: dict[str, Any] = {
            "episode_uuids": safe_uuids,
            **tenant_scope_params(namespace),
        }
        rows = self._store.execute(query, params=params)
        return {str(row["episode_uuid"]): list(row.get("facts") or []) for row in rows}

    def structure_reads(self) -> Any:
        from menhir.infrastructure.graph_structure_reads import GraphStructureReads

        return GraphStructureReads(self._store)

    def memory_queries(self, *, vector_catalog: Any = None) -> Any:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store, vector_catalog=vector_catalog, backend=self)

    def episodes(self) -> Any:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        return EpisodeRepository(self._store, _backend=self)

    def correlations(self) -> Any:
        from menhir.infrastructure.correlation_queries import CorrelationRepository

        return CorrelationRepository(self._store)

    def structure(self) -> Any:
        from menhir.infrastructure.structure_queries import StructureGraphWriter

        return StructureGraphWriter(self._store, _backend=self)

    def temporal(self) -> Any:
        from menhir.infrastructure.temporal_repository import TemporalRepository

        return TemporalRepository(self._store)

    def views(self, *, extensions: Any = None) -> Any:
        from menhir.infrastructure.view_repository import build_view_repository

        return build_view_repository(self._store, extensions=extensions)

    def tool_events(self) -> Any:
        from menhir.infrastructure.tool_event_repository import ToolEventRepository

        return ToolEventRepository(self._store, backend=self)

    def typed_assertions(self) -> Any:
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

        return TypedAssertionRepository(self._store)

    def phase_one_constraint_duplicates(self) -> dict[str, int]:
        from menhir.infrastructure.schema import PHASE_ONE_REQUIRED_CONSTRAINTS

        counts: dict[str, int] = {}
        for name, _type, _entity, labels, properties in PHASE_ONE_REQUIRED_CONSTRAINTS:
            label = ":".join(f"`{item}`" for item in labels)
            present = " AND ".join(f"n.`{prop}` IS NOT NULL" for prop in properties)
            keys = ", ".join(f"n.`{prop}` AS k{idx}" for idx, prop in enumerate(properties))
            rows = self._store.execute(
                f"MATCH (n:{label}) WHERE {present} "
                f"WITH {keys}, count(*) AS n WHERE n > 1 RETURN count(*) AS duplicates"
            )
            value = int(rows[0].get("duplicates", 0)) if rows else 0
            if value:
                counts[name] = value
        return counts

    def ensure_evidence_lifecycle_schema(self) -> dict[str, Any]:
        from menhir.infrastructure.evidence_lifecycle_schema import ensure_evidence_lifecycle_schema

        return ensure_evidence_lifecycle_schema(self._store)

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        rows = self._store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " RETURN size(direct) + size(subs) AS total",
            params={"group_id": group_id, "namespace": namespace},
        )
        return int(rows[0].get("total", 0)) if rows else 0

    def count_namespace_by_label(
        self, group_id: str, *, namespace: str | None = None
    ) -> dict[str, int]:
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_PRIMARY_LABEL_CASE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        rows = self._store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " UNWIND direct + subs AS n "
            "RETURN " + NAMESPACE_PRIMARY_LABEL_CASE + " AS label, count(n) AS total",
            params={"group_id": group_id, "namespace": namespace},
        )
        return {
            str(r["label"]): int(r.get("total", 0) or 0)
            for r in (rows or [])
            if r.get("label")
        }

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]:
        wanted = [str(u) for u in uuids if u]
        if not wanted:
            return {}
        rows = self._store.execute(
            "MATCH (n) WHERE n.uuid IN $uuids "
            "RETURN n.uuid AS uuid, "
            "coalesce(n.namespace, n.group_id) AS namespace",
            params={"uuids": wanted},
        )
        return {
            str(r["uuid"]): str(r["namespace"])
            for r in (rows or [])
            if r.get("uuid") and r.get("namespace")
        }

    def capture_namespace_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        from menhir.infrastructure.memory_queries import (
            NAMESPACE_ERASE_PREDICATE,
            NAMESPACE_SUBORDINATES_CALL,
        )

        rows = self._store.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " UNWIND direct + subs AS n "
            "WITH n WHERE n.uuid IS NOT NULL RETURN DISTINCT n.uuid AS uuid",
            params={"group_id": group_id, "namespace": namespace},
        )
        return [str(r.get("uuid")) for r in (rows or []) if r.get("uuid")]

    def fetch_artifact_source_owner(self, source_uuid: str) -> str | None:
        rows = self._store.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            RETURN a.artifact_uuid AS artifact_uuid
            """,
            {"source_uuid": source_uuid},
        )
        return rows[0].get("artifact_uuid") if rows else None

    def begin_structure_scan(self, claim: Any) -> int:
        from menhir.infrastructure.structure_write_fence import issue_structure_scan_generation

        return issue_structure_scan_generation(self._store, claim)

    def find_cross_linked_semantic_entities(self, structural_uuids: list[str]) -> list[str]:
        from menhir.infrastructure.structural_anchoring import (
            find_cross_linked_semantic_entities,
        )

        return find_cross_linked_semantic_entities(self._store, structural_uuids)
