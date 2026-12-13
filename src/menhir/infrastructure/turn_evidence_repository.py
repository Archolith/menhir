"""Selective `:TurnEvidence` capture — the evidence side of ADR 0001 (Claude MVP).

A `:TurnEvidence` node is a user prompt the producer's DETERMINISTIC triage judged *might* contain
durable memory evidence (a number, a possession, a preference, a decision, a correction...). The hook
observes every prompt but stores only candidates — boring prompts ("rewrite this", "continue") are
dropped and never reach Menhir. No LLM runs during capture. This is NOT transcript logging.

`TurnEvidence != Memory`: raw evidence is kept separate from `:Episodic` curated memory and never
enters normal recall. Phase 3 reads `role='user'` evidence to extract stated measures / base events;
the declarant is captured at write time, never inferred from prose. The write is idempotent on
`turn_key` so a double-fired hook does not duplicate evidence.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPS_CYPHER, VALUE_CLAIM_OPS_CYPHER
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.namespace import (
    TURN_EVIDENCE_NULL_NAMESPACE_KEY,
    normalize_namespace,
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
    turn_evidence_cursor_keys,
)
from menhir.infrastructure.base.graph_reads import PRECEDING_TURN_QUERY
from menhir.infrastructure.base.graph_writes import write_turn_evidence
from menhir.infrastructure.graph_telemetry import graph_operations

# Discovery over the stored spellings of a silo (#170). A row's silo: null and '' are the default
# silo (namespace_spellings). A row's cursor key: its stored spelling (null -> $null_key), so each
# spelling keeps its own watermark. __IN_KEYS__ selects a silo's rows (null coalesces to '').

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.turn_evidence_repository.
from menhir.infrastructure.turn_evidence_repository_core import (
    _TE_SILO, _TE_CURSOR_KEY, _TE_IN_KEYS, _silo_query, _silo_params, advance_keys_cypher, SCALAR_EVALUATION_RECEIPT_VERSION, evaluation_receipt_cypher, evaluation_receipt_params, _SCALAR_GATE, _DIRTY_TEMPLATE, _BATCH_TEMPLATE, _cursor_dirty_query, _cursor_batch_query, CountingFenceLost, EVIDENCE_ROLES, _normalize_occurred_at, derive_turn_key, _namespace_scoped_key, derive_prompt_hash,
)
from menhir.infrastructure.turn_evidence_repository_record import TurnEvidenceRecordMixin
from menhir.infrastructure.turn_evidence_repository_claims import TurnEvidenceClaimsMixin
from menhir.infrastructure.turn_evidence_repository_occurrences import TurnEvidenceOccurrencesMixin
from menhir.infrastructure.turn_evidence_repository_purge import TurnEvidencePurgeMixin

__all__ = [
    '_TE_SILO',
    '_TE_CURSOR_KEY',
    '_TE_IN_KEYS',
    '_silo_query',
    '_silo_params',
    'advance_keys_cypher',
    'SCALAR_EVALUATION_RECEIPT_VERSION',
    'evaluation_receipt_cypher',
    'evaluation_receipt_params',
    '_SCALAR_GATE',
    '_DIRTY_TEMPLATE',
    '_BATCH_TEMPLATE',
    '_cursor_dirty_query',
    '_cursor_batch_query',
    'CountingFenceLost',
    'EVIDENCE_ROLES',
    '_normalize_occurred_at',
    'derive_turn_key',
    '_namespace_scoped_key',
    'derive_prompt_hash',
    'TurnEvidenceRepository',
    'annotations',
    'hashlib',
    'json',
    'datetime',
    'timezone',
    'Any',
    'uuid4',
    'COUNTING_OCCURRENCE_OPS_CYPHER',
    'VALUE_CLAIM_OPS_CYPHER',
    'ensure_scrubbed',
    'TURN_EVIDENCE_NULL_NAMESPACE_KEY',
    'normalize_namespace',
    'stamped_namespace',
    'tenant_scope_cypher',
    'tenant_scope_params',
    'turn_evidence_cursor_keys',
    'PRECEDING_TURN_QUERY',
    'write_turn_evidence',
]


@graph_operations("turn_evidence")
class TurnEvidenceRepository(
    TurnEvidenceRecordMixin,
    TurnEvidenceClaimsMixin,
    TurnEvidenceOccurrencesMixin,
    TurnEvidencePurgeMixin,
):
    """Write and read selectively-captured `:TurnEvidence`, plus the Phase 3 debug-report stats."""

    def __init__(self, neo4j: Any) -> None:
        self._neo4j = neo4j
