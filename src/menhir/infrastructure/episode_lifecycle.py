"""Episode lifecycle state machine helpers.

Split into topic modules (episode_lifecycle_core and the
episode_lifecycle_<topic> mixins); this facade composes
EpisodeLifecycleRepository from the mixins over the shared
_EpisodeGraphTime clock base, preserving the original public surface.
"""

from __future__ import annotations

from menhir.infrastructure.episode_lifecycle_core import (
    logger,
    READY_TWIN_READ_CYPHER,
    _READY_TWIN_READ_CYPHER_NATIVE,
    READY_QUEUE_CYPHER,
    _READY_QUEUE_CYPHER_NATIVE,
    _NOT_OWNER_REASONS,
    _ready_twin_cypher,
    _SELF_ENTITY_NAME,
    SOURCE_EMBEDDING_FAILURE_COOLDOWN,
    QUEUE_SOURCE_CAPTURE_VERSION,
    source_embedding_population_cypher,
    VECTOR_RECEIPT_CURRENT_CYPHER,
    UNCHECKED,
    _PENDING_EPISODE_TOKEN_PATTERN,
    _RECOVERABLE_CONTEXT_WINDOW_MARKERS,
    _PROVIDER_CONTEXT_LIMIT_MARKERS,
    TRANSIENT_RETRY_CAP,
    _FAILED_AT,
    RETRY_PARK_RECHECK_S,
    _TWIN_LINK_SET,
    _TWIN_LINK_MATCH,
    _TWIN_LINK_OUTCOME_OK,
    _TWIN_LINK_COMPLETE,
    _HAS_COMPLETED_TWIN_LINK,
    twin_link_completed,
    _RETRY_TIER,
    is_recoverable_context_window_error,
    is_context_window_error_text,
    _EpisodeGraphTime,
)
from menhir.infrastructure.episode_lifecycle_pending import PendingEpisodeMixin
from menhir.infrastructure.episode_lifecycle_twins import EpisodeTwinMixin
from menhir.infrastructure.episode_lifecycle_embedding import EpisodeEmbeddingMixin
from menhir.infrastructure.episode_lifecycle_evidence import EvidenceProjectionMixin
from menhir.infrastructure.episode_lifecycle_claim import EpisodeClaimMixin
from menhir.infrastructure.episode_lifecycle_ready import EpisodeReadyMixin
from menhir.infrastructure.episode_lifecycle_processing import EpisodeProcessingMixin
from menhir.infrastructure.episode_lifecycle_self import EpisodeSelfMixin


# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.episode_lifecycle.
__all__ = [
    'EpisodeLifecycleRepository',
    'QUEUE_SOURCE_CAPTURE_VERSION',
    'READY_QUEUE_CYPHER',
    'READY_TWIN_READ_CYPHER',
    'RETRY_PARK_RECHECK_S',
    'SOURCE_EMBEDDING_FAILURE_COOLDOWN',
    'TRANSIENT_RETRY_CAP',
    'UNCHECKED',
    'VECTOR_RECEIPT_CURRENT_CYPHER',
    '_EpisodeGraphTime',
    '_FAILED_AT',
    '_HAS_COMPLETED_TWIN_LINK',
    '_NOT_OWNER_REASONS',
    '_PENDING_EPISODE_TOKEN_PATTERN',
    '_PROVIDER_CONTEXT_LIMIT_MARKERS',
    '_READY_QUEUE_CYPHER_NATIVE',
    '_READY_TWIN_READ_CYPHER_NATIVE',
    '_RECOVERABLE_CONTEXT_WINDOW_MARKERS',
    '_RETRY_TIER',
    '_SELF_ENTITY_NAME',
    '_TWIN_LINK_COMPLETE',
    '_TWIN_LINK_MATCH',
    '_TWIN_LINK_OUTCOME_OK',
    '_TWIN_LINK_SET',
    '_ready_twin_cypher',
    'is_context_window_error_text',
    'is_recoverable_context_window_error',
    'logger',
    'source_embedding_population_cypher',
    'twin_link_completed',
]


class EpisodeLifecycleRepository(PendingEpisodeMixin, EpisodeTwinMixin, EpisodeEmbeddingMixin, EvidenceProjectionMixin, EpisodeClaimMixin, EpisodeReadyMixin, EpisodeProcessingMixin, EpisodeSelfMixin, _EpisodeGraphTime):
    """Episode creation, claiming, and state transitions."""
