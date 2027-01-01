"""Portable read-side gates for scalar authority and provenance."""

from menhir.domain.namespace import TenancyScheme, same_memory_scope_cypher
from menhir.domain.retirement_marker import stored_memory_retired_cypher
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_fence_cypher import (
    fence_idle_cypher,
    fence_idle_match_cypher,
    marker_native_match_cypher,
)


def scalar_row_visible(variable: str) -> str:
    """Known tombstones, quarantine and pending activation cannot establish authority."""
    return (
        f"({entity_not_withheld_cypher(variable)} "
        f"AND NOT coalesce({variable}.evidence_quarantined, false))"
    )


def scalar_assertion_visible(variable: str) -> str:
    """Binding must be complete; supersession is a caller-specific history decision."""
    return f"({scalar_row_visible(variable)} AND NOT coalesce({variable}.binding_pending, false))"


def scalar_effective_by_cutoff(
    dialect: CypherDialect, *, assertion: str = "a", bindings: str = "r, v, a",
    parameter: str = "scalar_read_cutoff",
) -> str:
    """Keep assertion rows effective by the caller's captured world-time cutoff."""
    cutoff = dialect.instant_parameter(parameter)
    valid_at = f"{assertion}.valid_at"
    has_instant_type = dialect.is_stored_instant_type(valid_at)
    if not dialect.native:
        return f"WITH {bindings} WHERE {has_instant_type} AND {valid_at} <= {cutoff}"

    # Falkor writes UTC ISO with either zero or six fractional digits. Guard that stored shape
    # before lexical comparison rather than interpreting arbitrary legacy text as an instant.
    # Project a string or NULL before calling string functions, even under eager evaluation.
    stamp = "_r6_valid_at"
    shape = " AND ".join(
        f"substring({stamp}, {position}, 1) = '{separator}'"
        for position, separator in ((4, "-"), (7, "-"), (10, "T"), (13, ":"), (16, ":"))
    )
    return (
        f"WITH {bindings}, CASE WHEN {has_instant_type} "
        f"THEN {valid_at} ELSE NULL END AS {stamp} "
        f"WHERE {shape} "
        f"AND {stamp} ENDS WITH '+00:00' "
        f"AND (size({stamp}) = 25 OR (size({stamp}) = 32 AND substring({stamp}, 19, 1) = '.')) "
        f"AND {stamp} <= {cutoff}"
    )


def scalar_view_visible(variable: str) -> str:
    return (
        f"({scalar_row_visible(variable)} AND coalesce({variable}.view_current, true) "
        f"AND NOT coalesce({variable}.retired, false))"
    )


def scalar_episode_visible(variable: str, *, include_retired: bool = False) -> str:
    """Admitted source episodes may be Graphiti episodes or Menhir queue rows."""
    retired = "" if include_retired else f" AND NOT {stored_memory_retired_cypher(variable)}"
    return (
        f"({scalar_row_visible(variable)} "
        f"AND coalesce({variable}.scope, 'PERSISTENT') <> 'CANDIDATE' "
        f"AND coalesce({variable}.freshness, 'ACTIVE') <> 'GONE'{retired})"
    )


def scalar_erasure_lookups(variable: str, *, id_prop: str = "uuid") -> str:
    """Look for any matching marker or actively held fence; missing fences are idle."""
    return (
        f"{marker_native_match_cypher(variable, '_r6_marker', id_prop=id_prop)}\n"
        f"{fence_idle_match_cypher(variable, fence_var='_r6_fence')} "
        f"AND NOT ({fence_idle_cypher('_r6_fence')})"
    )


SCALAR_ERASURE_CLEAR = "_r6_marker IS NULL AND _r6_fence IS NULL"


