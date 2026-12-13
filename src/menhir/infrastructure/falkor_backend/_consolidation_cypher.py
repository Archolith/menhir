"""Segregated FalkorDBLite queries for ConsolidationRepository."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import combinations
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.domain.recall import adjacency_edge_pattern
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import (
    RETENTION_SOURCE_RELATIONSHIP,
    canonical_tenant_cypher,
    destructive_retention_allowed_cypher,
    same_tenant_cypher,
)
from menhir.infrastructure.cypher import memory_recency_cypher, non_derived_view_cypher
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.clock import (
    falkor_cutoff,
    falkor_future,
    falkor_now,
)
from menhir.infrastructure.graph_text_inventory import ABSORBED_BLOCK_SEPARATOR
from menhir.infrastructure.publish_fence import CopyFenced, execute_copy_fenced

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.falkor_backend._consolidation_cypher.
from menhir.infrastructure.falkor_backend._consolidation_cypher_helpers import (
    _reTAINING_view_optional, _harmful_allowed_scalar, _today_iso, _normalize_dt,
)
from menhir.infrastructure.falkor_backend._consolidation_cypher_decay import (
    increment_edge_weight_falkor, increment_edge_weights_falkor, fetch_decay_candidates_falkor, mark_decay_candidates_selected_falkor, compress_node_falkor, fetch_rehydration_state_falkor, complete_rehydration_falkor,
)
from menhir.infrastructure.falkor_backend._consolidation_cypher_gates import (
    _check_decay_delete_gate_falkor, _bridge_neighbor_read, _eligible_bridge_neighbors_falkor, _create_bridges_for_removed_falkor, bridge_and_delete_falkor, decay_delete_gate_passes_falkor, update_sharpness_falkor,
)
from menhir.infrastructure.falkor_backend._consolidation_cypher_session import (
    fetch_session_entities_falkor, promote_to_persistent_falkor, delete_session_nodes_falkor, delete_entities_returning_uuids_falkor, newly_unreferenced_evidence_falkor, set_demote_ttl_falkor, fetch_ttl_expired_session_uuids_falkor,
)
from menhir.infrastructure.falkor_backend._consolidation_cypher_conflicts import (
    set_conflict_falkor, set_conflict_group_status_falkor, set_conflict_member_status_falkor, remove_conflict_member_falkor, auto_resolve_settled_conflict_group_falkor,
)
from menhir.infrastructure.falkor_backend._consolidation_cypher_resolution import (
    requeue_conflicts_for_llm_review_falkor, list_conflict_groups_falkor, bridge_edges_for_nodes_detailed_falkor, estimate_bridges_for_nodes_falkor,
)
from menhir.infrastructure.falkor_backend._consolidation_cypher_resolve import (
    resolve_conflict_group_falkor,
)

__all__ = [
    '_reTAINING_view_optional',
    '_harmful_allowed_scalar',
    '_today_iso',
    '_normalize_dt',
    'increment_edge_weight_falkor',
    'increment_edge_weights_falkor',
    'fetch_decay_candidates_falkor',
    'mark_decay_candidates_selected_falkor',
    'compress_node_falkor',
    'fetch_rehydration_state_falkor',
    'complete_rehydration_falkor',
    '_check_decay_delete_gate_falkor',
    '_bridge_neighbor_read',
    '_eligible_bridge_neighbors_falkor',
    '_create_bridges_for_removed_falkor',
    'bridge_and_delete_falkor',
    'decay_delete_gate_passes_falkor',
    'update_sharpness_falkor',
    'fetch_session_entities_falkor',
    'promote_to_persistent_falkor',
    'delete_session_nodes_falkor',
    'delete_entities_returning_uuids_falkor',
    'newly_unreferenced_evidence_falkor',
    'set_demote_ttl_falkor',
    'fetch_ttl_expired_session_uuids_falkor',
    'set_conflict_falkor',
    'set_conflict_group_status_falkor',
    'set_conflict_member_status_falkor',
    'remove_conflict_member_falkor',
    'auto_resolve_settled_conflict_group_falkor',
    'requeue_conflicts_for_llm_review_falkor',
    'list_conflict_groups_falkor',
    'bridge_edges_for_nodes_detailed_falkor',
    'estimate_bridges_for_nodes_falkor',
    'resolve_conflict_group_falkor',
    'annotations',
    'UTC',
    'datetime',
    'combinations',
    'Any',
    'uuid4',
    'tenant_scope_cypher',
    'tenant_scope_params',
    'adjacency_edge_pattern',
    'memory_retired_cypher',
    'RETENTION_SOURCE_RELATIONSHIP',
    'canonical_tenant_cypher',
    'destructive_retention_allowed_cypher',
    'same_tenant_cypher',
    'memory_recency_cypher',
    'non_derived_view_cypher',
    'fence_key_cypher',
    'encode_instant',
    'falkor_cutoff',
    'falkor_future',
    'falkor_now',
    'ABSORBED_BLOCK_SEPARATOR',
    'CopyFenced',
    'execute_copy_fenced',
]
