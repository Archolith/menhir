"""Cypher fragments of the erasure fence that carry no imports.

Split out of ``erasure_fence`` so shared read queries (``base.graph_reads``) can use them without
importing ``erasure_fence``, whose engine helpers import the repository modules that import those
reads. ``erasure_fence`` re-exports every name here.
"""

from __future__ import annotations

#: Label of the permanent per-uuid erase marker.
ERASURE_MARKER_LABEL = "ErasureMarker"

#: Label of the permanent record of an erased turn or episode retry key.
ERASED_RETRY_KEY_LABEL = "ErasedRetryKey"

FENCE_LABEL = "EvidenceNamespaceFence"


def fence_key_cypher(var: str) -> str:
    """The ``EvidenceNamespaceFence.namespace_key`` of node ``var``.

    Same mapping as the single-memory cascade (``memory_queries.py``): ``namespace`` wins over
    ``group_id``, and blank or missing maps to ``'default'`` (physical group_id ``''``).
    """
    raw = f"trim(toString(coalesce({var}.namespace, {var}.group_id, '')))"
    return f"CASE WHEN {raw} = '' THEN 'default' ELSE {raw} END"


def marker_native_match_cypher(var: str, em_var: str, *, id_prop: str = "uuid") -> str:
    """Portable marker check: an OPTIONAL MATCH of the erase marker of ``var.<id_prop>``. FalkorDB
    rejects the negated correlated subquery form, and this form runs on both engines. Follow with
    ``WITH ..., <em_var> WHERE <em_var> IS NULL``."""
    return (
        f"OPTIONAL MATCH ({em_var}:{ERASURE_MARKER_LABEL} "
        f"{{subject_uuid: {var}.{id_prop}}})"
    )


def fence_idle_match_cypher(var: str, *, fence_var: str = "_ef") -> str:
    """OPTIONAL MATCH of the namespace fence node of ``var``, for a READ that must not cross an
    in-flight erase. Follow it with ``WITH <vars>, <fence_var> WHERE {fence_idle_cypher()}``. A
    missing fence node (no erase ever ran in the silo) leaves ``fence_var`` null, which is idle."""
    return (
        f"OPTIONAL MATCH ({fence_var}:{FENCE_LABEL}) "
        f"WHERE {fence_var}.namespace_key = {fence_key_cypher(var)}"
    )


def episode_erasure_lookup_cypher(
    var: str, *, id_prop: str = "uuid", id_expr: str | None = None
) -> str:
    """Bind only markers and active silo erases for a positively matched episode.

    Use a scalar comparison on the marker rather than a data-dependent pattern
    map, which can fail when Falkor uses an index. Missing marker/fence stays
    nullable. Filtering only active fences also fails closed if a silo has
    both an idle and an active fence row. ``id_prop`` is the property the marker is keyed on:
    ``uuid``, or ``artifact_uuid`` for a :WorkArtifact and ``question_uuid`` for an :OpenQuestion.
    ``id_expr`` replaces the ``{var}.{id_prop}`` comparison side with a raw expression.
    """
    subject = f"{var}.{id_prop}" if id_expr is None else id_expr
    return f"""
OPTIONAL MATCH (_episode_marker:{ERASURE_MARKER_LABEL})
WHERE _episode_marker.subject_uuid = {subject}
{fence_idle_match_cypher(var, fence_var="_episode_fence")}
  AND NOT ({fence_idle_cypher("_episode_fence")})
"""


EPISODE_ERASURE_CLEAR = "_episode_marker IS NULL AND _episode_fence IS NULL"

#: Why a row fetched by id is withheld, after :func:`episode_erasure_lookup_cypher`; null when clear.
WITHHELD_REASON = (
    "CASE WHEN _episode_marker IS NOT NULL THEN 'erased' "
    "WHEN _episode_fence IS NOT NULL THEN 'erase_in_progress' "
    "ELSE null END"
)


def episode_erasure_filter_cypher(var: str) -> str:
    """Apply erase guards before row projection, ordering or a page limit."""
    return f"{episode_erasure_lookup_cypher(var)}WITH {var}, _episode_marker, _episode_fence WHERE {EPISODE_ERASURE_CLEAR}"


def row_erasure_gate_cypher(
    var: str, bindings: str, *, id_prop: str = "uuid", id_expr: str | None = None
) -> str:
    """The episode erase guards for any node or edge ``var`` in a multi-variable read.

    Keeps ``bindings`` (which must name ``var``) and drops the lookup variables, so gates for
    several variables can follow one another. Apply before ordering, aggregation or a limit.
    """
    return (
        f"{episode_erasure_lookup_cypher(var, id_prop=id_prop, id_expr=id_expr)}"
        f"WITH {bindings}, _episode_marker, _episode_fence WHERE {EPISODE_ERASURE_CLEAR}\n"
        f"WITH {bindings}\n"
    )


def row_marker_gate_cypher(var: str, bindings: str, *, id_prop: str) -> str:
    """The marker half of :func:`row_erasure_gate_cypher`, for a node that stores no namespace.

    Such a node would be read as belonging to the default silo, so the caller gates the node that
    owns it for the running-erase half.
    """
    return (
        f"OPTIONAL MATCH (_row_marker:{ERASURE_MARKER_LABEL})\n"
        f"WHERE _row_marker.subject_uuid = {var}.{id_prop}\n"
        f"WITH {bindings}, _row_marker WHERE _row_marker IS NULL\n"
        f"WITH {bindings}\n"
    )


def fence_idle_cypher(fence_var: str = "_ef") -> str:
    """True when no erase holds the fence matched by :func:`fence_idle_match_cypher`."""
    return f"coalesce(size({fence_var}.erasing_ops), 0) = 0"


def marker_absent_cypher(var: str, *, id_prop: str = "uuid") -> str:
    """G-q: true when no erase marker exists for ``var.<id_prop>`` (``turn_id`` for :TurnEvidence)."""
    return f"NOT EXISTS {{ MATCH (:{ERASURE_MARKER_LABEL} {{subject_uuid: {var}.{id_prop}}}) }}"


def turn_marker_absent_cypher(var: str) -> str:
    """G-q for a :TurnEvidence node ``var``: its erase marker is keyed on ``turn_id``, not ``uuid``."""
    return marker_absent_cypher(var, id_prop="turn_id")


def marker_absent_for_param_cypher(param: str) -> str:
    """G-q for a uuid passed as query parameter ``$param``."""
    return f"NOT EXISTS {{ MATCH (:{ERASURE_MARKER_LABEL} {{subject_uuid: ${param}}}) }}"
