"""Adapter layer that hides graph-storage internals from policy services.

This module is a thin façade: all operations are delegated to focused
sub-repositories defined in the neighbouring modules.

Sub-repositories:
- ``EpisodeRepository``       — episode_repository.py
- ``ConsolidationRepository`` — consolidation_queries.py
- ``MemoryQueryRepository``   — memory_queries.py
"""

from __future__ import annotations

import logging
import random
import time
import uuid as uuidlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from menhir.infrastructure.view_models import ViewKind

if TYPE_CHECKING:
    from menhir.extensions import RuntimeExtensions

from menhir.infrastructure.episode_repository import (
    EpisodeRepository,
    PolicyStampResult,
    is_context_window_error_text,
    is_recoverable_context_window_error,
)
from menhir.infrastructure.episode_lifecycle import TRANSIENT_RETRY_CAP
from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.infrastructure.consolidation_queries import ConsolidationRepository
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_queries import (
    NAMESPACE_ERASE_PREDICATE,
    NAMESPACE_PRIMARY_LABEL_CASE,
    NAMESPACE_SUBORDINATES_CALL,
)
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.vector_indexes import (
    VectorIndexCatalog,
    ensure_vector_indexes,
    resolve_vector_dimensions,
)
from menhir.infrastructure.schema import (
    PhaseOneSchemaResult,
    PHASE_ONE_REQUIRED_CONSTRAINTS,
    GRAPHITI_OWNED_INDEXES,
    PHASE_ONE_REQUIRED_INDEXES,
    SCALAR_STATE_REQUIRED_INDEXES,
    get_phase1_bootstrap_queries,
    get_retired_index_queries,
)

logger = logging.getLogger(__name__)

#: A writer can lose once per concurrent winner, and intake runs on the default thread pool, so
#: the cap is generous and the budget bounds the wait (#604).
_ADMISSION_AUDIT_MAX_ATTEMPTS = 50
_ADMISSION_AUDIT_BUDGET_S = 10.0
_sleep = time.sleep  # module seam so tests skip the backoff

# Re-export so existing callers importing from this module still work.
__all__ = [
    "MemoryGraphAdapter",
    "PhaseOneSchemaResult",
    "PolicyStampResult",
    "is_context_window_error_text",
    "is_recoverable_context_window_error",
]


