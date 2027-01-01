"""The live entity and MENTIONS MATCH prefixes one live lookup may serve.

Split out of ``memory_queries_provenance`` so a query module that composes these prefixes
(``correlation_queries_split``) can use them without importing the mixin, which would form an
import cycle. ``MemoryProvenanceMixin`` delegates here, so the rendered text is unchanged.
"""

from __future__ import annotations

from menhir.domain.namespace import tenant_scope_cypher, verified_memory_scope_cypher
from menhir.domain.recall_visibility import (
    default_recall_visibility_cypher,
    memory_retired_cypher,
)
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.base.graph_reads import (
    entity_not_withheld_cypher,
    entity_read_fence_cypher,
)
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher


def visible_entity_match(predicate: str, *, dialect: CypherDialect) -> str:
    """MATCH ``(n:Entity)`` rows a live lookup may serve; ends with only ``n`` bound.

    One definition for every entity lookup: an ordinary, unretired memory of the caller's silo
    that is not withheld, not marked erased, and not in a silo an erase is running on.
    """
    base = (
        f"MATCH (n:Entity)\nWHERE {predicate} AND {non_derived_view_cypher('n')} "
        f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')} "
        f"AND {entity_not_withheld_cypher('n')} AND "
    )
    if dialect.native:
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


def similar_count_admission_query(dialect: CypherDialect) -> str:
    """Admit rows for the similar-memory count and say which are still in use.

    Same admission as ``ENTITY_SEARCH_ADMISSION_QUERY``. ``live`` is false for a GONE or retired
    memory and for a View version that was replaced or retired. They are returned, not filtered,
    so the caller can tell "not in use" from "could not be verified".
    """
    return f"""
MATCH (n:Entity) WHERE n.uuid IN $uuids
    AND {verified_memory_scope_cypher("n")}
    AND {entity_not_withheld_cypher("n")}
    AND {non_structural_memory_cypher("n")}
{entity_read_fence_cypher("n")}
RETURN n.uuid AS uuid, n.name AS name, toString(n.valid_at) AS valid_at,
    (coalesce(n.freshness, 'ACTIVE') <> 'GONE'
     AND (({non_derived_view_cypher("n")}) OR (
         coalesce(n.view_current, n.qs_current, false) AND NOT coalesce(n.retired, false)))
     AND NOT {memory_retired_cypher("n", native=dialect.native)}) AS live
"""


def live_mentions_where(predicate: str, *, dialect: CypherDialect, episode: str = "e") -> str:
    """The WHERE body of :func:`live_mentions_match`: ``predicate`` and the episode's gates.

    Factored out so a statement that cannot open with the MATCH prefix (a mutation that re-checks
    its own edges) states the same predicate text rather than a copy. It does NOT include the
    erasure row gate, which is a clause of its own: add ``row_erasure_gate_cypher`` for any
    episode that is not already a source of ``execute_copy_fenced``.
    """
    retired_e = memory_retired_cypher(
        episode, protection_checked_by_caller=True, native=dialect.native,
        mentioning_episodes="[]",
    )
    return (
        f"{predicate} AND NOT {retired_e} AND {tenant_scope_cypher(episode)} "
        f"AND {entity_not_withheld_cypher(episode)}"
    )


def live_mentions_match(predicate: str, *, dialect: CypherDialect) -> str:
    """MATCH the MENTIONS edges whose episode a live lookup may serve; keeps ``e, m, n``."""
    return (
        "MATCH (e:Episodic)-[m:MENTIONS]->(n:Entity)\n"
        f"WHERE {live_mentions_where(predicate, dialect=dialect)}\n"
        f"{row_erasure_gate_cypher('e', 'e, m, n')}"
    )
