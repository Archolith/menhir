"""Candidate acquisition, scoring, enrichment, and result assembly for recall."""

from __future__ import annotations

# ruff: noqa: F401

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.services.recall_pipeline.
from menhir.services.recall_pipeline_core import (
    _ASOF_UUID_PREFIX,
    _EXPIRY_UUID_PREFIX,
    _LANE_INJECTED_SOURCES,
    _NO_PROVENANCE_TYPES,
    _PROGRAMMING_ERRORS,
    _STALE_ANCHOR_ROW_CAP,
    _STALE_LEAD_ATTR_LIMIT,
    _LaneSnapshot,
    _asof_candidate_uuid,
    _cut_keeping,
    _expiry_candidate_uuid,
    _inferred_self_on,
    _lane_injected_first,
    _listed_approximate,
    _observation_dedup_skip_ids,
    _projection_is_recall_eligible,
    _protected_leads,
    _relevance_ordered_slots,
    _slot_uuid_suffix,
    _valid_at_sort_key,
    _verdict_candidate_uuid,
    logger,
)
from menhir.services.recall_pipeline_history import (
    _RECALL_HISTORY_EMPTY_NOTE,
    _RECALL_HISTORY_MAX_CHARS,
    _drop_counted_occurrence_observations,
    _memory_admitted,
    run_recall_history,
)
from menhir.services.recall_pipeline_notes import (
    _count_unavailable_note,
    _embedding_model_kwargs,
    embed_breaker_note,
    embed_refusal_note,
)
from menhir.services.recall_pipeline_run import _run_recall, run_recall
from menhir.services.recall_pipeline_sources import _build_source_memories
from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,  # noqa: F401  (re-export pinned by test_cf60_scoring_constants_owned_by_domain)
    MIN_SIMILARITY_THRESHOLD,  # noqa: F401  (re-export pinned by test_cf60_scoring_constants_owned_by_domain)
)
