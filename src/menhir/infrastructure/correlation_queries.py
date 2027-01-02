"""Neo4j queries for semantic correlation: RELATES_TO edges and entity merges.

M8 Step 8 — Correlation detection infrastructure. When two entities have high
cosine similarity but are not genuine contradictions, they should be linked
(0.7–0.85) or merged (>0.95) instead of entering the conflict queue.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.domain.merge_eligibility import MergeEligibility
    from menhir.infrastructure.graph_backend import GraphBackend

from menhir.domain import merge_delta as md
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import same_tenant_cypher, source_retention_protected_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for, literal_identifier
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.neo4j import SAGA_MUTATION_TIMEOUT_S

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.correlation_queries.
from menhir.infrastructure.correlation_queries_core import (
    logger, GUARDED_PROVENANCE, _PROVENANCE_GUARD_CYPHER, _DYNAMIC_RESTORE_REL_BLOCKS, _unchanged_since_phase_one, _moved_fact_where, _native_restore_rel_groups,
)
from menhir.infrastructure.correlation_queries_edges import CorrelationEdgeMixin
from menhir.infrastructure.correlation_queries_eligibility import CorrelationEligibilityMixin
from menhir.infrastructure.correlation_queries_snapshots import CorrelationSnapshotMixin
from menhir.infrastructure.correlation_queries_split import CorrelationSplitMixin
from menhir.infrastructure.correlation_queries_merge_state import CorrelationMergeStateMixin
from menhir.infrastructure.correlation_queries_merge import CorrelationMergeMixin
from menhir.infrastructure.correlation_queries_vetoes import CorrelationVetoMixin

__all__ = [
    'logger',
    '_unchanged_since_phase_one',
    'GUARDED_PROVENANCE',
    '_PROVENANCE_GUARD_CYPHER',
    '_moved_fact_where',
    '_DYNAMIC_RESTORE_REL_BLOCKS',
    '_native_restore_rel_groups',
    'CorrelationRepository',
    'annotations',
    'logging',
    'TYPE_CHECKING',
    'Any',
    'MergeEligibility',
    'md',
    'memory_retired_cypher',
    'same_tenant_cypher',
    'source_retention_protected_cypher',
    'non_derived_view_cypher',
    'CypherDialect',
    'dialect_for',
    'literal_identifier',
    'FalkorLiteRepository',
    'SAGA_MUTATION_TIMEOUT_S',
]


@graph_operations("correlations")
class CorrelationRepository(
    CorrelationEdgeMixin,
    CorrelationEligibilityMixin,
    CorrelationSnapshotMixin,
    CorrelationSplitMixin,
    CorrelationMergeStateMixin,
    CorrelationMergeMixin,
    CorrelationVetoMixin,
):
    """Neo4j operations for semantic correlation between entities."""

    def __init__(self, neo4j: Any, *, _backend: GraphBackend | None = None) -> None:
        self._neo4j = neo4j
        self._backend = _backend

    def readable_ids(self, ids: list[str], *, since: Mapping[str, int] | None) -> set[str]:
        """See ``withheld_memory.fetch_readable_ids``."""
        from menhir.infrastructure.withheld_memory import fetch_readable_ids

        return fetch_readable_ids(self._neo4j, ids, since=since)

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        """See ``MemoryGraphAdapter.namespace_erasure_epochs``."""
        from menhir.infrastructure.withheld_memory import fetch_erasure_fence_states

        return [
            (str(fence["namespace_key"]), int(fence["erasure_epoch"]))
            for fence in fetch_erasure_fence_states(self._neo4j)
            if fence.get("namespace_key") is not None
        ]

    _INELIGIBLE_ROLE_BASE = (
        f"(n.structure_role IS NOT NULL) OR NOT ({non_derived_view_cypher('n')}) OR "
        "coalesce(n.is_self, false) OR "
        "toLower(trim(coalesce(n.entity_role, ''))) = 'self' OR "
        "toLower(trim(coalesce(n.entity_role, ''))) = 'inferred_self' OR "
        "n.self_tier IS NOT NULL OR "
    )

    _PATH_EXTENSIONS = (
        "py|md|txt|json|ya?ml|ps1|sh|java|ts|tsx|js|sql|env|toml|cfg|ini|gradle|html|css|png|jpg|svg"
    )

    _INELIGIBLE_PATH_REGEX = (
        r"(?is)^(?:"
        r"(?:[a-z]:[\\/]|\\\\|\.{0,2}/|~/).*"
        r"|.*[\\/].*[\\/].*"
        rf"|.*[\\/].*\.(?:{_PATH_EXTENSIONS})\b.*"
        rf"|(?:.*[\s(\[,;:\"'])?(?-i:[a-z0-9_])[\w.-]*\.(?:{_PATH_EXTENSIONS})\b.*"
        r")$"
    )

    # `=~` must match the whole name on both engines: FalkorDB matches anywhere, so the pattern is
    # anchored with ^...$.
    _INELIGIBLE_ROLE_PREDICATE = _INELIGIBLE_ROLE_BASE + "(n.name =~ $ineligible_path_regex)"

    @property
    def _ineligible_role_predicate(self) -> str:
        return self._INELIGIBLE_ROLE_PREDICATE
