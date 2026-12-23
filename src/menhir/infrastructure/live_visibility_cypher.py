"""The live entity and MENTIONS MATCH prefixes one live lookup may serve.

Split out of ``memory_queries_provenance`` so a query module that composes these prefixes
(``correlation_queries_split``) can use them without importing the mixin, which would form an
import cycle. ``MemoryProvenanceMixin`` delegates here, so the rendered text is unchanged.
"""

from __future__ import annotations

from menhir.domain.namespace import tenant_scope_cypher
from menhir.domain.recall_visibility import (
    default_recall_visibility_cypher,
    memory_retired_cypher,
)
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher


def visible_entity_match(predicate: str, *, native: bool) -> str:
    """MATCH ``(n:Entity)`` rows a live lookup may serve; ends with only ``n`` bound.

    One definition for every entity lookup: an ordinary, unretired memory of the caller's silo
    that is not withheld, not marked erased, and not in a silo an erase is running on.
    """
    base = (
        f"MATCH (n:Entity)\nWHERE {predicate} AND {non_derived_view_cypher('n')} "
        f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')} "
        f"AND {entity_not_withheld_cypher('n')} AND "
    )
    if native:
        # FalkorDB cannot use the retired check (a pattern comprehension) inside WHERE.
        visible = (
            "coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
            "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'\n"
            f"WITH n, NOT {memory_retired_cypher('n', native=True)} AS _n_active\n"
            "WHERE _n_active"
        )
    else:
        visible = default_recall_visibility_cypher("n", include_retired=False, native=False)
    return f"{base}{visible}\n{row_erasure_gate_cypher('n', 'n')}"


def live_mentions_match(predicate: str, *, native: bool) -> str:
    """MATCH the MENTIONS edges whose episode a live lookup may serve; keeps ``e, m, n``."""
    retired_e = memory_retired_cypher(
        "e", protection_checked_by_caller=True, native=native,
        mentioning_episodes="[]",
    )
    return (
        "MATCH (e:Episodic)-[m:MENTIONS]->(n:Entity)\n"
        f"WHERE {predicate} AND NOT {retired_e} AND {tenant_scope_cypher('e')} "
        f"AND {entity_not_withheld_cypher('e')}\n"
        f"{row_erasure_gate_cypher('e', 'e, m, n')}"
    )