def scalar_erasure_gate(variable: str, bindings: str, *, id_prop: str = "uuid") -> str:
    """Drop erased reads and carry only the caller's query variables across the gate."""
    return (
        f"{scalar_erasure_lookups(variable, id_prop=id_prop)}\n"
        f"WITH {bindings}, _r6_marker, _r6_fence WHERE {SCALAR_ERASURE_CLEAR}\n"
        f"WITH {bindings}"
    )


def scalar_assertion_erasure_gate(variable: str = "a", bindings: str = "a") -> str:
    """Check every assertion erasure key: source, assertion, and subject."""
    return f"""
        {scalar_erasure_gate(variable, bindings, id_prop="episode_uuid")}
        {marker_native_match_cypher(variable, "_assertion_marker", id_prop="assertion_id")}
        {marker_native_match_cypher(variable, "_subject_marker", id_prop="subject_uuid")}
        WITH {bindings}, _assertion_marker, _subject_marker
        WHERE _assertion_marker IS NULL AND _subject_marker IS NULL
        WITH {bindings}
        """


SCALAR_SOURCE_VERIFIED_OR_ABSENT = (
    "(coalesce(a.episode_uuid, '') = '' OR turn IS NOT NULL OR episode IS NOT NULL)"
)


def scalar_source_lookup(dialect: CypherDialect) -> str:
    """Resolve a unique, same-owner named anchor. A blank ID never proves ownership."""
    turn_scope = same_memory_scope_cypher(
        "a", "_r6_turn", dialect=dialect, right_scheme=TenancyScheme.NAMESPACE_PROPERTY,
    )
    episode_scope = same_memory_scope_cypher("a", "_r6_ep", dialect=dialect)
    return f"""
        CALL {{
            WITH a
            OPTIONAL MATCH (_r6_turn:TurnEvidence {{turn_id: a.episode_uuid}})
            WHERE a.episode_uuid <> '' AND {turn_scope}
            WITH a, collect(DISTINCT _r6_turn) AS turns
            OPTIONAL MATCH (_r6_ep:Episodic {{uuid: a.episode_uuid}})
            WHERE a.episode_uuid <> '' AND {episode_scope}
            WITH turns, collect(DISTINCT _r6_ep) AS episodes
            WITH CASE WHEN size(turns) = 1 AND size(episodes) = 0 THEN turns[0] END AS te,
                 CASE WHEN size(turns) = 0 AND size(episodes) = 1 THEN episodes[0] END AS ep
            RETURN CASE WHEN {scalar_row_visible("te")} THEN te END AS turn,
                   CASE WHEN {scalar_episode_visible("ep")} THEN ep END AS episode
        }}
        """


def scalar_view_sources_check(variable: str) -> str:
    """Count known-withheld receipt endpoints without dropping the direct inspection row.

    A retired source does not count here: retiring one of several sources must not switch off
    the whole View, and the recall visibility rule already retires a View whose sources all are.
    """
    return f"""
        CALL {{
            WITH {variable}
            MATCH (src)-[:MENTIONS]->({variable})
            OPTIONAL MATCH (_r6_source_marker:ErasureMarker)
            WHERE _r6_source_marker.subject_uuid =
                CASE WHEN src:TurnEvidence THEN src.turn_id ELSE src.uuid END
            RETURN count(CASE WHEN _r6_source_marker IS NOT NULL
                              OR (src:Episodic AND NOT {scalar_episode_visible("src", include_retired=True)})
                              OR (src:TurnEvidence AND NOT {scalar_row_visible("src")})
                              THEN 1 END) AS withheld_view_sources
        }}
    """


def scalar_view_erasure_gate(variable: str, bindings: str) -> str:
    """Drop a View that an erase covers, or one of whose sources is withheld, from a list read."""
    return f"""
        {scalar_view_sources_check(variable)}
        {scalar_erasure_lookups(variable)}
        WITH {bindings}, _r6_marker, _r6_fence, withheld_view_sources
        WHERE {SCALAR_ERASURE_CLEAR} AND withheld_view_sources = 0
        WITH {bindings}
        """
