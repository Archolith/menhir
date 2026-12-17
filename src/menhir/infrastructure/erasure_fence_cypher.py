"""Cypher fragments of the erasure fence that carry no imports.

Split out of ``erasure_fence`` so shared read queries (``base.graph_reads``) can use them without
importing ``erasure_fence``, whose engine helpers import the repository modules that import those
reads. ``erasure_fence`` re-exports every name here.
"""

from __future__ import annotations

#: Label of the permanent per-uuid erase marker.
ERASURE_MARKER_LABEL = "ErasureMarker"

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


def fence_idle_cypher(fence_var: str = "_ef") -> str:
    """True when no erase holds the fence matched by :func:`fence_idle_match_cypher`."""
    return f"coalesce(size({fence_var}.erasing_ops), 0) = 0"
