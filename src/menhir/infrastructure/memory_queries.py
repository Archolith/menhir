"""Read-path query repository extracted from MemoryGraphAdapter.

Houses memory listing, lookup, flag/delete, and recall-scoring queries.
All methods preserve the exact signatures and return types of the
original MemoryGraphAdapter methods they replace.

Split into topic modules (memory_queries_core and the memory_queries_*
repositories); this module composes them into MemoryQueryRepository and
re-exports the module-level constants and helpers other code imports here.
"""

from __future__ import annotations

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.memory_queries_candidate import CandidateHydrationMixin
from menhir.infrastructure.memory_queries_core import (
    ADMISSION_LINKED,
    ADMISSION_NEVER_LINKED,
    ADMISSION_NO_TURNS,
    NAMESPACE_ERASE_PREDICATE,
    NAMESPACE_PRIMARY_LABEL_CASE,
    NAMESPACE_SUBORDINATES_CALL,
    STALE_PENDING_CONFLICT_DURATION,
    STALE_PENDING_CONFLICT_SECONDS,
    admission_provenance_state,
    logger,
    namespace_erase_predicate,
    validated_evidence_tombstone_params,
)
from menhir.infrastructure.memory_queries_derived import (
    ABSORBED_BLOCK_SEPARATOR_CYPHER,
    DERIVED_CONFLICT_NS_FILTER,
    DERIVED_EDGE_NS_FILTER,
    DERIVED_ENTITY_MATCH_SCOPED,
    DerivedErasureMixin,
)
from menhir.infrastructure.memory_queries_episode_search import EpisodeEmbeddingSearchMixin
from menhir.infrastructure.memory_queries_erasure import MemoryErasureMixin
from menhir.infrastructure.memory_queries_flagged import FlaggedLookupMixin, flagged_pin_filter
from menhir.infrastructure.memory_queries_namespace_erase import (
    NAMESPACE_ERASE_PREDICATE_NATIVE,
    NAMESPACE_SUBORDINATES_CALL_NATIVE,
    NamespaceEraseMixin,
)
from menhir.infrastructure.memory_queries_overview import MemoryOverviewMixin
from menhir.infrastructure.memory_queries_provenance import MemoryProvenanceMixin
from menhir.infrastructure.memory_queries_rederive import DerivedRederiveMixin
from menhir.infrastructure.memory_queries_retention import MemoryRetentionMixin
from menhir.infrastructure.memory_queries_timeline import MemoryTimelineMixin

#: Private names existing imports and tests reach through this module.
_flagged_pin_filter = flagged_pin_filter
_validated_evidence_tombstone_params = validated_evidence_tombstone_params
_NAMESPACE_ERASE_PREDICATE_NATIVE = NAMESPACE_ERASE_PREDICATE_NATIVE
_NAMESPACE_SUBORDINATES_CALL_NATIVE = NAMESPACE_SUBORDINATES_CALL_NATIVE

__all__ = [
    "ABSORBED_BLOCK_SEPARATOR_CYPHER",
    "ADMISSION_LINKED",
    "ADMISSION_NEVER_LINKED",
    "ADMISSION_NO_TURNS",
    "DERIVED_CONFLICT_NS_FILTER",
    "DERIVED_EDGE_NS_FILTER",
    "DERIVED_ENTITY_MATCH_SCOPED",
    "MemoryQueryRepository",
    "NAMESPACE_ERASE_PREDICATE",
    "NAMESPACE_PRIMARY_LABEL_CASE",
    "NAMESPACE_SUBORDINATES_CALL",
    "STALE_PENDING_CONFLICT_DURATION",
    "STALE_PENDING_CONFLICT_SECONDS",
    "admission_provenance_state",
    "logger",
    "namespace_erase_predicate",
    "validated_evidence_tombstone_params",
]


@graph_operations("memory_queries")
class MemoryQueryRepository(
    MemoryOverviewMixin,
    FlaggedLookupMixin,
    EpisodeEmbeddingSearchMixin,
    MemoryTimelineMixin,
    CandidateHydrationMixin,
    MemoryProvenanceMixin,
    MemoryRetentionMixin,
    DerivedErasureMixin,
    DerivedRederiveMixin,
    MemoryErasureMixin,
    NamespaceEraseMixin,
):
    """Encapsulates memory read/query operations and simple mutations (flag, delete)."""
