"""Shared cross-dialect admission for recorded-time timeline reads."""

from __future__ import annotations

from collections.abc import Callable

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.namespace import (
    memory_scope_projection_cypher,
    same_memory_scope_cypher,
    verified_memory_scope_cypher,
)
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_fence_cypher import (
    ERASURE_MARKER_LABEL,
    FENCE_LABEL,
    fence_key_cypher,
)


def timeline_node_visible_cypher(variable: str) -> str:
    """Retired is historical, but tombstones and withheld or derived rows are not."""
    return (
        f"{entity_not_withheld_cypher(variable)} "
        f"AND coalesce({variable}.scope, 'PERSISTENT') <> 'CANDIDATE' "
        f"AND coalesce({variable}.freshness, 'ACTIVE') <> 'GONE' "
        f"AND NOT coalesce({variable}.is_view, false) "
        f"AND {non_structural_memory_cypher(variable)}"
    )


def timeline_read_fence_cypher(
    variable: str, carrying: str, *, optional: bool = False, same_silo_fenced: bool = False,
) -> str:
    """Require no erase marker or active silo erase for this known row.

    Carry scalar marker keys across WITH, never dereference an optional alias in a
    pattern map (Falkor cannot always evaluate that alias). The optional receipt
    lookup allows a true direct episode UUID through; an actual marked receipt is
    not equivalent to a missing receipt.
    """
    keys = f"{variable}.uuid AS _timeline_id"
    idle_match = ""
    idle_keep = ""
    idle_filter = ""
    if not same_silo_fenced:
        keys += f", {fence_key_cypher(variable)} AS _timeline_silo"
        idle_match = (
            f"OPTIONAL MATCH (_timeline_fence:{FENCE_LABEL}) "
            "WHERE _timeline_fence.namespace_key = _timeline_silo "
            "AND coalesce(size(_timeline_fence.erasing_ops), 0) > 0"
        )
        idle_keep = ", _timeline_fence"
        idle_filter = " AND _timeline_fence IS NULL"
    checks = f"_timeline_marker IS NULL{idle_filter}"
    if optional:
        checks = f"({variable} IS NULL OR ({checks}))"
    return f"""
        WITH {carrying}, {keys}
        OPTIONAL MATCH (_timeline_marker:{ERASURE_MARKER_LABEL})
        WHERE _timeline_marker.subject_uuid = _timeline_id
        {idle_match}
        WITH {carrying}, _timeline_marker{idle_keep} WHERE {checks}
    """


def timeline_subject_where_cypher(dialect: CypherDialect) -> str:
    """When scoped, a subject link requires positive event/subject silo agreement."""
    return (
        f"{timeline_node_visible_cypher('s')} "
        f"AND ($tenant_namespaces IS NULL OR {same_memory_scope_cypher('n', 's', dialect=dialect)})"
    )


def timeline_anchor_prefix_cypher() -> str:
    resolve = " AND ".join((
        "a.uuid = $anchor_uuid",
        menhir_queue_episode_cypher("a"),
        "coalesce(a.processing_state, '') <> 'FAILED'",
        timeline_node_visible_cypher("a"),
        verified_memory_scope_cypher("a"),
    ))
    return f"""
        OPTIONAL MATCH (a:Episodic) WHERE {resolve}
        {timeline_read_fence_cypher("a", "a", optional=True)}
        WITH a, coalesce(a.resolved_episode_uuid, $anchor_uuid) AS target_uuid
    """


def timeline_eligible_twins_cypher(
    dialect: CypherDialect, *, episode: str = "n", carrying: str = "n",
) -> str:
    """Only visible same-silo receipts can keep an episode alive or label it retired.

    The caller already fences the episode and therefore its verified twin silo.
    """
    return f"""
        MATCH (q:Episodic)
        WHERE q.resolved_episode_uuid = {episode}.uuid
          AND {menhir_queue_episode_cypher("q")}
          AND coalesce(q.processing_state, '') <> 'FAILED'
          AND {timeline_node_visible_cypher("q")}
          AND {same_memory_scope_cypher(episode, "q", dialect=dialect)}
        {timeline_read_fence_cypher("q", f"{carrying}, q", same_silo_fenced=True)}
    """


def timeline_page_admission_cypher(
    dialect: CypherDialect, *, subject: bool, retired_cypher: Callable[[str], str],
) -> str:
    subject_fence = timeline_read_fence_cypher("s", "n, s") if subject else ""
    return f"""
        {subject_fence}
        WITH DISTINCT n
        {timeline_read_fence_cypher("n", "n")}
        {timeline_eligible_twins_cypher(dialect)}
        WITH n, max(CASE WHEN {retired_cypher('q')} THEN 1 ELSE 0 END) AS retired_twins
    """


def timeline_return_cypher(retired_cypher: Callable[[str], str]) -> str:
    return (
        "n.uuid AS uuid, toString(n.valid_at) AS valid_at, "
        "toString(n.created_at) AS created_at, n.content AS content, "
        "n.session_id AS session_id, n.source AS source, "
        f"{memory_scope_projection_cypher('n')}, "
        f"({retired_cypher('n')} OR retired_twins > 0) AS memory_retired"
    )
