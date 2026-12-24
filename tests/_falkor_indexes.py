"""The indexes a running FalkorDB install has, for tests that open a bare graph file.

FalkorDB plans a statement differently once an index exists, and can then fail one that works on
a graph with no indexes, so an erase or View test on a bare file does not prove the real case.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.falkor_schema import (
    INDEXES,
    activate_scalar_state,
    bootstrap_phase_one,
    ensure_evidence_lifecycle_schema,
)
from menhir.infrastructure.schema import GRAPHITI_OWNED_INDEXES


def build_installed_indexes(repo: Any) -> None:
    """Create Menhir's schema plus the range indexes Graphiti creates at startup."""
    bootstrap_phase_one(repo)
    ensure_evidence_lifecycle_schema(repo)
    activate_scalar_state(repo)
    graph = repo._get_db().select_graph(repo.database)
    for name in sorted(GRAPHITI_OWNED_INDEXES):
        label, properties, kind = INDEXES[name]
        if kind == "RANGE":
            graph.create_node_range_index(label, *properties)
