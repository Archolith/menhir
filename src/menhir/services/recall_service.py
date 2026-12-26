"""Recall service facade over focused policy, support, and pipeline modules."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from menhir.domain.recall import QueryPreset, RecallResult
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
# Compatibility exports for legacy in-repo consumers; implementations live in recall_policies.
from menhir.services.recall_policies import (
    FILE_LINKED_BASELINE_SIMILARITY as FILE_LINKED_BASELINE_SIMILARITY,
    _blend_oracle_order as _blend_oracle_order,
    _build_temporal_facts as _build_temporal_facts,
    _filter_to_current_beliefs as _filter_to_current_beliefs,
    _oracle_similarity as _oracle_similarity,
)
from menhir.services.recall_pipeline import run_recall, run_recall_history
from menhir.services.recall_pipeline_core import _PROGRAMMING_ERRORS
from menhir.services.recall_support import RecallSupportMixin
from menhir.services.scheduler_protocols import LifecycleServiceProtocol
from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX as GRAPHITI_RRF_DUAL_METHOD_MAX,
    MIN_SIMILARITY_THRESHOLD as MIN_SIMILARITY_THRESHOLD,
    ScoringService,
)
from menhir.services.timeline_service import run_recall_timeline

if TYPE_CHECKING:
    from menhir.core.bootstrap import UnavailableGraphitiClient
    from menhir.services.ingest_service import IngestService


@dataclass
class RecallService(RecallSupportMixin):
    """Orchestrates search, scoring, ranking, and access updates.

    Bare construction is conservative. Runtime and hook bootstraps explicitly
    supply deployment settings rather than enabling these lanes here.
    """

    graphiti_client: GraphitiClient | UnavailableGraphitiClient
    graph_adapter: MemoryGraphAdapter
    scoring_service: ScoringService
    ingest_service: IngestService | None = None
    lifecycle_service: LifecycleServiceProtocol | None = None
    #: The scalar View authority lane. It hides no older fact while HIDE_REPLACED_MEMORIES is off (#1672).
    scalar_view_authority_enabled: bool = False
    #: MENHIR_ENTITY_PROFILE_RECALL: carry the stored entity kind into candidate metadata/results; off.
    entity_profile_recall_enabled: bool = False
    #: True: scalar_history Views form an advisory recall lane; False: excluded (real rollback).
    scalar_history_enabled: bool = False
    counting_enabled: bool = False  # False hides counted scalar_state Views (read-side kill switch)
    # #168 froze these four behaviors on in deployed recall. The constructor overrides
    # remain available to internal callers/tests, not as environment knobs.
    counting_recall_authority_only: bool = True  # counted Views only as verdicts
    counting_wording_enabled: bool = True  # unit 6: "at least N you mentioned", never leads
    anchored_count_hint: bool = True  # query_hint on anchored count questions
    stale_lead_demotion: bool = True  # a count lead with newer related evidence is advisory
    inferred_self_mode: str = "off"  # MENHIR_INFERRED_SELF_MODE; not "off": recall reads both self tiers
    #: Candidate-readonly: never reinforce retrieval via access timestamps, edge weights or lifecycle.
    read_only: bool = False
    rerank_model_dir: str = ""  # MENHIR_RECALL_RERANK_MODEL_DIR; used when tuning enables rerank
    rerank_device: str = "auto"  # MENHIR_RECALL_RERANK_DEVICE: auto | cpu | cuda
    rerank_timeout_s: float | None = None  # per-recall rerank budget; None = unbounded (servers)
    _rehydration_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    _rehydration_closed: bool = field(default=False, init=False, repr=False)

    async def recall(
        self,
        query: str,
        *,
        preset: QueryPreset = QueryPreset.KNOWLEDGE,
        limit: int = 10,
        limit_is_explicit: bool = False,
        candidate_k: int = 50,
        include_session: bool = False,
        session_id: str | None = None,
        include_superseded: bool = False,
        wait_for_pending: bool = False,
        pending_wait_timeout_s: float = 3.0,
        file_context: str | None = None,
        file_context_project: str | None = None,
        namespace: str | None = None,
        include_invalidated: bool = False,
        tuning: RetrievalTuningConfig | None = None,
        include_warden_status: bool = False,
        trace: bool = False,
        update_access: bool = True,
        source_memory_limit: int | None = None, counted_verdict_limit: int | None = None,
        source_memory_sources: tuple[str, ...] | None = None,
    ) -> RecallResult:
        """Recall memories."""
        if limit <= 0:
            raise ValueError("limit must be positive")
        if candidate_k <= 0:
            raise ValueError("candidate_k must be positive")
        result = await run_recall(
            self, query,
            preset=preset,
            limit=limit,
            limit_is_explicit=limit_is_explicit,
            candidate_k=candidate_k,
            include_session=include_session,
            session_id=session_id,
            include_superseded=include_superseded,
            wait_for_pending=wait_for_pending,
            pending_wait_timeout_s=pending_wait_timeout_s,
            file_context=file_context,
            file_context_project=file_context_project,
            namespace=namespace,
            include_invalidated=include_invalidated,
            tuning=tuning,
            include_warden_status=include_warden_status,
            trace=trace,
            update_access=update_access and not self.read_only,
            source_memory_limit=source_memory_limit, counted_verdict_limit=counted_verdict_limit,
            source_memory_sources=source_memory_sources,
        )

        return await self._label_preferences(result, namespace, file_context_project)

    async def _label_preferences(
        self, result: RecallResult, namespace: str | None, project: str | None,
    ) -> RecallResult:
        """Resolve only final hits, once for both ranked entities and source episodes."""
        lookup = getattr(self.graph_adapter, "preference_scopes", None)
        if lookup is None:
            return result
        ids = list(dict.fromkeys(item.uuid for item in (*result.results, *(result.source_memories or ()))))
        if not ids:
            return result
        try:
            scopes = await asyncio.to_thread(lookup, ids, namespace=namespace, project=project)
        except _PROGRAMMING_ERRORS:
            raise
        except Exception:  # noqa: BLE001 - preserve recall during a graph outage, withhold applicability
            warning = "Preference scope unavailable. Verify standing instructions before applying them."
            result = replace(result, note=" ".join(filter(None, (result.note, warning))))
            scopes = {uuid: {"applies_to": "unknown", "applies_here": False, "warning": warning}
                      for uuid in ids}
        if not scopes:
            return result
        return replace(
            result,
            results=[replace(row, preference_scope=scopes[row.uuid]) if row.uuid in scopes else row
                     for row in result.results],
            source_memories=tuple(
                replace(row, preference_scope=scopes[row.uuid]) if row.uuid in scopes else row
                for row in result.source_memories
            ) if result.source_memories is not None else None,
        )

    recall_history = run_recall_history  # drill-down; run_recall_history takes the service first
    recall_timeline = run_recall_timeline  # on-demand recorded-time navigation (same delegation)
