"""Adapter layer that hides graph-storage internals from policy services.

This module is a thin facade: all operations are delegated to focused
sub-repositories defined in the neighbouring modules.

Sub-repositories:
- ``EpisodeRepository``       -- episode_repository.py
- ``ConsolidationRepository`` -- consolidation_queries.py
- ``MemoryQueryRepository``   -- memory_queries.py

The delegate methods live in the ``memory_graph_adapter_<topic>`` mixin
modules; this facade owns the dataclass fields, backend wiring, schema
bootstrap, and the admission-audit writer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend
    from menhir.infrastructure.publish_fence import GateFence
    from menhir.extensions import RuntimeExtensions
    from menhir.infrastructure.view_repository import ViewRepository

import logging
import random
import time
from collections.abc import Mapping
from dataclasses import (
    dataclass,
    field,
)
from typing import Any

import uuid as uuidlib
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.publish_fence import NEW_TEXT
from menhir.infrastructure.view_models import ViewKind
from menhir.infrastructure.episode_repository import (
    PolicyStampResult,
    is_context_window_error_text,
    is_recoverable_context_window_error,
)
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.schema import PhaseOneSchemaResult
from menhir.infrastructure.vector_indexes import VectorIndexCatalog

from menhir.infrastructure.memory_graph_adapter_episode_intake import EpisodeIntakeMixin
from menhir.infrastructure.memory_graph_adapter_episode_pending import (
    PendingEpisodeMixin,
)
from menhir.infrastructure.memory_graph_adapter_episode_links import EpisodeLinksMixin
from menhir.infrastructure.memory_graph_adapter_memory_queries import MemoryQueryMixin
from menhir.infrastructure.memory_graph_adapter_consolidation import ConsolidationMixin
from menhir.infrastructure.memory_graph_adapter_episode_reset import EpisodeResetMixin
from menhir.infrastructure.memory_graph_adapter_conflicts import ConflictGovernanceMixin
from menhir.infrastructure.memory_graph_adapter_structure import StructureMixin
from menhir.infrastructure.memory_graph_adapter_personal import PersonalMemoryMixin
from menhir.infrastructure.memory_graph_adapter_counting import CountingMixin
from menhir.infrastructure.memory_graph_adapter_turn_evidence import TurnEvidenceMixin
from menhir.infrastructure.memory_graph_adapter_tool_events import ToolEventsMixin
from menhir.infrastructure.memory_graph_adapter_work_artifacts import WorkArtifactsMixin
from menhir.infrastructure.memory_graph_adapter_temporal_candidates import (
    TemporalCandidateMixin,
)
from menhir.infrastructure.memory_graph_adapter_l4_artifacts import L4ArtifactMixin
from menhir.infrastructure.memory_graph_adapter_views import ViewMixin
from menhir.infrastructure.memory_graph_adapter_merge import MergeMixin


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
class MemoryGraphAdapter(
    EpisodeIntakeMixin,
    PendingEpisodeMixin,
    EpisodeLinksMixin,
    MemoryQueryMixin,
    ConsolidationMixin,
    EpisodeResetMixin,
    ConflictGovernanceMixin,
    StructureMixin,
    PersonalMemoryMixin,
    CountingMixin,
    TurnEvidenceMixin,
    ToolEventsMixin,
    WorkArtifactsMixin,
    TemporalCandidateMixin,
    L4ArtifactMixin,
    ViewMixin,
    MergeMixin,
):
    """Thin façade over graph storage; delegates to focused sub-repositories."""

    neo4j: Neo4jRepository | GraphBackend
    _views: ViewRepository = field(init=False, repr=False)
    # keyword-only dataclass field (a same-named property would clobber the init default)
    counting_enabled: bool = field(default=False, kw_only=True)
    #: The configured embedder's dimension, for creating vector indexes (#574); None = infer.
    embedding_dimensions: int | None = field(default=None, kw_only=True)
    # unit 4R: counted Views fold by count decision; only effective with counting on.
    counting_match_enabled: bool = field(default=True, kw_only=True)
    # Whether rebuilt history Views are shown in recall, for callers that don't say (#1919).
    scalar_history_enabled: bool = field(default=False, kw_only=True)
    extensions: RuntimeExtensions | None = field(default=None, kw_only=True, repr=False)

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
    #: and explicitly classified as readonly in `api/routes_support_admin.py`, and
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

    @property
    def view_kinds(self) -> Mapping[str, ViewKind] | None:
        return self.extensions.view_kinds if self.extensions else None

    def __post_init__(self) -> None:
        from menhir.infrastructure.graph_backend import build_graph_backend

        self._backend = build_graph_backend(self.neo4j)
        self.neo4j = self._backend.store
        self._memory_queries = self._backend.memory_queries(vector_catalog=VectorIndexCatalog())
        self._episodes = self._backend.episodes()
        self._consolidation = self._backend.consolidation()
        self._correlation = self._backend.correlations()
        self._structure = self._backend.structure()
        self._todos = self._backend.todos()
        self._temporal = self._backend.temporal()
        self._candidates = self._backend.candidates()
        # _artifacts is the L4 institutional loop (Decision/Failure/Incident);
        # _work_artifacts is the engineering-document model. Different classes
        # answering different questions -- see domain/work_artifact.py.
        self._artifacts = self._backend.artifacts()
        self._work_artifacts = self._backend.work_artifacts()
        from menhir.extensions import resolve_graph_extensions

        self.extensions = resolve_graph_extensions(self.extensions, bind=True)
        self._views = self._backend.views(extensions=self.extensions)
        self._personal_memory = self._backend.personal_memory()
        self._turn_evidence = self._backend.turn_evidence()
        self._build_report = self._backend.build_reports()
        self._tool_events = self._backend.tool_events()
        self._typed_assertions = self._backend.typed_assertions()
        self._reversion = self._backend.reversion()
        self._count_decisions = self._backend.count_decisions()

    @property
    def backend(self) -> GraphBackend:
        """Selected GraphBackend instance backing this adapter."""
        return self._backend

    # -------------------------------------------------------------------------
    # Schema bootstrap (stays here — uses SHOW INDEXES admin query)
    # -------------------------------------------------------------------------

    def phase_one_schema_ready(self, *, require_graphiti: bool = True, schema_only: bool = False) -> bool:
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
        options = {"schema_only": True} if schema_only else {}
        return self._backend.phase_one_schema_ready(require_graphiti=require_graphiti, **options)

    def phase_one_constraint_duplicates(self) -> dict[str, int]:
        """Per required uniqueness constraint, how many values are held by more than one node.

        Diagnostic for a refused startup (#742): a CREATE CONSTRAINT over duplicate values fails,
        so the count tells the operator what to repair. Only nonzero counts are returned.
        """
        return self._backend.phase_one_constraint_duplicates()

    def scalar_state_schema_ready(self) -> bool:
        """Return True when the ScalarStateView typed-assertion DDL is online. Feature-scoped: a
        deploy with `enable_scalar_state` should gate on this in addition to phase_one. These
        constraints/indexes are ACTIVATION-created (via `activate_scalar_state`, behind the
        identity-version gate) — NOT created by `bootstrap_phase_one` — and are excluded from
        PHASE_ONE_REQUIRED_INDEXES. So this returns False until activation has run successfully."""
        return self._backend.scalar_state_schema_ready()

    def activate_scalar_state(self) -> dict[str, Any]:
        """Gated scalar-state activation (ScalarStateView Piece C.3). Refuses over a legacy store
        (raising ScalarStateActivationError from the typed-assertion repo) and otherwise brings the
        source_key-anchored typed-assertion DDL online. This is the ONLY path that creates the
        SCALAR_STATE_REQUIRED_INDEXES — they are deliberately excluded from bootstrap_phase_one so
        the identity space is never established silently over mixed identities. C.4 calls this when
        `enable_scalar_state` is set, in addition to (not instead of) bootstrap_phase_one."""
        return self._typed_assertions.activate_scalar_state()

    def read_gate_fence(self, namespace: str | None) -> GateFence:
        """The erase epoch and open-erase count of ``namespace``'s fence (ADR 0028). Read it before
        loading the text a write will copy, and pass the epoch to that write."""
        return self._backend.read_gate_fence(normalize_namespace(namespace))

    def record_typed_assertion(self, assertion: Any, *, read_epoch: int) -> dict[str, Any]:
        """Persist one durable :TypedAssertion (ScalarStateView Piece C.1 store). Delegates to the
        typed-assertion repository; used by the C.4.3 typed-scalar perception path AFTER activation.
        Raises ``CopyFenced`` when an erase forbids the write."""
        return self._typed_assertions.record_assertion(assertion, read_epoch=read_epoch)

    def pending_advisory_assertions(
        self, *, namespaces: list[str] | None = None, limit: int = 200,
        assertion_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Current :TypedAssertion rows needing binding repair — binding_pending advisories OR
        projection_pending (bound, View not yet rebuilt) — in fairness order (unattempted-first, then
        least-recently attempted), optionally restricted to a namespace allowlist under one global
        limit (ScalarStateView C.4.4). See TypedAssertionRepository."""
        return self._typed_assertions.pending_advisory_assertions(
            namespaces=namespaces, limit=limit, assertion_ids=assertion_ids)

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

    def namespaces_for_split(
        self, *, split_op_id: str, original_uuid: str, source_keys: list[str]
    ) -> list[str]:
        """Namespaces a split affects: its rebind rows UNION claims on the original for its keys."""
        return self._typed_assertions.namespaces_for_split(
            split_op_id=split_op_id, original_uuid=original_uuid, source_keys=source_keys)

    def namespaces_for_split_undo(
        self, *, undo_op_id: str, split_op_id: str, new_uuid: str
    ) -> list[str]:
        """Namespaces a split undo affects: S's rows UNION U's rows UNION claims on the new uuid."""
        return self._typed_assertions.namespaces_for_split_undo(
            undo_op_id=undo_op_id, split_op_id=split_op_id, new_uuid=new_uuid)

    def rebind_split_assertions(
        self, *, original_uuid: str, new_uuid: str, split_op_id: str,
        source_keys: list[str], namespace: str | None = None,
    ) -> dict[str, Any]:
        """Move this split's source-keyed claims onto N while N is still its node; fence-closed."""
        return self._typed_assertions.rebind_split_assertions(
            original_uuid=original_uuid, new_uuid=new_uuid, split_op_id=split_op_id,
            source_keys=source_keys, namespace=namespace)

    def split_claim_state(
        self, *, original_uuid: str, new_uuid: str, split_op_id: str,
        source_keys: list[str], namespace: str | None = None,
    ) -> dict[str, Any]:
        """Whether N still exists for this split and how many keyed claims are stranded elsewhere."""
        return self._typed_assertions.split_claim_state(
            original_uuid=original_uuid, new_uuid=new_uuid, split_op_id=split_op_id,
            source_keys=source_keys, namespace=namespace)

    def split_rebound_source_keys(self, split_op_id: str) -> list[str]:
        """Distinct sorted source_keys this split journaled as rebound."""
        return self._typed_assertions.split_rebound_source_keys(split_op_id)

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
        self, *, scalar_history_enabled: bool | None = None,
        counting_enabled: bool | None = None, count_match: bool | None = None,
    ) -> Any:
        """Build a `ScalarStateService` bound to this adapter's typed-assertion store (fold input) and
        its scalar-state View sink. Used by the C.4.3 perception path to rebuild Views after persist.
        Every fold path builds its service here, so the history, counting
        and match modes are set once."""
        from menhir.services.scalar_state_service import ScalarStateService
        return ScalarStateService(
            self._typed_assertions, self,
            scalar_history_enabled=(self.scalar_history_enabled
                                    if scalar_history_enabled is None else scalar_history_enabled),
            counting_enabled=self.counting_enabled if counting_enabled is None else counting_enabled,
            count_match=self.counting_match_enabled if count_match is None else count_match)

    def run_view_projection_repairs(
        self, namespaces: list[str], *, owner_id: str,
        scalar_history_enabled: bool | None = None, limit: int = 25,
    ) -> dict[str, Any]:
        """One bounded pass over `namespaces`' View projection-repair receipts."""
        from menhir.services.view_projection_repair import ViewProjectionRepairService
        service = ViewProjectionRepairService(
            self._backend.view_projection_repairs(),
            scalar_rebuilder=self.scalar_state_service(
                scalar_history_enabled=scalar_history_enabled),
        )
        return service.run_pending(owner_id=owner_id, limit=limit, namespaces=namespaces)

    def bootstrap_phase_one(self, *, require_graphiti: bool = False, schema_only: bool = False) -> PhaseOneSchemaResult:
        """Apply phase-1 schema fields and indexes in an idempotent manner."""
        options = {"schema_only": True} if schema_only else {}
        return self._backend.bootstrap_phase_one(require_graphiti=require_graphiti, **options)

    def retire_obsolete_indexes(self) -> list[str]:
        """Drop RETIRED_INDEXES; return failure messages. Separate from bootstrap_phase_one
        because that is skipped once the required set is online, i.e. on every existing install."""
        return self._backend.retire_obsolete_indexes()

    def ensure_evidence_lifecycle_schema(self) -> dict[str, Any]:
        """Merge duplicate fences and bring the evidence-lifecycle constraints online (#603).
        Every start; raises EvidenceLifecycleSchemaError when they cannot come online."""
        return self._backend.ensure_evidence_lifecycle_schema()

    def ensure_vector_indexes(self) -> dict[str, str]:
        """Create missing similarity-search vector indexes (#574); never raises. Every start, like
        `retire_obsolete_indexes`, so existing installs get them on upgrade."""
        return self._backend.ensure_vector_indexes(
            embedding_dimensions=self.embedding_dimensions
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

        The row is not copied from a memory (``NEW_TEXT``). While its namespace lists an erase the
        write raises ``CopyFenced``, which is not retried here.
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
                    read_epoch=NEW_TEXT,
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
