"""Consolidation, decay, session management, and conflict resolution queries.

Extracted from MemoryGraphAdapter. The adapter delegates all Entity decay,
session-scoped deletes, and conflict governance to this repository.

Split into topic modules (consolidation_queries_core and the
consolidation_queries_<topic> mixins); this facade owns the dataclass
field and composes the mixins, preserving the original public surface.
"""

from __future__ import annotations

from dataclasses import dataclass

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.neo4j import Neo4jRepository

from menhir.infrastructure.consolidation_queries_core import (
    logger,
    _DECAY_CANDIDATE_LIMIT,
    automatic_lifecycle_protection_cypher,
    harmful_automatic_mutation_allowed_cypher,
    lifecycle_mutation_protection_cypher,
    MAX_BRIDGE_NEIGHBOURS,
    CONFLICT_RESOLVE_LOCK,
    ConflictResolveRefused,
    _bridge_neighbour_filter_cypher,
    bridge_cypher,
    summary_sha256,
    _content_overlap_ratio,
)
from menhir.infrastructure.consolidation_queries_maintenance import MaintenanceMixin
from menhir.infrastructure.consolidation_queries_decay import DecayMixin
from menhir.infrastructure.consolidation_queries_session import SessionMixin
from menhir.infrastructure.consolidation_queries_conflict_status import (
    ConflictStatusMixin,
)
from menhir.infrastructure.consolidation_queries_conflict_bridges import (
    ConflictBridgesMixin,
)
from menhir.infrastructure.consolidation_queries_resolve import ConflictResolveMixin


# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.consolidation_queries.
__all__ = [
    'CONFLICT_RESOLVE_LOCK',
    'ConflictResolveRefused',
    'ConsolidationRepository',
    'MAX_BRIDGE_NEIGHBOURS',
    '_DECAY_CANDIDATE_LIMIT',
    '_bridge_neighbour_filter_cypher',
    '_content_overlap_ratio',
    'automatic_lifecycle_protection_cypher',
    'bridge_cypher',
    'harmful_automatic_mutation_allowed_cypher',
    'lifecycle_mutation_protection_cypher',
    'logger',
    'summary_sha256',
]


@dataclass
@graph_operations("consolidation")
class ConsolidationRepository(MaintenanceMixin, DecayMixin, SessionMixin, ConflictStatusMixin, ConflictBridgesMixin, ConflictResolveMixin):
    """Encapsulates Entity decay, session promotion, and conflict resolution."""

    neo4j: Neo4jRepository
