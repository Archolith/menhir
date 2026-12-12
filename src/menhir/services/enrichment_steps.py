"""Extracted enrichment pipeline step functions.

Each function implements one stage of the background enrichment pipeline.
They accept an ``EnrichmentContext`` dataclass (or explicit parameters for
dual-path helpers) so they are independently testable outside of IngestService.

Split into pipeline-step modules (enrichment_steps_<step>); this facade
re-exports the original module surface so existing imports are unchanged.
"""

from __future__ import annotations

from menhir.infrastructure import graphiti_observation_store as observation_store
from menhir.infrastructure.graphiti_extraction_policy import clear_extraction_receipt, get_extraction_receipt
from menhir.services.ingest_limits import MAX_DIFF_CHARS
from menhir.services.enrichment_steps_context import (
    logger,
    CombinedExtractionCollapsedError,
    EnrichmentContext,
    replay_capture_enabled,
)
from menhir.services.enrichment_steps_helpers import (
    failure_details_from_exception,
    record_retention_sources,
    _executor_kw,
    compose_episode_body,
    _compose_ctx_episode_body,
    coerce_reference_time,
    estimate_episode_tokens,
    build_episode_preflight_rejection,
    _compensate_if_erased,
    _receipt_self_bound,
    _receipt_raw_nonempty,
    link_extraction_outcome,
)
from menhir.services.enrichment_steps_early import (
    finalize_from_link,
    run_preflight_rejection,
)
from menhir.services.enrichment_steps_extraction import (
    run_graphiti_extraction,
    _episode_embedder_model_name,
    _SOURCE_MEMORY_EMBED_TIMEOUT_S,
    embed_episode_content,
)
from menhir.services.enrichment_steps_repair import (
    _repair_synthetic_edge_facts,
    _MAX_REPAIRED_FACT_CHARS,
    _CONTROL_CHARS_RE,
    _is_admissible_repaired_fact,
    _anchor_to_structural_entities,
)
from menhir.services.enrichment_steps_finalize import (
    _fenced_write,
    _fenced_write_off_loop,
    _record_retention_fenced,
    _fence_check,
    _repair_turn_ids,
    _coverage_receipt,
    _mark_ready,
    _replay_finalize_checks,
    _mark_ready_replayed,
)
from menhir.services.enrichment_steps_stamp import stamp_and_finalize
from menhir.services.enrichment_steps_failure import (
    handle_enrichment_failure,
    add_episode_with_timeout,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.services.enrichment_steps.
__all__ = [
    'CombinedExtractionCollapsedError',
    'EnrichmentContext',
    'MAX_DIFF_CHARS',
    '_CONTROL_CHARS_RE',
    '_MAX_REPAIRED_FACT_CHARS',
    '_SOURCE_MEMORY_EMBED_TIMEOUT_S',
    '_anchor_to_structural_entities',
    '_compensate_if_erased',
    '_compose_ctx_episode_body',
    '_coverage_receipt',
    '_episode_embedder_model_name',
    '_executor_kw',
    '_fence_check',
    '_fenced_write',
    '_fenced_write_off_loop',
    '_is_admissible_repaired_fact',
    '_mark_ready',
    '_mark_ready_replayed',
    '_receipt_raw_nonempty',
    '_receipt_self_bound',
    '_record_retention_fenced',
    '_repair_synthetic_edge_facts',
    '_repair_turn_ids',
    '_replay_finalize_checks',
    'add_episode_with_timeout',
    'build_episode_preflight_rejection',
    'clear_extraction_receipt',
    'coerce_reference_time',
    'compose_episode_body',
    'embed_episode_content',
    'estimate_episode_tokens',
    'failure_details_from_exception',
    'finalize_from_link',
    'get_extraction_receipt',
    'handle_enrichment_failure',
    'link_extraction_outcome',
    'logger',
    'observation_store',
    'record_retention_sources',
    'replay_capture_enabled',
    'run_graphiti_extraction',
    'run_preflight_rejection',
    'stamp_and_finalize',
]
