"""Segregated FalkorDBLite queries for TurnEvidence, ingest receipt inventory, and build reports."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPS_CYPHER
from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.graphiti_replay_receipt import GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION
from menhir.domain.ingest import EXTRACTION_MODE_STORE_ONLY
from menhir.domain.ingest_manifest import (
    Coverage,
    NamespaceReceiptCounts,
    Outcome,
    ReceiptInventory,
)
from menhir.domain.namespace import (
    namespace_to_group_id,
    normalize_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.base.graph_writes import write_turn_evidence
from menhir.infrastructure.base.graph_reads import CROSS_NAMESPACE_QUERY
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import VECTOR_RECEIPT_CURRENT_FALKOR
from menhir.infrastructure.falkor_backend.clock import falkor_now

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.falkor_backend._turn_evidence_cypher.
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_core import (
    _parse_iso, _norm_instant, _epoch_millis, advance_keys_cypher_falkor,
)
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_evidence import (
    evaluation_receipt_cypher_falkor, record_turn_evidence_falkor, sanitize_silo_params_falkor, load_user_evidence_falkor,
)
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_counting import (
    claim_counting_namespace_falkor, renew_counting_claim_falkor, release_counting_claim_falkor, advance_counting_cursor_falkor, current_version_occurrence_spans_falkor, retire_prior_version_occurrences_falkor, mark_counting_flag_state_falkor, counting_flag_sweep_targets_falkor,
)
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_purge import purge_namespace_falkor
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_receipts import (
    read_snapshot_receipts_falkor, build_report_integrity_falkor,
)

__all__ = [
    '_parse_iso',
    '_norm_instant',
    '_epoch_millis',
    'advance_keys_cypher_falkor',
    'evaluation_receipt_cypher_falkor',
    'record_turn_evidence_falkor',
    'sanitize_silo_params_falkor',
    'load_user_evidence_falkor',
    'claim_counting_namespace_falkor',
    'renew_counting_claim_falkor',
    'release_counting_claim_falkor',
    'advance_counting_cursor_falkor',
    'current_version_occurrence_spans_falkor',
    'retire_prior_version_occurrences_falkor',
    'mark_counting_flag_state_falkor',
    'counting_flag_sweep_targets_falkor',
    'purge_namespace_falkor',
    'read_snapshot_receipts_falkor',
    'build_report_integrity_falkor',
    'annotations',
    'UTC',
    'datetime',
    'timedelta',
    'Any',
    'uuid4',
    'COUNTING_OCCURRENCE_OPS_CYPHER',
    'menhir_queue_episode_cypher',
    'GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION',
    'EXTRACTION_MODE_STORE_ONLY',
    'Coverage',
    'NamespaceReceiptCounts',
    'Outcome',
    'ReceiptInventory',
    'namespace_to_group_id',
    'normalize_namespace',
    'tenant_scope_cypher',
    'tenant_scope_params',
    'SOURCE_EMBEDDING_INPUT_VERSION',
    'write_turn_evidence',
    'CROSS_NAMESPACE_QUERY',
    'EPISODE_NOT_ERASED',
    'fence_key_cypher',
    'encode_instant',
    'VECTOR_RECEIPT_CURRENT_FALKOR',
    'falkor_now',
]