@dataclass
class MemoryGraphAdapter:
    """Thin façade over graph storage; delegates to focused sub-repositories."""

    neo4j: Neo4jRepository | FalkorLiteRepository
    # keyword-only dataclass field (a same-named property would clobber the init default)
    counting_enabled: bool = field(default=False, kw_only=True)
    #: The configured embedder's dimension, for creating vector indexes (#574); None = infer.
    embedding_dimensions: int | None = field(default=None, kw_only=True)
    # unit 4R: counted Views fold by count decision; only effective with counting on.
    counting_match_enabled: bool = field(default=True, kw_only=True)
    extensions: RuntimeExtensions | None = field(default=None, kw_only=True, repr=False)

    @property
    def view_kinds(self) -> Mapping[str, ViewKind] | None:
        return self.extensions.view_kinds if self.extensions else None

    def __post_init__(self) -> None:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.todo_repository import TodoRepository
        from menhir.infrastructure.temporal_repository import TemporalRepository
        from menhir.infrastructure.candidate_repository import CandidateRepository
        from menhir.infrastructure.artifact_repository import ArtifactRepository
        from menhir.infrastructure.view_repository import build_view_repository
        from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository
        from menhir.infrastructure.personal_memory_queries import PersonalMemoryRepository
        from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

        self._memory_queries = MemoryQueryRepository(self.neo4j, vector_catalog=VectorIndexCatalog())
        self._episodes = EpisodeRepository(self.neo4j)
        self._consolidation = ConsolidationRepository(self.neo4j)
        self._correlation = CorrelationRepository(self.neo4j)
        self._structure = StructureGraphWriter(self.neo4j)
        self._todos = TodoRepository(self.neo4j)
        self._temporal = TemporalRepository(self.neo4j)
        self._candidates = CandidateRepository(self.neo4j)
        # _artifacts is the L4 institutional loop (Decision/Failure/Incident);
        # _work_artifacts is the engineering-document model. Different classes
        # answering different questions -- see domain/work_artifact.py.
        self._artifacts = ArtifactRepository(self.neo4j)
        self._work_artifacts = WorkArtifactRepository(self.neo4j)
        from menhir.extensions import resolve_graph_extensions

        self.extensions = resolve_graph_extensions(self.extensions, bind=True)
        self._views = build_view_repository(self.neo4j, extensions=self.extensions)
        self._personal_memory = PersonalMemoryRepository(self.neo4j)
        self._turn_evidence = TurnEvidenceRepository(self.neo4j)
        from menhir.infrastructure.build_report_queries import BuildReportQueries

        self._build_report = BuildReportQueries(self.neo4j)
        from menhir.infrastructure.tool_event_repository import ToolEventRepository
        self._tool_events = ToolEventRepository(self.neo4j)
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
        self._typed_assertions = TypedAssertionRepository(self.neo4j)
        from menhir.infrastructure.reversion_repository import PerceptionReversionRepository
        self._reversion = PerceptionReversionRepository(self.neo4j)

    # -------------------------------------------------------------------------
    # Schema bootstrap (stays here — uses SHOW INDEXES admin query)
    # -------------------------------------------------------------------------

    def phase_one_schema_ready(self, *, require_graphiti: bool = True) -> bool:
        """Return True when the core phase-one indexes already exist and are online.

        ``require_graphiti=False`` drops the three indexes Graphiti creates
        (:data:`GRAPHITI_OWNED_INDEXES`) from the requirement. Callers pass it when they have
        already established that the Graphiti client is unavailable.

        Why the parameter exists: `prepare_memory_runtime` deliberately skips Graphiti's
        `build_indices_and_constraints` when there is no usable LLM/embedder, so the server can
        "start against Neo4j alone (graph adapter works; Graphiti features degrade) instead of
        crashing" -- its words. But this check then required the very indexes that skipped call
        creates, and nothing else creates them, so the degraded path raised at startup every time
        and was unreachable. A first install with no AI provider could not start at all.

        The default stays strict. Nothing is relaxed for an instance that HAS Graphiti: a missing
        Graphiti index there still refuses the writer, because there it means the build failed
        rather than never ran.
        """
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_schema import phase_one_schema_ready

            return phase_one_schema_ready(self.neo4j, require_graphiti=require_graphiti)
        required = [
            name
            for name in PHASE_ONE_REQUIRED_INDEXES
            if require_graphiti or name not in GRAPHITI_OWNED_INDEXES
        ]
        rows = self.neo4j.execute(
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
        constraint_rows = self.neo4j.execute(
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

    def phase_one_constraint_duplicates(self) -> dict[str, int]:
        """Per required uniqueness constraint, how many values are held by more than one node.

        Diagnostic for a refused startup (#742): a CREATE CONSTRAINT over duplicate values fails,
        so the count tells the operator what to repair. Only nonzero counts are returned.
        """
        counts: dict[str, int] = {}
        for name, _type, _entity, labels, properties in PHASE_ONE_REQUIRED_CONSTRAINTS:
            label = ":".join(f"`{item}`" for item in labels)
            present = " AND ".join(f"n.`{prop}` IS NOT NULL" for prop in properties)
            keys = ", ".join(f"n.`{prop}` AS k{idx}" for idx, prop in enumerate(properties))
            rows = self.neo4j.execute(
                f"MATCH (n:{label}) WHERE {present} "
                f"WITH {keys}, count(*) AS n WHERE n > 1 RETURN count(*) AS duplicates"
            )
            value = int(rows[0].get("duplicates", 0)) if rows else 0
            if value:
                counts[name] = value
        return counts

    def scalar_state_schema_ready(self) -> bool:
        """Return True when the ScalarStateView typed-assertion DDL is online. Feature-scoped: a
        deploy with `enable_scalar_state` should gate on this in addition to phase_one. These
        constraints/indexes are ACTIVATION-created (via `activate_scalar_state`, behind the
        identity-version gate) — NOT created by `bootstrap_phase_one` — and are excluded from
        PHASE_ONE_REQUIRED_INDEXES. So this returns False until activation has run successfully."""
        from menhir.infrastructure.falkor import FalkorLiteRepository
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_schema import scalar_state_schema_ready
            return scalar_state_schema_ready(self.neo4j)
        rows = self.neo4j.execute(
            """
            SHOW INDEXES YIELD name, state
            WHERE name IN $names AND state = 'ONLINE'
            RETURN collect(name) AS names
            """,
            params={"names": list(SCALAR_STATE_REQUIRED_INDEXES)},
        )
        online = {str(name) for name in (rows[0].get("names", []) if rows else [])}
        return all(name in online for name in SCALAR_STATE_REQUIRED_INDEXES)

    def activate_scalar_state(self) -> dict[str, Any]:
        """Gated scalar-state activation (ScalarStateView Piece C.3). Refuses over a legacy store
        (raising ScalarStateActivationError from the typed-assertion repo) and otherwise brings the
        source_key-anchored typed-assertion DDL online. This is the ONLY path that creates the
        SCALAR_STATE_REQUIRED_INDEXES — they are deliberately excluded from bootstrap_phase_one so
        the identity space is never established silently over mixed identities. C.4 calls this when
        `enable_scalar_state` is set, in addition to (not instead of) bootstrap_phase_one."""
        return self._typed_assertions.activate_scalar_state()

    def record_typed_assertion(self, assertion: Any) -> dict[str, Any]:
        """Persist one durable :TypedAssertion (ScalarStateView Piece C.1 store). Delegates to the
        typed-assertion repository; used by the C.4.3 typed-scalar perception path AFTER activation."""
        return self._typed_assertions.record_assertion(assertion)

    def pending_advisory_assertions(
        self, *, namespaces: list[str] | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Current :TypedAssertion rows needing binding repair — binding_pending advisories OR
        projection_pending (bound, View not yet rebuilt) — in fairness order (unattempted-first, then
        least-recently attempted), optionally restricted to a namespace allowlist under one global
        limit (ScalarStateView C.4.4). See TypedAssertionRepository."""
        return self._typed_assertions.pending_advisory_assertions(namespaces=namespaces, limit=limit)

    def mark_binding_repair_attempted(self, assertion_ids: list[str], *, at: str) -> int:
        """Stamp `binding_repair_attempted_at` on the rows the repair pass examined, advancing the
        fairness frontier so a bounded repair is eventually complete (ScalarStateView C.4.4)."""
        return self._typed_assertions.mark_binding_repair_attempted(assertion_ids, at=at)

    def mark_projection_complete(self, assertion_ids: list[str]) -> int:
        """Clear the projection_pending crash-recovery marker after a successful View rebuild
        (ScalarStateView C.4.4)."""
        return self._typed_assertions.mark_projection_complete(assertion_ids)

    def fetch_assertion_contributors(self, **kwargs: Any) -> dict[str, Any]:
        """Hydrate bounded assertion provenance for synthetic scalar authority verdicts."""
        return self._typed_assertions.fetch_assertion_contributors(**kwargs)

    def entity_exists(self, uuid: str) -> bool:
        """True if an :Entity with this uuid exists (UUID-global, matching binding semantics) — the
        fail-closed survivor check for the C.4.4 orphan pass."""
        return self._typed_assertions.entity_exists(uuid)

    def namespaces_for_operation(
        self, *, merge_op_id: str, absorbed_uuid: str | None = None
    ) -> list[str]:
        """Namespaces a lifecycle op AFFECTS (its rebind records + assertions still on the absorbed
        uuid) — derives the op's scope for namespace-keyed reconciliation (ScalarStateView C.4.4)."""
        return self._typed_assertions.namespaces_for_operation(
            merge_op_id=merge_op_id, absorbed_uuid=absorbed_uuid)

    def namespaces_for_unmerge(self, *, unmerge_op_id: str, merge_op_id: str) -> list[str]:
        """Namespaces an unmerge affects: the forward merge's surviving rebind records UNION this
        unmerge's own pending/complete reconcile markers. The marker source keeps the namespace
        discoverable after restore deleted the rebind records but rebuild failed (ScalarStateView
        C.4.4)."""
        return self._typed_assertions.namespaces_for_unmerge(
            unmerge_op_id=unmerge_op_id, merge_op_id=merge_op_id)

    def orphaned_assertions(
        self, *, namespaces: list[str] | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Distinct (subject_uuid, namespace) orphan work items in fairness order, optionally
        restricted to a namespace allowlist (ScalarStateView C.4.4). See TypedAssertionRepository."""
        return self._typed_assertions.orphaned_assertions(namespaces=namespaces, limit=limit)

    def mark_orphan_repair_attempted(self, work_items: list[dict[str, Any]], *, at: str) -> int:
        """Stamp orphan_repair_attempted_at on examined (subject_uuid, namespace) orphans, advancing
        the fairness frontier (ScalarStateView C.4.4)."""
        return self._typed_assertions.mark_orphan_repair_attempted(work_items, at=at)

    def scalar_state_service(
        self, *, scalar_history_enabled: bool = False, counting_enabled: bool | None = None,
        count_match: bool | None = None,
    ) -> Any:
        """Build a `ScalarStateService` bound to this adapter's typed-assertion store (fold input) and
        its scalar-state View sink. Used by the C.4.3 perception path to rebuild Views after persist.
        Every fold path builds its service here, so the counting and match fold modes are set once."""
        from menhir.services.scalar_state_service import ScalarStateService
        return ScalarStateService(
            self._typed_assertions, self,
            scalar_history_enabled=scalar_history_enabled,
            counting_enabled=self.counting_enabled if counting_enabled is None else counting_enabled,
            count_match=self.counting_match_enabled if count_match is None else count_match)

    def run_view_projection_repairs(
        self, namespaces: list[str], *, owner_id: str, scalar_history_enabled: bool = False,
        limit: int = 25,
    ) -> dict[str, Any]:
        """One bounded pass over `namespaces`' View projection-repair receipts."""
        from menhir.infrastructure.view_projection_repair import ViewProjectionRepairRepository
        from menhir.services.view_projection_repair import ViewProjectionRepairService
        service = ViewProjectionRepairService(
            ViewProjectionRepairRepository(self.neo4j),
            scalar_rebuilder=self.scalar_state_service(
                scalar_history_enabled=scalar_history_enabled),
        )
        return service.run_pending(owner_id=owner_id, limit=limit, namespaces=namespaces)

    def bootstrap_phase_one(self, *, require_graphiti: bool = False) -> PhaseOneSchemaResult:
        """Apply phase-1 schema fields and indexes in an idempotent manner."""
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_schema import bootstrap_phase_one

            return bootstrap_phase_one(self.neo4j, require_graphiti=require_graphiti)
        queries = get_phase1_bootstrap_queries()
        failures: list[str] = []
        for query in queries:
            try:
                self.neo4j.execute(query)
            except Exception as exc:  # pragma: no cover - external dependency behavior
                failures.append(str(exc))
        return PhaseOneSchemaResult(
            success=len(failures) == 0,
            queries_executed=len(queries),
            failures=failures,
        )

    def retire_obsolete_indexes(self) -> list[str]:
        """Drop RETIRED_INDEXES; return failure messages. Separate from bootstrap_phase_one
        because that is skipped once the required set is online, i.e. on every existing install."""
        if isinstance(self.neo4j, FalkorLiteRepository):
            # Retired Neo4j index names have no native counterpart; never drop Graphiti's
            # label-shared Falkor index to emulate a Neo4j DROP INDEX by name.
            return []
        failures: list[str] = []
        for query in get_retired_index_queries():
            try:
                self.neo4j.execute(query)
            except Exception as exc:  # pragma: no cover - external dependency behavior
                failures.append(str(exc))
        return failures

    def ensure_evidence_lifecycle_schema(self) -> dict[str, Any]:
        """Merge duplicate fences and bring the evidence-lifecycle constraints online (#603).
        Every start; raises EvidenceLifecycleSchemaError when they cannot come online."""
        from menhir.infrastructure.evidence_lifecycle_schema import ensure_evidence_lifecycle_schema
        return ensure_evidence_lifecycle_schema(self.neo4j)

    def ensure_vector_indexes(self) -> dict[str, str]:
        """Create missing similarity-search vector indexes (#574); never raises. Every start, like
        `retire_obsolete_indexes`, so existing installs get them on upgrade."""
        if isinstance(self.neo4j, FalkorLiteRepository):
            return {}
        try:
            dimensions = resolve_vector_dimensions(self.embedding_dimensions, self.neo4j.execute)
        except Exception as exc:  # pragma: no cover - external dependency behavior
            logger.warning("Vector index dimension lookup failed: %s", exc)
            dimensions = None
        return ensure_vector_indexes(self.neo4j.execute, dimensions)

    # -------------------------------------------------------------------------
    # Episode lifecycle delegates → EpisodeRepository
    # -------------------------------------------------------------------------

    def sync_edge_counts(self) -> int:
        return self._consolidation.sync_edge_counts()

    def create_pending_episode(
        self,
        *,
        episode_uuid: str,
        name: str,
        content: str,
        session_id: str,
        user_id: str,
        source: str,
        source_confidence: float,
        diff: str | None = None,
        user_flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str = "default",
        reference_time: datetime | None = None,
        turn_role: str | None = None,
        ingest_key: str | None = None,
        ingest_request_sha256: str | None = None,
        extraction_mode: str | None = None,
    ) -> str:
        ingest_kwargs: dict[str, Any] = {}
        if ingest_key is not None:
            ingest_kwargs["ingest_key"] = ingest_key
            ingest_kwargs["ingest_request_sha256"] = ingest_request_sha256
        if extraction_mode is not None:
            ingest_kwargs["extraction_mode"] = extraction_mode
        return self._episodes.create_pending_episode(
            episode_uuid=episode_uuid,
            name=name,
            content=content,
            session_id=session_id,
            user_id=user_id,
            source=source,
            source_confidence=source_confidence,
            diff=diff,
            user_flagged=user_flagged,
            bootstrap_scope=bootstrap_scope,
            namespace=namespace,
            reference_time=reference_time,
            turn_role=turn_role,
            **ingest_kwargs,
        )

    def find_episode_by_ingest_key(self, ingest_key: str) -> dict | None:
        return self._episodes.find_episode_by_ingest_key(ingest_key)

    def link_episode_admission(
        self, *, episode_uuid: str, turn_evidence_uuid: str, namespace: str | None = None
    ) -> bool:
        return self._episodes.link_episode_admission(
            episode_uuid=episode_uuid,
            turn_evidence_uuid=turn_evidence_uuid,
            namespace=namespace,
        )

    def episode_has_content_embedding(self, episode_uuid: str, model: str | None = None) -> bool:
        """See EpisodeLifecycleRepository.episode_has_content_embedding."""
        return self._episodes.episode_has_content_embedding(episode_uuid, model)

    def set_episode_content_embedding(
        self, episode_uuid: str, embedding: list[float], model: str, *,
        expected_content: str | None = None,
        embedding_input_sha256: str | None = None,
    ) -> bool:
        """See EpisodeLifecycleRepository.set_episode_content_embedding."""
        return self._episodes.set_episode_content_embedding(
            episode_uuid, embedding, model, expected_content=expected_content,
            embedding_input_sha256=embedding_input_sha256,
        )

    def episodic_twin_uuids(self, node_uuid: str) -> list[str]:
        """See EpisodeLifecycleRepository.episodic_twin_uuids."""
        return self._episodes.episodic_twin_uuids(node_uuid)

    def erasure_evidence_uuids(
        self, node_uuid: str, *, caller_namespace: str | None = None
    ) -> list[str]:
        """See EpisodeLifecycleRepository.erasure_evidence_uuids."""
        return self._episodes.erasure_evidence_uuids(node_uuid, caller_namespace=caller_namespace)

    def erase_target_namespace_keys(self, node_uuid: str) -> list[str]:
        """See MemoryQueries.erase_target_namespace_keys."""
        return self._memory_queries.erase_target_namespace_keys(node_uuid)

    # Erasure compensation for enrichment racing an erase (see services/erasure_compensation).
    def episode_erased_by_user(self, episode_uuid: str) -> bool:
        return self._episodes.episode_erased_by_user(episode_uuid)

    def link_erased_twin(self, episode_uuid: str, resolved_episode_uuid: str) -> bool:
        return self._episodes.link_erased_twin(episode_uuid, resolved_episode_uuid)

    def list_erased_twin_compensations(self, limit: int) -> list[dict]:
        return self._episodes.list_erased_twin_compensations(limit)

    def clear_erasure_compensation(self, episode_uuid: str) -> bool:
        return self._episodes.clear_erasure_compensation(episode_uuid)

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        return self._episodes.erasure_compensation_pending(episode_uuid)

    def find_unlinked_erased_twin(self, episode_uuid: str) -> dict:
        return self._episodes.find_unlinked_erased_twin(episode_uuid)

    def list_unlinked_erased_queue_nodes(self, limit: int) -> list[str]:
        return self._episodes.list_unlinked_erased_queue_nodes(limit)

    def mark_compensation_checked(self, episode_uuid: str, outcome: str) -> None:
        self._episodes.mark_compensation_checked(episode_uuid, outcome)

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        """See EpisodeLifecycleRepository.erasure_derived_preview."""
        return self._episodes.erasure_derived_preview(erased_uuids, twin_found=twin_found)

    def scrub_merge_audit_for_episodes(
        self,
        erased_uuids: list[str],
        deleted_entity_uuids: list[str] | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, object]:
        """See MemoryQueries.scrub_merge_audit_for_episodes."""
        return self._memory_queries.scrub_merge_audit_for_episodes(
            erased_uuids, deleted_entity_uuids or [], namespace=namespace)

    def list_episodes_missing_content_embedding(
        self,
        namespace: str | None = None,
        limit: int = 100,
        *,
        after_uuid: str | None = None,
        model: str | None = None,
        ready_only: bool = False,
        settled_only: bool = False,
        max_failures: int | None = None,
    ) -> list[dict[str, Any]]:
        """See EpisodeLifecycleRepository.list_episodes_missing_content_embedding."""
        return self._episodes.list_episodes_missing_content_embedding(
            namespace, limit, after_uuid=after_uuid, model=model, ready_only=ready_only,
            settled_only=settled_only, max_failures=max_failures,
        )

    def record_source_embedding_failures(
        self, episode_uuids: list[str], limit: int | None = None,
    ) -> dict[str, int]:
        """See EpisodeLifecycleRepository.record_source_embedding_failures."""
        return self._episodes.record_source_embedding_failures(episode_uuids, limit)

    def create_evidence_projection(
        self, *, turn_evidence_uuid: str, projection_uuid: str, name: str,
        session_id: str, user_id: str, namespace: str,
    ) -> str | None:
        """See EpisodeLifecycleRepository.create_evidence_projection: a non-recallable episode
        carrying a captured turn's verbatim text, so entities exist in the user's own vocabulary."""
        return self._episodes.create_evidence_projection(
            turn_evidence_uuid=turn_evidence_uuid,
            projection_uuid=projection_uuid,
            name=name,
            session_id=session_id,
            user_id=user_id,
            namespace=namespace,
        )

    def find_pending_evidence_projection_uuid(
        self, *, turn_evidence_uuid: str, namespace: str | None = None
    ) -> str | None:
        """Find a durable pending projection so an admission retry can re-enqueue it."""
        return self._episodes.find_pending_evidence_projection_uuid(
            turn_evidence_uuid=turn_evidence_uuid,
            namespace=namespace,
        )

    def list_pending_episode_uuids(
        self, *, max_attempts: int, limit: int = 100
    ) -> list[str]:
        return self._episodes.list_pending_episode_uuids(
            max_attempts=max_attempts, limit=limit
        )

    def fetch_failed_episode_retry_candidates(
        self, limit: int = 100
    ) -> list[dict[str, Any]]:
        return self._episodes.fetch_failed_episode_retry_candidates(limit)

    def park_failed_episode_retry(self, episode_uuid: str, *, failed_at: str, reason: str) -> bool:
        """See EpisodeLifecycleRepository.park_failed_episode_retry (#925)."""
        return self._episodes.park_failed_episode_retry(
            episode_uuid, failed_at=failed_at, reason=reason
        )

    def fetch_failed_error_signatures(self, limit: int = 25) -> list[dict[str, Any]]:
        """Return FAILED episodes grouped by error text, most common first."""
        return self._episodes.fetch_failed_error_signatures(limit)

    def linked_twin_artifact(self, episode_uuid: str) -> dict[str, Any] | None:
        """See EpisodeLifecycleRepository.linked_twin_artifact (finalize-from-link read)."""
        return self._episodes.linked_twin_artifact(episode_uuid)

    def clear_uncompleted_twin_link(
        self, episode_uuid: str, resolved_episode_uuid: str, *, executor: Any = None
    ) -> bool:
        """See EpisodeLifecycleRepository.clear_uncompleted_twin_link (#905)."""
        return self._episodes.clear_uncompleted_twin_link(
            episode_uuid, resolved_episode_uuid, executor=executor
        )

    def claim_pending_episode(
        self,
        episode_uuid: str,
        *,
        max_attempts: int,
        context_retry_attempts: int | None = None,
        worker_id: str,
        lease_seconds: int,
        reserved_twin_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        extra = {"reserved_twin_uuid": reserved_twin_uuid} if reserved_twin_uuid else {}
        return self._episodes.claim_pending_episode(
            episode_uuid,
            max_attempts=max_attempts,
            context_retry_attempts=context_retry_attempts,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            **extra,
        )

    def mark_episode_ready(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        required_state: str | None = None,
        resolved_episode_uuid: str,
        nodes_touched: int,
        edges_touched: int,
        claim_started_at: Any = None,
        policy_empty_reason: str | None = None,
    ) -> bool:
        extra: dict[str, Any] = {}
        if claim_started_at is not None:
            extra["claim_started_at"] = claim_started_at
        if policy_empty_reason is not None:
            extra["policy_empty_reason"] = policy_empty_reason
        return self._episodes.mark_episode_ready(
            episode_uuid,
            worker_id=worker_id,
            required_state=required_state,
            resolved_episode_uuid=resolved_episode_uuid,
            nodes_touched=nodes_touched,
            edges_touched=edges_touched,
            **extra,
        )

    def mark_episode_ready_with_receipt(
        self,
        episode_uuid: str,
        *,
        worker_id: str,
        claim_started_at: Any,
        twin_uuid: str,
        namespace: str,
        gate_epoch: int,
        capture_id: str | None,
        receipt_fields: dict[str, Any],
        resolved_episode_uuid: str,
        nodes_touched: int,
        edges_touched: int,
        policy_empty_reason: str | None = None,
    ) -> str:
        """``"ready"`` or ``"not_owner"``; raises ``FenceLost`` when an erase intervened."""
        return self._episodes.mark_episode_ready_with_receipt(
            episode_uuid,
            worker_id=worker_id,
            claim_started_at=claim_started_at,
            twin_uuid=twin_uuid,
            namespace=namespace,
            gate_epoch=gate_epoch,
            capture_id=capture_id,
            receipt_fields=receipt_fields,
            resolved_episode_uuid=resolved_episode_uuid,
            nodes_touched=nodes_touched,
            edges_touched=edges_touched,
            policy_empty_reason=policy_empty_reason,
        )

    def mark_episode_failed(
        self,
        episode_uuid: str,
        error: str,
        *,
        worker_id: str | None = None,
        transient_requeue: bool = False,
        claim_started_at: object | None = None,
    ) -> bool:
        return self._episodes.mark_episode_failed(
            episode_uuid,
            error,
            worker_id=worker_id,
            transient_requeue=transient_requeue,
            claim_started_at=claim_started_at,
        )

    def mark_episode_pending(
        self,
        episode_uuid: str,
        *,
        retry_after_s: float = 0.0,
        worker_id: str | None = None,
        transient_requeue: bool = False,
        claim_started_at: object | None = None,
    ) -> bool:
        return self._episodes.mark_episode_pending(
            episode_uuid,
            retry_after_s=retry_after_s,
            worker_id=worker_id,
            transient_requeue=transient_requeue,
            claim_started_at=claim_started_at,
        )

    def fail_transient_exhausted_pending_episodes(
        self, *, transient_max: int = TRANSIENT_RETRY_CAP
    ) -> int:
        return self._episodes.fail_transient_exhausted_pending_episodes(
            transient_max=transient_max
        )

    def create_raw_capture_entity(
        self,
        episode_uuid: str,
        name: str,
        content: str,
        namespace: str,
        session_id: str,
        user_id: str,
        source: str,
        *,
        read_epoch: int | None = None,
    ) -> str | None:
        """Create a raw-capture entity for a failed episode with memorable content.

        The entity is created with minimal metadata, then stamped via the standard
        stamp_ingest_metadata choke point to ensure trust metadata flows correctly.
        """
        from menhir.domain.utils import source_confidence_for
        from menhir.domain.namespace import stamped_namespace

        entity_uuid = self._episodes.create_raw_capture_entity(
            episode_uuid=episode_uuid,
            name=name,
            content=content,
            namespace=namespace,
            session_id=session_id,
            user_id=user_id,
            source=source,
            read_epoch=read_epoch,
        )
        if entity_uuid:
            # Stamp through the standard choke point to ensure trust metadata flows correctly
            try:
                self.stamp_ingest_metadata(
                    node_uuids=[entity_uuid],
                    edge_uuids=[],
                    session_id=session_id,
                    user_id=user_id,
                    source=source,
                    source_confidence=source_confidence_for(source),
                    namespace=stamped_namespace(namespace),
                )
            except (OSError, RuntimeError) as e:
                import logging
                logging.getLogger(__name__).warning(
                    "Failed to stamp raw-capture entity %s: %s",
                    entity_uuid,
                    e,
                )
                # Entity was created but stamping failed — this is a partial failure
                # but we return the UUID so the episode knows a capture was attempted
        return entity_uuid

    def mark_raw_capture_superseded(self, episode_uuid: str) -> bool:
        """Mark raw-capture entities as GONE when repair succeeds."""
        return self._episodes.mark_raw_capture_superseded(episode_uuid)

    def fail_exhausted_pending_episodes(self, *, max_attempts: int) -> int:
        """Mark exhausted PENDING episodes as FAILED.

        No raw-capture copy is written (#662): a FAILED episode stays recallable through the
        source-memory lane, and the repair job embeds it if the ingest step never did.
        """
        return self._episodes.fail_exhausted_pending_episodes(max_attempts=max_attempts)

    def fetch_episode_processing(self, episode_uuid: str) -> dict[str, Any] | None:
        return self._episodes.fetch_episode_processing(episode_uuid)

    def fetch_relevant_pending_episodes(
        self, query: str, limit: int = 3, *, namespace: str | None = None,
        include_session: bool = True, session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._episodes.fetch_relevant_pending_episodes(
            query, limit, namespace=namespace, include_session=include_session, session_id=session_id,
        )

    def fetch_linked_entity_uuids_for_episode(self, episode_uuid: str) -> list[str]:
        return self._episodes.fetch_linked_entity_uuids_for_episode(episode_uuid)

    def fetch_linked_entity_uuids_for_episodes(
        self, episode_uuids: list[str]
    ) -> dict[str, list[str]]:
        return self._episodes.fetch_linked_entity_uuids_for_episodes(episode_uuids)

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Surviving entities linked to an episode as {uuid, name} rows — the post-finalization
        binding candidates for ScalarStateView typed-scalar perception (C.4.3)."""
        return self._episodes.fetch_linked_entities_for_episode(episode_uuid)

    def lookup_entities_by_normalized_names(
        self, namespace: str, spellings: list[str],
    ) -> list[dict[str, str]]:
        """Exact same-namespace :Entity lookup by normalized name spellings — the OPTIONAL repository
        fallback for typed-scalar binding after exact local episode matching fails (C.4.3). Fail-closed
        on nonblank namespace, group_id equality, View exclusion, and blank uuids (see
        EpisodeLifecycleRepository.lookup_entities_by_normalized_names)."""
        return self._episodes.lookup_entities_by_normalized_names(namespace, spellings)

    def ensure_self_entity(self, namespace: str) -> str | None:
        """Idempotently MERGE the canonical per-namespace self :Entity and return its (deterministic)
        uuid — the binding target for first-person typed-scalar assertions (C.4.3 canonical self).

        NON-DESTRUCTIVE. Creates or updates only the canonical target. Pre-existing forks are
        reported, never absorbed; see `EpisodeLifecycleRepository.ensure_self_entity`."""
        return self._episodes.ensure_self_entity(namespace)

    def link_self_tiers(self, namespace: str, *, executor: Any = None) -> bool:
        """Structural INFERRED_VIEW_OF link from anchored self to inferred self, only when both
        exist; see `EpisodeLifecycleRepository.link_self_tiers`."""
        return self._episodes.link_self_tiers(namespace, executor=executor)

    def mark_episode_store_only(
        self, episode_uuid: str, *, worker_id: str, claim_started_at: object | None,
        by_turn_role: bool = False,
    ) -> bool:
        """See `EpisodeLifecycleRepository.mark_episode_store_only`."""
        return self._episodes.mark_episode_store_only(
            episode_uuid, worker_id=worker_id, claim_started_at=claim_started_at,
            by_turn_role=by_turn_role,
        )

    def episode_is_store_only(self, episode_uuid: str) -> bool:
        return self._episodes.episode_is_store_only(episode_uuid)

    def mark_episode_verbatim_skipped(
        self, episode_uuid: str, *, worker_id: str, claim_started_at: object | None,
    ) -> str | None:
        """See `EpisodeLifecycleRepository.mark_episode_verbatim_skipped`."""
        return self._episodes.mark_episode_verbatim_skipped(
            episode_uuid, worker_id=worker_id, claim_started_at=claim_started_at)

    def reenable_verbatim_skips(
        self, *, projection_uuid: str | None = None, limit: int = 100,
    ) -> list[str]:
        """See `EpisodeLifecycleRepository.reenable_verbatim_skips`."""
        return self._episodes.reenable_verbatim_skips(projection_uuid=projection_uuid, limit=limit)

    def detect_self_forks(self, namespace: str) -> list[str]:
        """Read-only inventory of same-named self forks for `namespace`.

        Discovery is deliberately separate from consolidation: this reports what an operator-only,
        journaled migration would have to consider, and mutates nothing."""
        # Derive the target uuid, never MERGE it. `ensure_self_entity` writes -- calling it here
        # would make a census or pre-migration inventory mutate the graph it is inspecting, and
        # the plan requires discovery to be read-only and separable from consolidation.
        return self._episodes.detect_self_forks(
            namespace=namespace,
            self_uuid=self_uuid_for_namespace(namespace),
        )

    def stamp_ingest_metadata(
        self,
        *,
        node_uuids: list[str],
        edge_uuids: list[str],
        session_id: str,
        user_id: str,
        source: str,
        source_confidence: float,
        namespace: str = "default",
        bootstrap_scope: str | None = None,
        belief_commit: str | None = None,
        belief_branch: str | None = None,
        executor: Any = None,
    ) -> PolicyStampResult:
        return self._episodes.stamp_ingest_metadata(
            node_uuids=node_uuids,
            edge_uuids=edge_uuids,
            session_id=session_id,
            user_id=user_id,
            source=source,
            source_confidence=source_confidence,
            namespace=namespace,
            bootstrap_scope=bootstrap_scope,
            belief_commit=belief_commit,
            belief_branch=belief_branch,
            executor=executor,
        )

    def record_retention_sources(
        self,
        *,
        source_episode_uuid: str,
        entity_uuids: list[str],
        namespace: str | None = None,
        executor: Any = None,
    ) -> int:
        return self._episodes.record_retention_sources(
            source_episode_uuid=source_episode_uuid,
            entity_uuids=entity_uuids,
            namespace=namespace,
            executor=executor,
        )

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        """Count nodes in the given graphiti group partition, without deleting anything.

        :TurnEvidence is included here for the same reason it is included in the delete and in
        the pre-erasure capture: these three predicates must name the same set. A dry_run that
        under-reported the blast radius, a capture that missed a subject, and a delete that left
        the node behind were all the same omission.

        Used by the delete_namespace safety gate to report the blast radius before an
        irreversible DETACH DELETE.

        In addition to the ``group_id`` partition (which already covers the namespace-keyed
        :EventConsolidationWatermark cursor) and the scalar/episode namespace rows, counts the
        legacy event log (event-history lane archived): every :TypedEventAssertion in the namespace and every
        :TypedEventAssertionHead that HAS_VERSION to an event assertion in the namespace.
        """
        # Same predicate and subordinate expansion as the delete, so count == deleted.
        # With namespace=None every namespace term is null-false, leaving the group_id partition.
        rows = self.neo4j.execute(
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
        """Per-label counts over the exact set count_namespace counts.

        The label is the first match in NAMESPACE_PRIMARY_LABEL_CASE (a fixed priority list of
        the known labels), falling back to head(labels(n)); never a bare head(labels(n)) for
        known labels, since multi-label nodes make that order arbitrary.
        """
        rows = self.neo4j.execute(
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
        """Map uuid -> namespace for nodes that still exist. Missing uuids are absent.

        Used by the CF-165 lineage backfill. Absence is the load-bearing part: a uuid with no
        row here has no provable namespace, and the backfill must leave it NULL rather than
        guess one.
        """
        wanted = [str(u) for u in uuids if u]
        if not wanted:
            return {}
        rows = self.neo4j.execute(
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
        """Return the uuids in a namespace partition, for capture BEFORE erasure (CF-165).

        Deliberately mirrors ``count_namespace``'s predicate rather than inventing its own: the
        captured set is what a sidecar purge will be keyed on, so it must cover exactly what
        ``delete_namespace`` is about to destroy. If the two predicates drifted, an erasure
        would delete graph nodes whose sidecar content it never recorded a subject for.
        """
        rows = self.neo4j.execute(
            "MATCH (n) WHERE " + NAMESPACE_ERASE_PREDICATE
            + " WITH collect(DISTINCT n) AS direct "
            + NAMESPACE_SUBORDINATES_CALL
            + " UNWIND direct + subs AS n "
            "WITH n WHERE n.uuid IS NOT NULL RETURN DISTINCT n.uuid AS uuid",
            params={"group_id": group_id, "namespace": namespace},
        )
        return [str(r.get("uuid")) for r in (rows or []) if r.get("uuid")]

    def delete_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        """Delete every node in the given graphiti group partition; returns the count.

        The caller is responsible for refusing the default/shared group and for any
        node-count safety gate. Intended for tearing down throwaway/eval namespaces.
        """
        operation_id = uuidlib.uuid4().hex
        logical_namespace = str(namespace or group_id).strip()
        result = self._memory_queries.delete_namespace_with_scalar_cascade(
            group_id, logical_namespace, operation_id=operation_id)
        repair = self.scalar_state_service().repair_pending_deletions(
            operation_id=operation_id, as_of=datetime.now(timezone.utc))
        if repair["failed"]:
            logger.warning(
                "namespace %s deleted with %d scalar projection repair(s) pending retry",
                namespace, len(repair["failed"]),
            )
        return int(result["deleted"])

    def flag_memory(
        self,
        node_uuid: str,
        bootstrap_scope: str | None = None,
        pin_priority: int | None = None,
    ) -> bool:
        """Persist the explicit v1 retention override on a node."""
        return self._memory_queries.flag_memory(
            node_uuid, bootstrap_scope=bootstrap_scope, pin_priority=pin_priority
        )

    def unflag_memory(self, node_uuid: str) -> bool:
        """Remove the explicit user retention override from a node."""
        return self._memory_queries.unflag_memory(node_uuid)

    def promote_memory(self, node_uuid: str) -> bool:
        """Promote a PERSISTENT memory to PROMOTED (operator-curated ground truth, SSOT-08)."""
        return self._memory_queries.promote_memory(node_uuid)

    def retire_memory(
        self, node_uuid: str, *, reason: str = "", retired_by: str = ""
    ) -> dict[str, Any]:
        """Hide a memory from default recall (visibility only); see MemoryQueryRepository."""
        return self._memory_queries.retire_memory(node_uuid, reason=reason, retired_by=retired_by)

    def restore_memory(self, node_uuid: str) -> dict[str, Any]:
        """Undo retire_memory: the memory returns to its prior visibility."""
        return self._memory_queries.restore_memory(node_uuid)

    def delete_memory(self, node_uuid: str) -> bool:
        """Delete a memory/observation, cascade its assertions, and repair scalar projections."""
        return bool(self.delete_memory_detailed(node_uuid)["touched"])

    def delete_memory_detailed(
        self,
        node_uuid: str,
        *,
        erased_uuids: list[str] | None = None,
        deletable_entity_uuids: list[str] | None = None,
        scope_namespace: str | None = None,
    ) -> dict[str, object]:
        """delete_memory returning the full cascade result; erased_uuids spans the whole erasure.

        deletable_entity_uuids: when given, only these single-source entities are deleted (the
        erasure fenced them); any other single-source entity is flagged instead.
        scope_namespace: the caller's namespace; bounds the cleanup when the target is gone.
        """
        operation_id = uuidlib.uuid4().hex
        extra: dict[str, object] = {"erased_uuids": erased_uuids} if erased_uuids else {}
        if deletable_entity_uuids is not None:
            extra["deletable_entity_uuids"] = list(deletable_entity_uuids)
        if scope_namespace:
            extra["scope_namespace"] = scope_namespace
        result = self._memory_queries.delete_memory_with_scalar_cascade(
            node_uuid, operation_id=operation_id, **extra)
        repair = self.scalar_state_service().repair_pending_deletions(
            operation_id=operation_id, as_of=datetime.now(timezone.utc))
        if repair["failed"]:
            logger.warning(
                "memory %s deleted with %d scalar projection repair(s) pending retry",
                node_uuid, len(repair["failed"]),
            )
        return result

    def fetch_candidate_metadata(
        self, node_uuids: list[str]
    ) -> list[dict[str, object]]:
        """Fetch scoring-relevant fields for candidate nodes."""
        return self._memory_queries.fetch_candidate_metadata(node_uuids)

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Sequence[str] | None = None,
    ) -> list[dict[str, object]]:
        """Cypher-bounded +-window adjacent queue :Episodic turns in ``session_id`` (#1057)."""
        return self._memory_queries.get_session_episode_neighbors(
            session_id,
            anchor_uuid,
            window=window,
            namespace=namespace,
            sources=sources,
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
        sources: Sequence[str] | None = None,
        include_retired: bool = False,
    ) -> list[dict[str, object]]:
        """Source-memory lane search over :Episodic content embeddings (read-only)."""
        return self._memory_queries.search_episode_embeddings(
            query_vector, limit=limit, namespace=namespace, model=model,
            subject_uuid=subject_uuid, resolved_only=resolved_only, sources=sources,
            include_retired=include_retired,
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
    ) -> list[dict[str, object]]:
        """Recorded-time page over visible episodes (recall_timeline, read-only)."""
        return self._memory_queries.timeline_page(
            namespace=namespace, subject_uuid=subject_uuid, after=after, before=before,
            window_from=window_from, window_to=window_to, limit=limit,
        )

    def timeline_anchor(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, object] | None:
        """Visible anchor episode for `around` navigation (recall_timeline, read-only)."""
        return self._memory_queries.timeline_anchor(
            uuid=uuid, namespace=namespace, subject_uuid=subject_uuid
        )

    def timeline_facts(
        self, *, episode_uuids: list[str], namespace: str | None
    ) -> dict[str, list[dict[str, object]]]:
        """RELATES_TO facts grouped per episode (recall_timeline, read-only)."""
        return self._memory_queries.timeline_facts(
            episode_uuids=episode_uuids, namespace=namespace
        )

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, object]]:
        """Resolve a subject thread anchor to candidate `{uuid, name}` rows."""
        return self._memory_queries.resolve_timeline_subject(
            subject=subject, namespace=namespace
        )

    def search_assertion_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 50,
        namespaces: list[str] | None = None,
    ) -> list[dict[str, object]]:
        """Observation-lane candidate search over :TypedAssertion embeddings (Phase 4a.2)."""
        return self._memory_queries.search_assertion_embeddings(
            query_vector, limit=limit, namespaces=namespaces
        )

    def fetch_assertion_candidate_metadata(
        self, assertion_ids: list[str]
    ) -> list[dict[str, object]]:
        """Hydrate surfaced :TypedAssertion observations by id (Phase 4a.2 observation lane)."""
        return self._memory_queries.fetch_assertion_candidate_metadata(assertion_ids)

    # Derived re-derive repair (see services/derived_rederive).
    def list_pending_derived_rederive(self, limit: int) -> list[dict]:
        return self._memory_queries.list_pending_derived_rederive(limit)

    def load_derived_rederive_item(self, item_kind: str, item_uuid: str) -> dict | None:
        return self._memory_queries.load_derived_rederive_item(item_kind, item_uuid)

    def apply_derived_rederive(self, **kwargs) -> bool:
        return self._memory_queries.apply_derived_rederive(**kwargs)

    def mark_derived_rederive_status(self, repair_key: str, status: str) -> bool:
        return self._memory_queries.mark_derived_rederive_status(repair_key, status)

    def defer_derived_rederive(self, repair_key: str) -> bool:
        return self._memory_queries.defer_derived_rederive(repair_key)

    def list_embed_pending_derived_rederive(self, limit: int) -> list[dict]:
        return self._memory_queries.list_embed_pending_derived_rederive(limit)

    def requeue_failed_derived_rederive(
        self, cooldown_days: float, limit: int, max_requeues: int
    ) -> list[dict]:
        return self._memory_queries.requeue_failed_derived_rederive(
            cooldown_days, limit, max_requeues
        )

    def record_derived_rederive_embed_failure(
        self, repair_key: str, error_class: str, max_attempts: int
    ) -> str | None:
        return self._memory_queries.record_derived_rederive_embed_failure(
            repair_key, error_class, max_attempts
        )

    def record_derived_rederive_failure(
        self, repair_key: str, error_class: str, max_attempts: int
    ) -> str | None:
        return self._memory_queries.record_derived_rederive_failure(
            repair_key, error_class, max_attempts
        )

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Fetch bi-temporal fact-edge state for candidate nodes, scoped to ``namespace``."""
        return self._memory_queries.fetch_temporal_facts(node_uuids, namespace=namespace)

    def fetch_candidate_fact_edges(
        self, node_uuids: list[str]
    ) -> list[dict[str, object]]:
        """Fetch fact-edge identity (edge uuid + both endpoints) for candidate nodes."""
        return self._memory_queries.fetch_candidate_fact_edges(node_uuids)

    def fetch_candidate_provenance(
        self, node_uuids: list[str]
    ) -> list[dict[str, object]]:
        """Raw per-candidate provenance (SUPPORTED_BY / ANCHORED_TO project / MENTIONS source)."""
        return self._memory_queries.fetch_candidate_provenance(node_uuids)

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None = None
    ) -> list[dict[str, object]]:
        """Raw who-said-it signals (episode sources, first seen, turn ids) per result id."""
        return self._memory_queries.fetch_result_provenance(uuids, namespace)

    def fetch_node_receipts(self, node_uuid: str) -> dict[str, object] | None:
        """Receipts for one node: its MENTIONS source episodes + SUPPORTED_BY evidence + ANCHORED_TO paths."""
        return self._memory_queries.fetch_node_receipts(node_uuid)

    def fetch_adjacency_pairs(
        self,
        candidate_uuids: list[str],
        context_uuids: list[str] | None = None,
        namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Find edges connecting candidates to each other or to context nodes."""
        return self._memory_queries.fetch_adjacency_pairs(
            candidate_uuids, context_uuids, namespace=namespace,
        )

    def touch_retrieved_nodes(self, node_uuids: list[str]) -> int:
        """Update last_accessed for retrieved nodes, return count touched."""
        return self._memory_queries.touch_retrieved_nodes(node_uuids)

    # -------------------------------------------------------------------------
    # Consolidation delegates → ConsolidationRepository
    # -------------------------------------------------------------------------

    def fetch_decay_candidates(
        self,
        freshness: str,
        *,
        min_days_since_accessed: float,
        max_edge_count: int,
        max_sharpness: float | None = None,
    ) -> list[dict[str, object]]:
        return self._consolidation.fetch_decay_candidates(
            freshness,
            min_days_since_accessed=min_days_since_accessed,
            max_edge_count=max_edge_count,
            max_sharpness=max_sharpness,
        )

    def compress_node(
        self,
        node_uuid: str,
        compressed_summary: str,
        *,
        read_content: str | None,
        min_days_since_accessed: float,
        read_summary: str | None = None,
        read_epoch: int | None = None,
        fence_key: str | None = None,
    ) -> bool:
        return self._consolidation.compress_node(
            node_uuid, compressed_summary, read_content=read_content,
            min_days_since_accessed=min_days_since_accessed, read_summary=read_summary,
            read_epoch=read_epoch, fence_key=fence_key,
        )

    def mark_decay_candidates_selected(self, node_uuids: list[str]) -> int:
        return self._consolidation.mark_decay_candidates_selected(node_uuids)

    def fetch_node_freshness(self, node_uuids: list[str]) -> dict[str, str]:
        return self._consolidation.fetch_node_freshness(node_uuids)

    def fetch_rehydration_state(self, node_uuid: str) -> dict[str, object]:
        return self._consolidation.fetch_rehydration_state(node_uuid)

    def complete_rehydration(
        self,
        node_uuid: str,
        updated_content: str | None = None,
        *,
        read_summary: str | None,
        read_base: str | None,
        source_uuids: tuple[str, ...] = (),
        read_epoch: int | None = None,
    ) -> bool:
        return self._consolidation.complete_rehydration(
            node_uuid, updated_content, read_summary=read_summary, read_base=read_base,
            source_uuids=source_uuids, read_epoch=read_epoch,
        )

    def bridge_and_delete(self, node_uuid: str, **gate: Any) -> dict[str, Any]:
        """Delegate; every gate keyword of ``ConsolidationRepository.bridge_and_delete`` is required."""
        return self._consolidation.bridge_and_delete(node_uuid, **gate)

    def decay_delete_gate_passes(self, node_uuid: str, **gate: Any) -> bool:
        return self._consolidation.decay_delete_gate_passes(node_uuid, **gate)

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        """Return high-level graph counts, optionally scoped to one silo (CF-33)."""
        return self._memory_queries.fetch_memory_overview(namespace)

    def fetch_recent_memories(
        self, limit: int = 10, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return the most recently accessed or created memory nodes."""
        return self._memory_queries.fetch_recent_memories(limit, namespace=namespace)

    def fetch_flagged_memories(
        self,
        limit: int = 10,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return explicitly flagged memory nodes for bootstrap context reads."""
        return self._memory_queries.fetch_flagged_memories(
            limit, workspace=workspace, namespace=namespace
        )

    def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        """Return a deterministic version fingerprint for the flagged-memory set."""
        return self._memory_queries.fetch_flagged_memory_bootstrap_version(
            workspace=workspace, namespace=namespace
        )

    def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        """Count the startup pins a bootstrap read selects, keyed by bootstrap scope."""
        return self._memory_queries.fetch_flagged_pin_counts(
            workspace=workspace, namespace=namespace
        )

    def unflag_structural_nodes(self) -> int:
        """One-time cleanup: remove user_flagged from structural graph nodes."""
        return self._memory_queries.unflag_structural_nodes()

    def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Return a single memory node by UUID, optionally restricted to one namespace."""
        return self._memory_queries.fetch_memory_by_uuid(
            node_uuid, namespace=namespace
        )

    def list_namespace_records(
        self,
        namespace: str,
        *,
        kind: str = "memory",
        limit: int = 50,
        after_id: str | None = None,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        """One page of a silo's erasable records of one kind (see MemoryQueryRepository)."""
        return self._memory_queries.list_namespace_records(
            namespace, kind=kind, limit=limit, after_id=after_id, source=source
        )

    def namespace_status(self, namespace: str, *, include_similar: bool) -> dict[str, Any]:
        """Whether a namespace holds any record, and stored spellings it may mean (#671)."""
        return self._memory_queries.namespace_status(namespace, include_similar=include_similar)

    def fetch_memories_by_scope(
        self, scope: str, limit: int = 10, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return memory nodes filtered by scope, optionally restricted to one namespace."""
        return self._memory_queries.fetch_memories_by_scope(
            scope, limit, namespace=namespace
        )

    def fetch_memories_by_type(
        self, memory_type: str, limit: int = 10, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return entity memories filtered by type, optionally restricted to one namespace."""
        return self._memory_queries.fetch_memories_by_type(
            memory_type, limit, namespace=namespace
        )

    def fetch_session_entities(
        self,
        session_id: str | None = None,
        max_age_hours: float = 0,
    ) -> list[dict[str, Any]]:
        return self._consolidation.fetch_session_entities(session_id, max_age_hours)

    def count_persistent_edges(self, node_uuid: str) -> int:
        return self._consolidation.count_persistent_edges(node_uuid)

    def promote_to_persistent(self, node_uuids: list[str]) -> list[str]:
        return self._consolidation.promote_to_persistent(node_uuids)

    def delete_session_nodes(self, node_uuids: list[str]) -> int:
        return self._consolidation.delete_session_nodes(node_uuids)

    def set_demote_ttl(self, node_uuids: list[str], ttl_days: int) -> list[str]:
        return self._consolidation.set_demote_ttl(node_uuids, ttl_days)

    def fetch_ttl_expired_session_uuids(self, session_id: str | None = None) -> list[dict[str, Any]]:
        return self._consolidation.fetch_ttl_expired_session_uuids(session_id)

    def update_sharpness(self, node_uuid: str, sharpness: float) -> bool:
        return self._consolidation.update_sharpness(node_uuid, sharpness)

    def set_conflict(
        self,
        node_uuid_a: str,
        node_uuid_b: str,
        new_group_id: str,
        *,
        initial_status: str = "pending_llm_review",
    ) -> tuple[str, int]:
        return self._consolidation.set_conflict(
            node_uuid_a, node_uuid_b, new_group_id, initial_status=initial_status
        )

    def set_conflict_group_status(self, group_id: str, status: str) -> int:
        return self._consolidation.set_conflict_group_status(group_id, status)

    def set_conflict_member_status(
        self, group_id: str, node_uuid: str, *, from_status: str, to_status: str,
        namespace: str | None = None,
    ) -> bool:
        return self._consolidation.set_conflict_member_status(
            group_id, node_uuid, from_status=from_status, to_status=to_status, namespace=namespace
        )

    def auto_resolve_settled_conflict_group(self, group_id: str) -> list[str]:
        return self._consolidation.auto_resolve_settled_conflict_group(group_id)

    def remove_conflict_member(
        self, group_id: str, node_uuid: str, *, from_status: str,
        resolution_status: str = "false_positive", namespace: str | None = None,
        reviewed_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._consolidation.remove_conflict_member(
            group_id, node_uuid, from_status=from_status,
            resolution_status=resolution_status, namespace=namespace,
            reviewed_uuids=reviewed_uuids,
        )

    def requeue_conflicts_for_llm_review(
        self, *, from_status: str = "unresolved", limit: int = 200,
        namespace: str | None = None,
    ) -> int:
        return self._consolidation.requeue_conflicts_for_llm_review(
            from_status=from_status, limit=limit, namespace=namespace
        )

    # -------------------------------------------------------------------------
    # Episode reset / recovery delegates → EpisodeRepository
    # -------------------------------------------------------------------------

    def reset_stale_enriching_episodes(self, *, max_attempts: int) -> int:
        return self._episodes.reset_stale_enriching_episodes(max_attempts=max_attempts)

    def reset_orphaned_enriching_episodes(self, *, max_attempts: int) -> int:
        return self._episodes.reset_orphaned_enriching_episodes(
            max_attempts=max_attempts
        )

    def force_reset_failed_episode(self, episode_uuid: str) -> bool:
        return self._episodes.force_reset_failed_episode(episode_uuid)

    def force_release_episode_lease(
        self, episode_uuid: str, *, max_attempts: int
    ) -> bool:
        return self._episodes.force_release_episode_lease(
            episode_uuid, max_attempts=max_attempts
        )

    def release_worker_episode_leases(
        self, worker_id: str, *, max_attempts: int
    ) -> int:
        return self._episodes.release_worker_episode_leases(
            worker_id, max_attempts=max_attempts
        )

    def list_episode_processing(
        self,
        *,
        processing_states: list[str] | None = None,
        limit: int = 25,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._episodes.list_episode_processing(
            processing_states=processing_states, limit=limit, namespace=namespace
        )

    def fetch_stale_enriching_episodes(
        self,
        *,
        include_missing_lease: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self._episodes.fetch_stale_enriching_episodes(
            include_missing_lease=include_missing_lease, limit=limit
        )

    def update_episode_processing(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        stage: str | None = None,
        substage: str | None = None,
        progress: float | None = None,
        steps_completed: int | None = None,
        steps_total: int | None = None,
        llm_active_task: str | None = None,
        llm_active_kind: str | None = None,
        llm_active_model: str | None = None,
        llm_active_endpoint: str | None = None,
        clear_llm_active: bool = False,
        heartbeat: bool = True,
    ) -> bool:
        return self._episodes.update_episode_processing(
            episode_uuid,
            worker_id=worker_id,
            stage=stage,
            substage=substage,
            progress=progress,
            steps_completed=steps_completed,
            steps_total=steps_total,
            llm_active_task=llm_active_task,
            llm_active_kind=llm_active_kind,
            llm_active_model=llm_active_model,
            llm_active_endpoint=llm_active_endpoint,
            clear_llm_active=clear_llm_active,
            heartbeat=heartbeat,
        )

    def touch_episode_processing_heartbeat(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        claim_started_at: Any = None,
        lease_seconds: int | None = None,
        max_enrichment_seconds: int | None = None,
    ) -> bool:
        return self._episodes.touch_episode_processing_heartbeat(
            episode_uuid,
            worker_id=worker_id,
            claim_started_at=claim_started_at,
            lease_seconds=lease_seconds,
            max_enrichment_seconds=max_enrichment_seconds,
        )

    def increment_episode_llm_usage(
        self,
        episode_uuid: str,
        *,
        task_delta: int = 1,
        phase: str = "started",
        kind: str | None = None,
        model: str | None = None,
        endpoint: str | None = None,
        task: str | None = None,
        error: str | None = None,
    ) -> bool:
        return self._episodes.increment_episode_llm_usage(
            episode_uuid,
            task_delta=task_delta,
            phase=phase,
            kind=kind,
            model=model,
            endpoint=endpoint,
            task=task,
            error=error,
        )

    def reset_zero_extraction_episodes(self) -> int:
        return self._episodes.reset_zero_extraction_episodes()

    def count_pending_episodes(self, session_id: str | None = None) -> int:
        return self._episodes.count_pending_episodes(session_id)

    def cleanup_orphan_episodes(self, session_id: str | None = None, *, dry_run: bool = False) -> int:
        return self._episodes.cleanup_orphan_episodes(session_id, dry_run=dry_run)

    def fetch_orphan_episode_uuids(self, session_id: str | None = None) -> list[str]:
        return self._episodes.fetch_orphan_episode_uuids(session_id)

    def increment_edge_weight(self, edge_uuid: str) -> bool:
        return self._consolidation.increment_edge_weight(edge_uuid)

    def increment_edge_weights(self, edge_uuids: list[str]) -> int:
        return self._consolidation.increment_edge_weights(edge_uuids)

    def update_edge_facts(self, updates: list[dict[str, str]]) -> int:
        return self._consolidation.update_edge_facts(updates)

    # -------------------------------------------------------------------------
    # Conflict governance delegates → ConsolidationRepository
    # -------------------------------------------------------------------------

    def list_conflict_groups(
        self,
        *,
        status: str | None = "unresolved",
        limit: int = 25,
        namespace: str | None = None,
        created_before: datetime | None = None,
        oldest_first: bool = False,
        include_all_members: bool = False,
    ) -> list[dict[str, Any]]:
        return self._consolidation.list_conflict_groups(
            status=status,
            limit=limit,
            namespace=namespace,
            created_before=created_before,
            oldest_first=oldest_first,
            include_all_members=include_all_members,
        )

    def list_conflict_pairs(
        self,
        *,
        status: str | None = "unresolved",
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        return self._consolidation.list_conflict_pairs(status=status, limit=limit)

    def bridge_edges_for_node(
        self,
        node_uuid: str,
        *,
        namespace: str | None = None,
    ) -> int:
        return self._consolidation.bridge_edges_for_node(
            node_uuid,
            namespace=namespace,
        )

    def bridge_edges_for_nodes(
        self,
        node_uuids: list[str],
        *,
        namespace: str | None = None,
    ) -> int:
        return self._consolidation.bridge_edges_for_nodes(
            node_uuids,
            namespace=namespace,
        )

    def bridge_edges_for_nodes_detailed(
        self,
        node_uuids: list[str],
        *,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self._consolidation.bridge_edges_for_nodes_detailed(
            node_uuids,
            namespace=namespace,
        )

    def estimate_bridges_for_nodes(
        self,
        node_uuids: list[str],
        *,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self._consolidation.estimate_bridges_for_nodes(
            node_uuids,
            namespace=namespace,
        )

    def resolve_conflict_group(
        self,
        conflict_group_id: str,
        action: str,
        *,
        keep_uuid: str | None = None,
        remove_uuid: str | None = None,
        resolution_status: str = "resolved",
        allow_promoted_removal: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self._consolidation.resolve_conflict_group(
            conflict_group_id,
            action,
            keep_uuid=keep_uuid,
            remove_uuid=remove_uuid,
            resolution_status=resolution_status,
            allow_promoted_removal=allow_promoted_removal,
            namespace=namespace,
        )

    # -------------------------------------------------------------------------
    # Structure graph delegates → StructureGraphWriter
    # -------------------------------------------------------------------------

    def begin_structure_scan(self, claim: Any) -> int:
        """Issue an ordering token before reading a project's filesystem."""
        from menhir.infrastructure.structure_write_fence import issue_structure_scan_generation

        return issue_structure_scan_generation(self.neo4j, claim)

    def write_project_structure(
        self,
        scan: Any,
        session_id: str,
        user_id: str,
    ) -> dict[str, int]:
        """Write a project's structure graph, subject to the migration fence.

        THE choke point, and that is why the fence sits here rather than at the four call sites:
        the REST scan path, the deprecated raw-payload path, the background symbol rescan and the
        unattended watcher all arrive through this one method. Guarding the callers instead would
        mean four places to keep in step, and the next writer added would silently miss it.
        """
        from menhir.infrastructure.falkor import FalkorLiteRepository
        from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
        from menhir.infrastructure.structure_write_fence import (
            IdentityClaim, StaleStructureScan, admit_structure_writer,
            lock_structure_project, release_structure_writer,
        )
        from menhir.infrastructure.structure_queries import StructureGraphWriter

        # CF-257. The identity invariant belongs HERE, beside the fence, for the same reason the
        # fence does: this is the one method every structure writer funnels through. Settling
        # identity only in `scan_and_write_project` left the watcher and the deprecated raw path
        # writing id-less nodes -- and a NULL key does not violate a uniqueness constraint, so the
        # invariant eroded silently from zero to 1,816 nodes with both constraints live and no
        # error anywhere. Refusing at the choke point is what makes "every structure node carries
        # an id" a property of the system rather than of one call path.
        #
        # **A populated id is not an authorisation.** This check used to be exactly
        # `if not scan.project_id`, and that admits the stale-transfer race: X settles, Y
        # supersedes X, X's scan finishes minutes later and writes under an identity that no
        # longer owns the directory -- carrying the per-project stale prune into another
        # project's silo. So the id travels as a CLAIM (identity, directory, generation) and is
        # re-validated inside `admit_structure_writer`, in the same statement that registers the
        # writer and under a lock a concurrent transfer must wait for.
        if not getattr(scan, "project_id", None):
            raise ValueError(
                f"Refusing to write structure for {getattr(scan, 'name', '<unknown>')!r} with no "
                "structure_project_id. Callers must settle identity first "
                "(services.project_identity_service.settle_project_identity). An id-less node is "
                "invisible to the composite uniqueness constraint, so it erodes the invariant "
                "without failing."
            )

        # The directory comes from the SCAN, not from the claim. The claim must authorise the
        # directory this payload actually describes, so a settlement that bound some other root
        # fails here rather than being taken on trust.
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
            self.neo4j, label=str(getattr(scan, "name", "") or ""), claim=claim
        )
        try:
            if isinstance(self.neo4j, FalkorLiteRepository):
                return self.neo4j.publish_project(claim, scan, session_id, user_id)

            def _publish(tx: Any) -> dict[str, int]:
                lock_structure_project(tx, claim, scan_generation=int(generation))
                return StructureGraphWriter(tx).write_project(scan, session_id, user_id)

            return self.neo4j.execute_write(_publish)
        finally:
            release_structure_writer(self.neo4j, handle)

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
        """Write one document under the same durable identity fence as a project scan."""
        from menhir.infrastructure.falkor import FalkorLiteRepository
        from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
        from menhir.infrastructure.structure_write_fence import (
            IdentityClaim, admit_structure_writer, lock_structure_project,
            release_structure_writer,
        )
        from menhir.infrastructure.structure_queries import StructureGraphWriter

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
        handle = admit_structure_writer(self.neo4j, label=project, claim=claim)
        try:
            if isinstance(self.neo4j, FalkorLiteRepository):
                StructureGraphWriter(self.neo4j).write_document(
                    file_path, content, project=project, structure_path=structure_path,
                    structure_project_id=str(project_id), session_id=session_id,
                    user_id=user_id, document_type=document_type, claim=claim,
                )
                return

            def _publish_document(tx: Any) -> None:
                lock_structure_project(tx, claim)
                StructureGraphWriter(tx).write_document(
                    file_path, content, project=project, structure_path=structure_path,
                    structure_project_id=str(project_id), session_id=session_id,
                    user_id=user_id, document_type=document_type,
                )

            self.neo4j.execute_write(_publish_document)
        finally:
            release_structure_writer(self.neo4j, handle)

    def get_scan_fingerprint(
        self, project_name: str, *, project_id: str | None = None
    ) -> str | None:
        return self._structure.get_scan_fingerprint(project_name, project_id=project_id)

    def get_beacon_evidence_guard_by_id(self, project_id: str) -> dict[str, Any]:
        return self._structure.get_beacon_evidence_guard_by_id(project_id)

    def list_indexed_repositories(self) -> list[dict[str, str]]:
        return self._structure.list_indexed_repositories()

    def refresh_indexed_binding(
        self, project_name: str, fingerprint: str, commit: str, repository: str, dirty: bool,
        *, claim: Any, scan_generation: int,
    ) -> bool:
        from menhir.infrastructure.falkor import FalkorLiteRepository
        from menhir.infrastructure.structure_queries import StructureGraphWriter
        from menhir.infrastructure.structure_write_fence import (
            admit_structure_writer, lock_structure_project, release_structure_writer,
        )

        handle = admit_structure_writer(self.neo4j, label=project_name, claim=claim)
        try:
            if isinstance(self.neo4j, FalkorLiteRepository):
                return StructureGraphWriter(self.neo4j).refresh_indexed_binding(
                    project_name, fingerprint, commit, repository, dirty,
                    project_id=claim.project_id, claim=claim, scan_generation=scan_generation,
                )

            def _refresh(tx: Any) -> bool:
                lock_structure_project(tx, claim, scan_generation=scan_generation)
                return StructureGraphWriter(tx).refresh_indexed_binding(
                    project_name, fingerprint, commit, repository, dirty,
                    project_id=claim.project_id,
                )

            return self.neo4j.execute_write(_refresh)
        finally:
            release_structure_writer(self.neo4j, handle)

    def get_project_root_path(self, project_name: str) -> str | None:
        return self._structure.get_project_root_path(project_name)

    #: The structure query types this adapter will dispatch (CF-164).
    #:
    #: An ALLOWLIST rather than `getattr(self._structure, f"query_{query_type}")` on the caller's
    #: string. That form exposed every `query_*` method the repository happens to define -- 14 of
    #: them against 13 advertised -- so `contained_repos` and `linked_memories` were reachable and
    #: undocumented. `query_linked_memories` is CF-126's unscoped recall, which made that finding
    #: reachable through a type the boundary does not describe.
    #:
    #: The exposure is not the MCP tool, which dispatches literals through its own `if` chain. It
    #: is `POST /api/internal/backend/query_structure`: `query_structure` is in `_BACKEND_METHODS`
    #: (`api/routes_support.py:601`) and falls to the readonly remainder, and
    #: `backend_runtime_data_ops.query_structure` passes `query_type` straight through.
    #:
    #: Three advertised types are absent because they never reach here -- `projects`,
    #: `orphan_structure_projects` and `documents` are answered upstream in
    #: `backend_runtime_data_ops.query_structure` before this fallthrough.
    STRUCTURE_QUERY_TYPES: frozenset[str] = frozenset({
        "overview",
        "files",
        "imports",
        "tests",
        "endpoints",
        "dependencies",
        "cross_refs",
        "blast_radius",
        "affected_tests",
        "symbols",
        "context",
    })

    def query_structure(self, project: str, query_type: str, **kwargs: Any) -> Any:
        if query_type not in self.STRUCTURE_QUERY_TYPES:
            # Same message and type as before: an unknown type was already a ValueError, and a
            # now-refused-but-existing method must be indistinguishable from a typo, or the error
            # itself enumerates the private surface.
            raise ValueError(f"Unknown structure query type: {query_type}")
        method = getattr(self._structure, f"query_{query_type}", None)
        if method is None:
            raise ValueError(f"Unknown structure query type: {query_type}")
        return method(project, **kwargs)

    def query_documents(
        self, project: str, path_filter: str = "", document_type: str | None = None
    ) -> list[dict[str, str]]:
        """List document entities for a project."""
        return self._structure.query_documents(project, path_filter, document_type)

    def list_structure_projects(self) -> list[dict[str, str]]:
        return self._structure.list_projects()

    def list_orphan_structure_projects(self) -> list[dict[str, Any]]:
        return self._structure.list_orphan_structure_projects()

    # --- personal-memory consolidation (perception) ---
    # Discovery reads role=user :TurnEvidence only. The legacy `user:`-prefixed Episodic fallback
    # was removed (#271, as #95 did for the scalar path).
    def list_dirty_namespaces(self, *, limit: int = 200) -> list[str]:
        return self._turn_evidence.list_dirty_evidence_namespaces(limit=limit)

    def load_user_episodes(self, namespace: str, *, limit: int = 500) -> list[dict[str, Any]]:
        return self._turn_evidence.load_user_evidence(namespace, limit=limit)

    def mark_consolidated(self, namespace: str, *, at: str) -> None:
        self._personal_memory.mark_consolidated(namespace, at=at)

    def list_scalar_dirty_namespaces(
        self, *, perceiver_version: str, limit: int = 200
    ) -> list[str]:
        """Namespaces due for typed-scalar consolidation (ScalarStateView C.4.3) per the independent,
        version-stamped :ScalarConsolidationWatermark cursor — NOT the counter watermark. Dirty when
        never scalar-consolidated, consolidated by a different perceiver_version, or carrying episodes
        beyond the stored cursor.

        Reads canonical role=user :TurnEvidence ONLY — no Episodic `user:`-prefix fallback (issue #95).
        The work-discovery cursor is the SAME :ScalarConsolidationWatermark the legacy path used, so
        existing cursors remain valid."""
        return self._turn_evidence.list_scalar_dirty_evidence_namespaces(
            perceiver_version=perceiver_version, limit=limit)

    def load_next_scalar_batch(
        self, namespace: str, *, perceiver_version: str, limit: int = 500
    ) -> list[dict[str, Any]]:
        """The next bounded page of user :TurnEvidence AFTER the namespace's scalar cursor (C.4.3
        truncation-safe backfill), keyed by `turn_id` as the grounding anchor. Rows carry the same
        shape as the legacy Episodic path: `cursor_at` is the monotonic work-discovery key the caller
        advances the cursor with; `valid_at` is the assertion's world time."""
        return self._turn_evidence.load_next_scalar_evidence_batch(
            namespace, perceiver_version=perceiver_version, limit=limit)

    def advance_scalar_cursor(
        self, namespace: str, *, cursor_at: str, cursor_uuid: str,
        perceiver_version: str, at: str, evaluated: list[dict[str, str]] | None = None,
    ) -> None:
        """Advance the namespace's scalar cursor to the last processed episode's monotonic
        work-discovery key `cursor_at` (C.4.3, NOT world-time). Called only after a batch actually
        ran, so a partial backfill resumes without stranding the tail.

        Uses the SAME :ScalarConsolidationWatermark cursor store the evidence-path discovery/batch
        queries read, so load and advance stay consistent."""
        self._personal_memory.advance_scalar_cursor(
            namespace, cursor_at=cursor_at, cursor_uuid=cursor_uuid,
            perceiver_version=perceiver_version, at=at,
            **({"evaluated": evaluated} if evaluated else {}))

    def evidence_exists(self) -> bool:
        """Whether any user :TurnEvidence exists (scalar visibility gate only; counter discovery
        reads :TurnEvidence unconditionally since #271)."""
        return self._turn_evidence.evidence_exists()

    # --- counting-consolidation cursor (counting lane; never reads past the scalar cursor) ---
    def list_counting_dirty_namespaces(
        self, *, perceiver_version: str, scalar_perceiver_version: str, limit: int = 200,
    ) -> list[str]:
        return self._turn_evidence.list_counting_dirty_evidence_namespaces(
            perceiver_version=perceiver_version,
            scalar_perceiver_version=scalar_perceiver_version, limit=limit)

    def load_next_counting_batch(
        self, namespace: str, *, perceiver_version: str, scalar_perceiver_version: str,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.load_next_counting_evidence_batch(
            namespace, perceiver_version=perceiver_version,
            scalar_perceiver_version=scalar_perceiver_version, limit=limit)

    def advance_counting_cursor(
        self, namespace: str, *, cursor_at: str, cursor_uuid: str,
        perceiver_version: str, at: str, run_id: str, incarnation: str, epoch: int,
    ) -> None:
        self._turn_evidence.advance_counting_cursor(
            namespace, cursor_at=cursor_at, cursor_uuid=cursor_uuid,
            perceiver_version=perceiver_version, at=at,
            run_id=run_id, incarnation=incarnation, epoch=epoch)

    def claim_counting_namespace(
        self, namespace: str, *, run_id: str, lease_seconds: int, now: str,
    ) -> dict[str, Any] | None:
        return self._turn_evidence.claim_counting_namespace(
            namespace, run_id=run_id, lease_seconds=lease_seconds, now=now)

    def renew_counting_claim(
        self, namespace: str, *, run_id: str, incarnation: str, epoch: int,
        lease_seconds: int, now: str,
    ) -> bool:
        return self._turn_evidence.renew_counting_claim(
            namespace, run_id=run_id, incarnation=incarnation, epoch=epoch,
            lease_seconds=lease_seconds, now=now)

    def release_counting_claim(
        self, namespace: str, *, run_id: str, incarnation: str,
        rebuilt_subjects: list[str] | None = None,
    ) -> None:
        self._turn_evidence.release_counting_claim(
            namespace, run_id=run_id, incarnation=incarnation, rebuilt_subjects=rebuilt_subjects)

    def current_version_occurrence_spans(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.current_version_occurrence_spans(
            namespace, turn_ids, perceiver_version=perceiver_version, include_ids=include_ids)

    def prior_version_occurrences(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.prior_version_occurrences(
            namespace, turn_ids, perceiver_version=perceiver_version)

    def retire_prior_version_occurrences(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        run_id: str, incarnation: str, epoch: int,
        keep_ids: list[str] | None = None, promote_ids: list[str] | None = None,
    ) -> list[str]:
        return self._turn_evidence.retire_prior_version_occurrences(
            namespace, turn_ids, perceiver_version=perceiver_version,
            run_id=run_id, incarnation=incarnation, epoch=epoch,
            keep_ids=keep_ids, promote_ids=promote_ids)

    # --- prior-version retirement, scalar + event lanes (#170 D1; reversion_repository) ---
    def scalar_prior_version_rows(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
    ) -> list[dict[str, Any]]:
        return self._reversion.scalar_prior_version_rows(
            namespace, turn_ids, perceiver_rank=perceiver_rank)

    def scalar_current_version_spans(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return self._reversion.scalar_current_version_spans(
            namespace, turn_ids, perceiver_version=perceiver_version, include_ids=include_ids)

    def scalar_owed_subjects(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
    ) -> list[str]:
        return self._reversion.scalar_owed_subjects(
            namespace, turn_ids, perceiver_rank=perceiver_rank)

    def retire_scalar_prior_version(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
        perceiver_version: str, keep_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._reversion.retire_scalar_prior_version(
            namespace, turn_ids, perceiver_rank=perceiver_rank,
            perceiver_version=perceiver_version, keep_ids=keep_ids)

    def mark_counting_flag_state(
        self, namespace: str, *, enabled: bool, at: str, create_only: bool = False,
        match: bool = False,
    ) -> None:
        self._turn_evidence.mark_counting_flag_state(
            namespace, enabled=enabled, at=at, create_only=create_only, match=match)

    def counting_flag_sweep_targets(
        self, *, enabled: bool, namespaces: list[str] | None, limit: int, match: bool = False,
    ) -> list[str]:
        return self._turn_evidence.counting_flag_sweep_targets(
            enabled=enabled, namespaces=namespaces, limit=limit, match=match)

    # ---- unit 4R count decisions -> CountDecisionRepository ----

    def count_occurrences_by_ids(
        self, namespace: str, assertion_ids: list[str], *, perceiver_version: str,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository
        return CountDecisionRepository(self.neo4j).occurrences_by_ids(
            namespace, assertion_ids, perceiver_version=perceiver_version)

    def counted_occurrences_for_subjects(
        self, namespace: str, subject_uuids: list[str], *, limit: int,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository
        return CountDecisionRepository(self.neo4j).counted_occurrences_for_subjects(
            namespace, subject_uuids, limit=limit)

    def related_counted_occurrences(
        self, namespace: str, probes: list[dict[str, Any]], *, limit: int,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository
        return CountDecisionRepository(self.neo4j).related_counted_occurrences(
            namespace, probes, limit=limit)

    def undecided_count_occurrences(
        self, namespace: str, *, perceiver_version: str, limit: int,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository
        return CountDecisionRepository(self.neo4j).undecided_occurrences(
            namespace, perceiver_version=perceiver_version, limit=limit)

    def cosine_related_counted(
        self, namespace: str, probes: list[dict[str, Any]], *, embed_version: str,
        min_cosine: float, per_probe: int,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository
        return CountDecisionRepository(self.neo4j).cosine_related_counted(
            namespace, probes, embed_version=embed_version, min_cosine=min_cosine,
            per_probe=per_probe)

    def redecide_count_occurrences(
        self, namespace: str, *, perceiver_version: str, max_attempts: int, limit: int,
        exclude_run_id: str = "", cooldown_s: int | None = None,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository
        return CountDecisionRepository(self.neo4j).redecide_occurrences(
            namespace, perceiver_version=perceiver_version, max_attempts=max_attempts,
            limit=limit, exclude_run_id=exclude_run_id, cooldown_s=cooldown_s)

    def pending_decision_namespaces(
        self, *, perceiver_version: str, max_attempts: int, limit: int, cooldown_s: int,
    ) -> list[str]:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository
        return CountDecisionRepository(self.neo4j).pending_decision_namespaces(
            perceiver_version=perceiver_version, max_attempts=max_attempts, limit=limit,
            cooldown_s=cooldown_s)

    def record_count_decisions(
        self, namespace: str, decisions: list[dict[str, Any]], *, perceiver_version: str,
        run_id: str, incarnation: str, epoch: int,
        swaps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository
        return CountDecisionRepository(self.neo4j).record_count_decisions(
            namespace, decisions, perceiver_version=perceiver_version,
            run_id=run_id, incarnation=incarnation, epoch=epoch, swaps=swaps)

    def counting_sweep_subjects(
        self, namespace: str, *, limit: int, after: str = "",
    ) -> list[str]:
        return self._turn_evidence.counting_sweep_subjects(namespace, limit=limit, after=after)

    def scalar_claims_for_turns(
        self, namespace: str, turn_ids: list[str], *, limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.scalar_claims_for_turns(namespace, turn_ids, limit=limit)

    # --- selective :TurnEvidence capture (ADR 0001) ---
    def record_turn_evidence(self, **kwargs: Any) -> dict[str, Any]:
        return self._turn_evidence.record_turn_evidence(**kwargs)

    def fetch_turn_evidence(self, turn_id: str) -> dict[str, Any] | None:
        """Fetch one :TurnEvidence node by its turn_id for admission gating."""
        return self._turn_evidence.fetch_by_uuid(turn_id)

    def load_preceding_turn_evidence_context(
        self,
        turn_id: str,
        *,
        namespace: str,
        limit: int = 2,
    ) -> list[dict[str, Any]]:
        """Load adjacent dialogue turns for a bounded relationless-extraction repair.

        ``namespace`` is the CALLER's namespace and is required: `turn_id` is caller-supplied,
        so without it a foreign turn's text reaches this namespace's extraction (CF-236).
        """
        return self._turn_evidence.load_preceding_context(
            turn_id, namespace=namespace, limit=limit
        )

    def load_preceding_turn_evidence_context_with_ids(
        self,
        turn_id: str,
        *,
        namespace: str,
        limit: int = 2,
    ) -> list[tuple[str, str]]:
        """Same selection and order as `load_preceding_turn_evidence_context`, as (turn_id, text).

        The publish fence records these turn ids so the repair context's READ_CONTEXT edges can be
        written in the publish transaction.
        """
        rows = self._turn_evidence.load_preceding_context(
            turn_id, namespace=namespace, limit=limit
        )
        return [(str(row["turn_id"]), str(row["text"])) for row in rows]

    def turn_evidence_stats(self) -> dict[str, Any]:
        return self._turn_evidence.evidence_stats()

    def count_turn_evidence(self, namespace: str) -> int:
        return self._turn_evidence.count_namespace(namespace)

    def fetch_namespace_build_counts(
        self,
        namespace: str,
        submitted_epoch_millis: list[int] | None = None,
        sections: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._build_report.namespace_build_counts(
            namespace, submitted_epoch_millis, sections
        )

    def list_failed_evidence_projections(self, namespace: str) -> list[dict[str, Any]]:
        return self._build_report.failed_evidence_projections(namespace)

    def promote_namespace_scope(self, namespace: str) -> dict[str, Any]:
        return self._build_report.promote_namespace_scope(namespace)

    def purge_turn_evidence(self, namespace: str) -> int:
        """Delete `:TurnEvidence` for a namespace (not covered by group_id-keyed delete_namespace)."""
        return self._turn_evidence.purge_namespace(namespace)

    # --- Hook Center tool/file events (v0): deterministic dirty/stale marking ---
    def record_file_event(self, **kwargs: Any) -> dict[str, Any]:
        return self._tool_events.record_file_event(**kwargs)

    def list_dirty_files(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._tool_events.list_dirty_files(**kwargs)

    def stale_anchored_memories(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._tool_events.stale_anchored_memories(**kwargs)

    def clear_file_dirty(self, **kwargs: Any) -> int:
        return self._tool_events.clear_file_dirty(**kwargs)

    def tool_event_dirty_stats(self, **kwargs: Any) -> dict[str, Any]:
        return self._tool_events.dirty_stats(**kwargs)

    def record_stale_anchor_verification(self, **kwargs: Any) -> dict[str, Any]:
        return self._tool_events.record_stale_anchor_verification(**kwargs)

    def list_stale_anchor_verifications(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._tool_events.list_stale_anchor_verifications(**kwargs)

    def latest_stale_anchor_verifications(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
        return self._tool_events.latest_stale_anchor_verifications(**kwargs)

    # -------------------------------------------------------------------------
    # Structural anchoring delegates
    # -------------------------------------------------------------------------

    def anchor_semantic_to_structural(
        self,
        semantic_uuids: list[str],
        candidate_paths: list[str],
        *,
        anchor_source: str = "narrative_path",
        weight: float = 1.0,
        project_filter: str | list[str] | None = None,
        max_edges: int,
    ) -> int:
        """Resolve file paths and create ANCHORED_TO edges from semantic entities."""
        from menhir.infrastructure.structural_anchoring import (
            resolve_structural_entities,
            create_anchor_edges,
        )

        resolved = resolve_structural_entities(
            self.neo4j, candidate_paths, project_filter
        )
        if not resolved:
            return 0
        structural_uuids = [r["uuid"] for r in resolved]
        return create_anchor_edges(
            self.neo4j,
            semantic_uuids,
            structural_uuids,
            anchor_source=anchor_source,
            weight=weight,
            max_edges=max_edges,
        )

    def find_cross_linked_semantic_entities(
        self, structural_uuids: list[str]
    ) -> list[str]:
        """Find semantic entity UUIDs anchored to the given structural entities."""
        from menhir.infrastructure.structural_anchoring import (
            find_cross_linked_semantic_entities,
        )

        return find_cross_linked_semantic_entities(self.neo4j, structural_uuids)

    # -------------------------------------------------------------------------
    # TODO delegates → TodoRepository
    # -------------------------------------------------------------------------

    def create_todo(
        self,
        *,
        content: str,
        code_ref: str | None = None,
        priority: str = "normal",
        source: str = "claude-code",
        episode_uuid: str | None = None,
        structure_project: str | None = None,
        due_date: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self._todos.create_todo(
            content=content,
            code_ref=code_ref,
            priority=priority,
            source=source,
            episode_uuid=episode_uuid,
            structure_project=structure_project,
            due_date=due_date,
            namespace=namespace,
        )

    def list_todos(
        self, *, status: str = "open", limit: int = 50, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return self._todos.list_todos(status=status, limit=limit, namespace=namespace)

    def get_todo(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        return self._todos.get_todo(uuid, namespace=namespace)

    # -------------------------------------------------------------------------
    # WorkArtifact delegates → WorkArtifactRepository
    # -------------------------------------------------------------------------

    def get_artifact(
        self, artifact_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        return self._work_artifacts.get_artifact(artifact_uuid, namespace=namespace)

    def list_artifacts(
        self,
        *,
        artifact_type: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self._work_artifacts.list_artifacts(
            artifact_type=artifact_type, status=status, namespace=namespace, limit=limit
        )

    def list_artifact_questions(
        self,
        *,
        artifact_uuid: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self._work_artifacts.open_questions(
            artifact_uuid=artifact_uuid, status=status, namespace=namespace, limit=limit
        )

    def get_artifact_relationships(self, artifact_uuid: str) -> dict[str, list[dict[str, Any]]]:
        return self._work_artifacts.artifact_relationships(artifact_uuid)

    def link_artifacts(
        self, source_uuid: str, target_uuid: str, relation: str
    ) -> dict[str, Any]:
        return self._work_artifacts.link_artifacts(source_uuid, target_uuid, relation)

    def supersede_artifact(self, new_uuid: str, old_uuid: str) -> dict[str, Any]:
        return self._work_artifacts.supersede_artifact(new_uuid, old_uuid)

    def transition_artifact_status(
        self, artifact_uuid: str, to_status: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        return self._work_artifacts.transition_status(
            artifact_uuid, to_status, namespace=namespace
        )

    def fetch_artifact_corpus_audit(
        self,
        *,
        repo_path: str,
        repository: str,
        from_commit: str | None = None,
        conflict_limit: int = 25,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Read-only corpus parity summary, with a bounded conflict list.

        The full ledger stays in CLI JSON output. A caller over MCP wants to know
        whether the corpus is in sync and what is wrong, not to receive several
        hundred action records through a chat transport.
        """
        from menhir.services.artifact_reconciliation_service import (
            ArtifactReconciliationService,
        )

        service = ArtifactReconciliationService(self._work_artifacts)
        report = service.audit(
            repo_path, repository=repository, from_commit=from_commit,
            namespace=namespace,
        )
        limit = max(1, min(int(conflict_limit), 100))
        conflicts = report.conflicts
        return {
            "repository": report.repository,
            "observed_commit": report.observed_commit,
            "cursor_commit": report.cursor_commit,
            "evidence_from_commit": report.evidence_from_commit,
            "evidence_base_valid": report.evidence_base_valid,
            "plan_digest": report.plan_digest,
            "counts": dict(report.counts),
            "conflicts": [c.as_dict() for c in conflicts[:limit]],
            "conflicts_truncated": max(0, len(conflicts) - limit),
            "contradictions": [c.as_dict() for c in report.contradictions[:limit]],
        }

    def relocate_artifact_source(
        self,
        *,
        artifact_uuid: str,
        old_path: str,
        new_path: str,
        repository: str | None = None,
        medium: str = "markdown",
        expected_old_integrity: str = "",
        observed_integrity: str = "",
    ) -> dict[str, Any]:
        """Move one source's locator, checked against the artifact that owns it.

        The artifact UUID is not decoration: it is the caller stating which
        record they believe is at the old path. If the path belongs to a
        different artifact, that disagreement is the whole finding, and applying
        the move anyway would silently transplant one document's history onto
        another.
        """
        from datetime import datetime, timezone

        from menhir.domain.artifact_reconciliation import (
            MatchBasis,
            SourceObservation,
        )

        if not (repository or "").strip():
            # The locator key is repository-scoped, so an empty repository can
            # only ever miss. Saying "not found" would send the caller hunting
            # for the path instead of supplying the argument they omitted.
            return {"applied": False, "reason": "repository_required"}

        source_uuid, reason = self._work_artifacts._source_uuid_at_locator(  # noqa: SLF001
            repository, medium, old_path
        )
        if source_uuid is None:
            return {"applied": False, "reason": reason}

        owner = self._work_artifacts.neo4j.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            RETURN a.artifact_uuid AS artifact_uuid
            """,
            {"source_uuid": source_uuid},
        )
        owner_uuid = owner[0].get("artifact_uuid") if owner else None
        if owner_uuid != artifact_uuid:
            return {
                "applied": False,
                "reason": "uuid_locator_disagreement",
                "locator_owner": owner_uuid,
            }

        observation = SourceObservation(
            integrity=observed_integrity or None,
            observed_at=datetime.now(timezone.utc).isoformat(),
            basis=MatchBasis.DECLARED_UUID,
        )
        return self._work_artifacts.relocate_artifact_source(
            source_uuid=source_uuid,
            old_locator={"repository": repository, "path": old_path, "medium": medium},
            new_locator={"repository": repository, "path": new_path, "medium": medium},
            observation=observation,
            expected_integrity=expected_old_integrity or None,
        )

    def reconcile_file_event_source(
        self,
        *,
        path: str,
        operation: str,
        old_path: str | None = None,
        repository: str | None = None,
        after_hash: str | None = None,
        git_commit: str | None = None,
    ) -> dict[str, Any]:
        """Best-effort source reconciliation for one observed file event.

        Returns an outcome rather than raising. Structural dirty marking already
        happened by the time this runs, and a reconciliation refusal must never
        undo it or block the coding tool that reported the change.
        """
        from datetime import datetime, timezone

        from menhir.domain.artifact_reconciliation import (
            MatchBasis,
            SourceObservation,
            medium_for_path,
            route_for_path,
        )

        op = (operation or "").strip().lower()
        route = route_for_path(path)
        medium = medium_for_path(path)
        if route is None or medium is None:
            return {"attempted": False, "reason": "path_is_not_corpus_material"}

        observation = SourceObservation(
            integrity=after_hash or None,
            lane=route.lane,
            observed_commit=git_commit,
            observed_at=datetime.now(timezone.utc).isoformat(),
            basis=MatchBasis.GIT_RENAME if op == "rename" else MatchBasis.EXACT_LOCATOR,
        )
        try:
            if op == "rename" and old_path:
                result = self._work_artifacts.relocate_artifact_source_by_locator(
                    repository=repository or "",
                    medium=medium,
                    old_path=old_path,
                    new_path=path,
                    observation=observation,
                )
            elif op in ("edit", "write"):
                result = self._work_artifacts.refresh_artifact_source_by_locator(
                    repository=repository or "",
                    medium=medium,
                    path=path,
                    observation=observation,
                )
            else:
                # `create` carries no document metadata, so registering from the
                # event alone would mint an identity from a filename. The next
                # audit registers it with the record actually read.
                return {"attempted": False, "reason": f"operation_not_reconciled:{op}"}
        except Exception as exc:  # noqa: BLE001 - fail open, never block the hook
            return {"attempted": True, "applied": False, "reason": f"error:{type(exc).__name__}"}
        return {"attempted": True, **result}

    def supersede_todo(self, old_uuid: str, new_uuid: str) -> dict[str, Any]:
        return self._todos.supersede_todo(old_uuid, new_uuid)

    def resolve_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]:
        return self._todos.resolve_todo(todo_uuid, memory_uuid)

    def reopen_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]:
        return self._todos.reopen_todo(todo_uuid, memory_uuid)

    def link_memory_to_todo(
        self, memory_uuid: str, todo_uuid: str, relation: str
    ) -> dict[str, Any]:
        return self._todos.link_memory_to_todo(memory_uuid, todo_uuid, relation)

    def close_todo(self, uuid: str) -> bool:
        return self._todos.close_todo(uuid)

    def delete_todo(self, uuid: str) -> bool:
        return self._todos.delete_todo(uuid)

    def close_stale_todos(
        self, *, older_than_days: int = 60, dry_run: bool = True, namespace: str | None = None
    ) -> dict[str, Any]:
        return self._todos.close_stale_todos(
            older_than_days=older_than_days, dry_run=dry_run, namespace=namespace
        )

    def list_todos_matching_query(
        self, query: str, *, limit: int = 3, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return self._todos.search_by_query(query, limit=limit, namespace=namespace)

    # -------------------------------------------------------------------------
    # TEMPORAL delegates → TemporalRepository
    # -------------------------------------------------------------------------

    def create_temporal(
        self,
        *,
        content: str,
        target_date: str,
        source: str = "claude-code",
        name: str | None = None,
        flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        turn_evidence_uuid: str | None = None,
    ) -> dict[str, Any]:
        return self._temporal.create_temporal(
            content=content,
            target_date=target_date,
            source=source,
            name=name,
            user_flagged=flagged,
            bootstrap_scope=bootstrap_scope,
            namespace=namespace,
            turn_evidence_uuid=turn_evidence_uuid,
            turn_evidence_repo=self._turn_evidence,
            audit_recorder=self.record_admission_audit,
        )

    def list_temporal_in_window(
        self, *, window_days: int = 30, namespace: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return self._temporal.list_in_window(
            window_days=window_days, namespace=namespace, limit=limit
        )

    def complete_temporal(self, uuid: str) -> bool:
        return self._temporal.complete_temporal(uuid)

    # -------------------------------------------------------------------------
    # CANDIDATE delegates -> CandidateRepository
    # -------------------------------------------------------------------------

    def create_candidate(
        self,
        *,
        content: str,
        source: str,
        cluster_id: str,
        label: str,
        kind: str = "memory",
        candidate_type: str = "other",
        type: str = "SEMANTIC",
        evidence_strength: str = "REPEATED",
        distinct_sessions: int = 0,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | None = None,
        source_confidence: float = 0.5,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self._candidates.create_candidate(
            content=content,
            source=source,
            cluster_id=cluster_id,
            label=label,
            kind=kind,
            candidate_type=candidate_type,
            type=type,
            evidence_strength=evidence_strength,
            distinct_sessions=distinct_sessions,
            first_seen=first_seen,
            last_seen=last_seen,
            notes=notes,
            source_confidence=source_confidence,
            namespace=namespace,
        )

    def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return self._candidates.list_candidates(source=source, limit=limit, namespace=namespace)

    def fetch_candidate(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        return self._candidates.fetch_candidate(uuid, namespace=namespace)

    def promote_candidate(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        name_embedding: list[float] | None = None,
    ) -> bool:
        return self._candidates.promote_candidate(
            uuid, namespace=namespace, name_embedding=name_embedding
        )

    def reject_candidate(self, uuid: str, *, namespace: str | None = None) -> bool:
        return self._candidates.reject_candidate(uuid, namespace=namespace)

    # -------------------------------------------------------------------------
    # L4 ARTIFACT delegates → ArtifactRepository
    # -------------------------------------------------------------------------

    def create_artifact(
        self,
        *,
        artifact_id: str,
        artifact_type: str,
        summary: str,
        source: str,
        status: str,
        body: str = "",
        evidence: list[dict[str, Any]] | None = None,
        anchors: list[str] | None = None,
        source_confidence: float = 0.5,
    ) -> dict[str, Any]:
        return self._artifacts.create_artifact(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            summary=summary,
            source=source,
            status=status,
            body=body,
            evidence=evidence,
            anchors=anchors,
            source_confidence=source_confidence,
        )

    def promote_artifact(self, artifact_id: str, *, trusted_confidence: float = 0.9) -> bool:
        return self._artifacts.promote_artifact(artifact_id, trusted_confidence=trusted_confidence)

    def supersede_l4_artifact(self, old_id: str, new_id: str) -> bool:
        return self._artifacts.supersede_artifact(old_id, new_id)

    def find_artifacts(
        self, *, tokens: list[str] | None = None, anchors: list[str] | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        return self._artifacts.find_artifacts(tokens=tokens, anchors=anchors, limit=limit)

    def fetch_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        return self._artifacts.fetch_artifact(artifact_id)

    # -------------------------------------------------------------------------
    # CORRELATION delegates → CorrelationRepository
    # -------------------------------------------------------------------------

    def create_related_to_edge(
        self,
        source_uuid: str,
        target_uuid: str,
        *,
        similarity: float,
        source: str = "correlation-detected",
    ) -> bool:
        return self._correlation.create_related_to_edge(
            source_uuid, target_uuid, similarity=similarity, source=source,
        )

    # -------------------------------------------------------------------------
    # VIEW delegates → ViewRepository (one supersedable View shape, many kinds)
    #   kind='counter' (QuantState): record/fetch/list/history_counter
    #   kind='timeline'            : record/fetch_timeline
    # -------------------------------------------------------------------------

    def record_counter(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_counter(**kwargs)

    def fetch_counter(self, *, subject: str, counter: str, namespace: str | None = None
                      ) -> dict[str, Any] | None:
        return self._views.fetch_counter(subject=subject, counter=counter, namespace=namespace)

    def list_counters(self, *, namespace: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self._views.list_counters(namespace=namespace, limit=limit)

    def counter_history(self, *, subject: str, counter: str, namespace: str | None = None
                        ) -> list[dict[str, Any]]:
        return self._views.history(subject=subject, counter=counter, namespace=namespace)

    def record_scalar_state(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_scalar_state(**kwargs)

    def fetch_scalar_state(self, **kwargs: Any) -> dict[str, Any] | None:
        return self._views.fetch_scalar_state(**kwargs)

    def fetch_current_scalar_view_for_slot(self, **kwargs: Any) -> dict[str, Any] | None:
        """Slot-keyed current scalar_state View for deterministic recall injection (Phase 4a.4)."""
        return self._views.fetch_current_scalar_view_for_slot(**kwargs)

    def fetch_scalar_authority_contributors(self, **kwargs: Any) -> dict[str, Any]:
        """Bounded labeled provenance for the structured authority layer (Phase 4c/7.J)."""
        # Counting off: occurrence contributors stay hidden on every read (kill switch).
        kwargs.setdefault("include_occurrences", bool(self.counting_enabled))
        return self._views.fetch_scalar_authority_contributors(**kwargs)

    def scalar_view_has_user_foundation(self, **kwargs: Any) -> bool:
        """True if the View's head traces to a declarant='user' :TurnEvidence foundation (G14/10.G)."""
        return self._views.scalar_view_has_user_foundation(**kwargs)

    def newer_subject_assertions(self, **kwargs: Any) -> list[dict[str, Any]]:
        """Newer materializable assertions for one subject and value kind (stale-lead check)."""
        return self._views.newer_subject_assertions(**kwargs)

    def draw_scalar_state_provenance_edges(self, **kwargs: Any) -> dict[str, int]:
        """Draw a scalar_state View's CURRENT_ANCHOR/CONTRIBUTED_TO/SUPERSEDED_ANCHOR edges (Phase 3).

        REQUIRED: `scalar_state_service()` injects THIS adapter as the View sink, and
        ScalarStateService.rebuild_scalar_state only draws edges when
        `hasattr(self._views, "draw_scalar_state_provenance_edges")`. Without this passthrough the guard
        is False and the edges are SILENTLY skipped in the production consolidation path (they were only
        ever drawn by tests that injected a ViewRepository directly), so a View can never trace to its
        anchor and the G14/10.G foundation gate can never let it lead."""
        return self._views.draw_scalar_state_provenance_edges(**kwargs)

    def assertions_have_user_foundation(self, **kwargs: Any) -> bool:
        """True if any given assertion has a declarant='user' :TurnEvidence FOUNDS (G13 expiry basis)."""
        return self._views.assertions_have_user_foundation(**kwargs)

    def list_scalar_state_views(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._views.list_scalar_state_views(**kwargs)

    def retire_scalar_state(self, **kwargs: Any) -> bool:
        return self._views.retire_scalar_state(**kwargs)

    def retire_counters_superseded_by_scalar(self, *, namespace: str) -> int:
        return self._views.retire_counters_superseded_by_scalar(namespace=namespace)

    # --- scalar_history (advisory ordered assertion history per slot) ---

    def record_scalar_history(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_scalar_history(**kwargs)

    def fetch_scalar_history(self, **kwargs: Any) -> dict[str, Any] | None:
        return self._views.fetch_scalar_history(**kwargs)

    def list_scalar_history_views(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._views.list_scalar_history_views(**kwargs)

    def list_recall_visible_scalar_history_views(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._views.list_recall_visible_scalar_history_views(**kwargs)

    def list_scalar_history_views_for_namespace(
        self, **kwargs: Any
    ) -> list[dict[str, Any]]:
        return self._views.list_scalar_history_views_for_namespace(**kwargs)

    def retire_scalar_history(self, **kwargs: Any) -> bool:
        return self._views.retire_scalar_history(**kwargs)

    def draw_scalar_history_entries(self, **kwargs: Any) -> dict[str, int]:
        return self._views.draw_scalar_history_entries(**kwargs)

    def list_scalar_history_entries(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("include_occurrences", bool(self.counting_enabled))  # kill switch
        return self._views.list_scalar_history_entries(**kwargs)

    def record_timeline(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_timeline(**kwargs)

    def fetch_timeline(self, *, subject: str, namespace: str | None = None
                       ) -> dict[str, Any] | None:
        return self._views.fetch_timeline(subject=subject, namespace=namespace)

    def list_views(self, *, kind: str | None = None, namespace: str | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
        return self._views.list_views(kind=kind, namespace=namespace, limit=limit)

    # --- Metric class (operator-only instrumentation; :Metric label, Metric plan A3) ---

    def record_metric(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_metric(**kwargs)

    def fetch_metric(self, *, subject: str, counter: str, namespace: str | None = None
                     ) -> dict[str, Any] | None:
        return self._views.fetch_metric(subject=subject, counter=counter, namespace=namespace)

    def fetch_metric_state(self, *, view_key: str) -> dict[str, Any] | None:
        return self._views.fetch_metric_state(view_key=view_key)

    def metric_history(self, *, subject: str, counter: str, namespace: str | None = None
                       ) -> list[dict[str, Any]]:
        return self._views.metric_history(subject=subject, counter=counter, namespace=namespace)

    def list_metrics(self, *, namespace: str | None = None, source: str | None = None,
                     current_only: bool = True, limit: int = 100) -> list[dict[str, Any]]:
        return self._views.list_metrics(
            namespace=namespace, source=source, current_only=current_only, limit=limit
        )

    def record_admission_audit(
        self, *, subject: str, namespace: str | None = None,
        requested_source: str = "", effective_source: str = "",
        granted: bool = False, turn_evidence_uuid: str | None = None,
        reason: str = "", source: str = "admission_gate", source_confidence: float = 0.6,
    ) -> dict[str, Any]:
        """Record an admission verdict audit row via View storage.

        All of one subject's verdicts share a view key, so concurrent denials race on its
        compare-and-set (#604). The audit is append-shaped, so a lost race re-reads and retries,
        with jittered backoff, until it lands or the attempt cap or time budget runs out.

        One call is one verdict and one record (#622); its retries share ``verdict_id``.
        """
        from menhir.infrastructure.view_write_repository import ViewWriteConflict

        verdict_id = uuidlib.uuid4().hex
        deadline = time.monotonic() + _ADMISSION_AUDIT_BUDGET_S
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._views.record(
                    "admission_audit",
                    subject=subject,
                    namespace=namespace,
                    source=source,
                    source_confidence=source_confidence,
                    requested_source=requested_source,
                    effective_source=effective_source,
                    granted=granted,
                    turn_evidence_uuid=turn_evidence_uuid,
                    reason=reason,
                    verdict_id=verdict_id,
                )
            except ViewWriteConflict:
                if attempt >= _ADMISSION_AUDIT_MAX_ATTEMPTS or time.monotonic() >= deadline:
                    raise
            # An erasure of the turn retires every audit view naming it and strips the id. The
            # version we lost to may be that retired view, so a retry must not write the id back.
            if turn_evidence_uuid and self.fetch_turn_evidence(turn_evidence_uuid) is None:
                turn_evidence_uuid = None
            logger.debug("Admission audit lost a concurrent write; retry %d", attempt)
            _sleep(random.uniform(0, min(0.2, 0.005 * 2 ** attempt)))

    def merge_entity(
        self,
        survivor_uuid: str,
        absorbed_uuid: str,
        *,
        similarity: float,
        operation_id: str | None = None,
        expected_fact_uuids: list[str] | None = None,
    ) -> dict[str, int]:
        return self._correlation.merge_entity(
            survivor_uuid, absorbed_uuid, similarity=similarity, operation_id=operation_id,
            expected_fact_uuids=expected_fact_uuids,
        )

    def correlation_exists(self, uuid_a: str, uuid_b: str) -> bool:
        return self._correlation.correlation_exists(uuid_a, uuid_b)

    def fetch_entity_merge_metadata(self, uuids: list[str]) -> list[dict[str, Any]]:
        return self._correlation.fetch_entity_merge_metadata(uuids)

    def check_ineligible_node_veto(self, survivor_uuid: str, absorbed_uuid: str) -> bool:
        return self._correlation.check_ineligible_node_veto(survivor_uuid, absorbed_uuid)

    def evaluate_merge_eligibility(self, survivor_uuid: str, absorbed_uuid: str) -> Any:
        return self._correlation.evaluate_merge_eligibility(survivor_uuid, absorbed_uuid)

    def capture_merge_snapshot(
        self, survivor_uuid: str, absorbed_uuid: str, *, similarity: float | None = None
    ) -> dict[str, Any]:
        return self._correlation.capture_merge_snapshot(
            survivor_uuid, absorbed_uuid, similarity=similarity
        )

    def fetch_merge_state(self, survivor_uuid: str, absorbed_uuid: str) -> dict[str, Any]:
        return self._correlation.fetch_merge_state(survivor_uuid, absorbed_uuid)

    def fetch_survivor_properties(self, survivor_uuid: str) -> dict[str, Any] | None:
        return self._correlation.fetch_survivor_properties(survivor_uuid)

    def peers_exist(self, uuids: list[str]) -> set[str]:
        return self._correlation.peers_exist(uuids)

    def restore_merge_snapshot(self, **kwargs: Any) -> dict[str, Any]:
        return self._correlation.restore_merge_snapshot(**kwargs)

    def capture_node_state(self, uuid: str) -> dict[str, Any] | None:
        return self._correlation.capture_node_state(uuid)

    def delete_entities_returning_uuids(
        self,
        node_uuids: list[str],
        *,
        require_scope: str | None = None,
        protect_retention: bool = False,
        require_expired_ttl: bool = False,
    ) -> list[str]:
        return self._consolidation.delete_entities_returning_uuids(
            node_uuids,
            require_scope=require_scope,
            protect_retention=protect_retention,
            require_expired_ttl=require_expired_ttl,
        )

    def newly_unreferenced_evidence(self, node_uuids: list[str]) -> list[str]:
        return self._consolidation.newly_unreferenced_evidence(node_uuids)

    def check_co_mention_veto(self, uuid_a: str, uuid_b: str) -> bool:
        return self._correlation.check_co_mention_veto(uuid_a, uuid_b)

    def fetch_pair_name_embeddings(
        self, uuid_a: str, uuid_b: str,
    ) -> tuple[list[float] | None, list[float] | None]:
        return self._correlation.fetch_pair_name_embeddings(uuid_a, uuid_b)

    def check_anchor_project_veto(self, uuid_a: str, uuid_b: str) -> bool:
        return self._correlation.check_anchor_project_veto(uuid_a, uuid_b)
