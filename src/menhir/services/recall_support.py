"""Reusable pre/post-recall operations shared by the recall coordinator."""

from __future__ import annotations

import asyncio
import logging
import math
import os
from dataclasses import dataclass, field, replace
from time import perf_counter
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.services.ingest_service import IngestService

from menhir.domain.models import FreshnessState, NodeScope, ProcessingState
from menhir.domain.verbatim_skip_status import effective_processing_row
from menhir.domain.namespace import namespace_to_group_ids, stamped_namespace
from menhir.domain.recall import (
    CandidateData,
    QueryPreset,
    RecallResult,
    WardenExecutionStatus,
    RetrievalScoreKind,
    ScalarAuthorityContributor,
    ScalarAuthorityVerdict,
    ScoredMemory,
    TemporalFact,
)
from menhir.domain.retrieval_tuning import (
    SOURCE_PRIORS,
    CandidateSource,
    RetrievalTuningConfig,
)
from menhir.domain.retrieval_trace_models import (
    AssertionShadowRow,
    AssertionShadowTrace,
    FacetShadowRow,
    FacetShadowTrace,
    RelevanceBreakdown,
    RetrievalTrace,
    ScoringTrace,
    ViewReachability,
)
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.services.hybrid_retrieval import FusionLane, weighted_rrf_multi

if TYPE_CHECKING:
    from menhir.core.bootstrap import UnavailableGraphitiClient
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry import record_mcp_event
from menhir.domain.utils import days_ago
from menhir.services.scheduler_protocols import LifecycleServiceProtocol
from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,
    MIN_SIMILARITY_THRESHOLD,
    ScoringService,
)


from menhir.services.recall_policies import (
    FILE_LINKED_BASELINE_SIMILARITY,
    PENDING_ENTITY_SIMILARITY,
    _authority_contributors,
    _blend_oracle_order,
    _build_temporal_facts,
    _filter_to_current_beliefs,
    _frontier_trace_enabled,
    _oracle_similarity,
    _query_wants_history,
    _select_candidate_content,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.services.recall_support.
from menhir.services.recall_support_core import logger
from menhir.services.recall_support_rehydration import RecallRehydrationMixin
from menhir.services.recall_support_pending import RecallPendingMixin
from menhir.services.recall_support_adjacency import RecallAdjacencyMixin
from menhir.services.recall_support_frontier import RecallFrontierMixin

__all__ = [
    'logger',
    'RecallSupportMixin',
    'annotations',
    'asyncio',
    'logging',
    'math',
    'os',
    'dataclass',
    'field',
    'replace',
    'perf_counter',
    'TYPE_CHECKING',
    'Any',
    'IngestService',
    'FreshnessState',
    'NodeScope',
    'ProcessingState',
    'effective_processing_row',
    'namespace_to_group_ids',
    'stamped_namespace',
    'CandidateData',
    'QueryPreset',
    'RecallResult',
    'WardenExecutionStatus',
    'RetrievalScoreKind',
    'ScalarAuthorityContributor',
    'ScalarAuthorityVerdict',
    'ScoredMemory',
    'TemporalFact',
    'SOURCE_PRIORS',
    'CandidateSource',
    'RetrievalTuningConfig',
    'AssertionShadowRow',
    'AssertionShadowTrace',
    'FacetShadowRow',
    'FacetShadowTrace',
    'RelevanceBreakdown',
    'RetrievalTrace',
    'ScoringTrace',
    'ViewReachability',
    'GraphitiClient',
    'FusionLane',
    'weighted_rrf_multi',
    'UnavailableGraphitiClient',
    'MemoryGraphAdapter',
    'record_mcp_event',
    'days_ago',
    'LifecycleServiceProtocol',
    'GRAPHITI_RRF_DUAL_METHOD_MAX',
    'MIN_SIMILARITY_THRESHOLD',
    'ScoringService',
    'FILE_LINKED_BASELINE_SIMILARITY',
    'PENDING_ENTITY_SIMILARITY',
    '_authority_contributors',
    '_blend_oracle_order',
    '_build_temporal_facts',
    '_filter_to_current_beliefs',
    '_frontier_trace_enabled',
    '_oracle_similarity',
    '_query_wants_history',
    '_select_candidate_content',
]


class RecallSupportMixin(
    RecallRehydrationMixin,
    RecallPendingMixin,
    RecallAdjacencyMixin,
    RecallFrontierMixin,
):
    async def shutdown(self) -> None:
        """Cancel and await all pending background rehydration tasks."""

        self._rehydration_closed = True
        tasks = list(self._rehydration_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._rehydration_tasks.clear()

    def _track_rehydration_task(self, task: asyncio.Task[None]) -> None:
        """Retain and cleanup background rehydration tasks."""
        self._rehydration_tasks.add(task)
        task.add_done_callback(self._rehydration_tasks.discard)

    def _schedule_rehydration(
        self, node_uuid: str, *, source_node_uuid: str | None = None, namespace: str | None = None
    ) -> None:
        """Start supervised fire-and-forget rehydration unless shutting down."""
        if self._rehydration_closed:
            return
        task = asyncio.create_task(
            self._fire_rehydration(
                node_uuid,
                source_node_uuid=source_node_uuid,
                **({"namespace": namespace} if namespace is not None else {}),
            )
        )
        self._track_rehydration_task(task)
