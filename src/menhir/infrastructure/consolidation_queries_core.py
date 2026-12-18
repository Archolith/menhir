"""Shared constants and Cypher fragments for the consolidation-query modules.

Part of menhir.infrastructure.consolidation_queries; re-exported by that facade.
"""

from __future__ import annotations

import hashlib
import logging
import re

from menhir.domain.namespace import edge_create_namespace_cypher
from menhir.domain.recall import adjacency_edge_pattern
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import (
    destructive_retention_allowed_cypher,
    same_tenant_cypher,
)
from menhir.infrastructure.cypher import non_derived_view_cypher


# Kept under the original logger name after the split into topic modules.
logger = logging.getLogger("menhir.infrastructure.consolidation_queries")

# Bounded per run; least-recent selection rotates past records skipped by policy.
_DECAY_CANDIDATE_LIMIT = 500


def automatic_lifecycle_protection_cypher(variable: str = "n") -> str:
    """Exclude derived Views and evidence retained by a live FACT View.

    FACT Views are ``:Entity`` nodes; their evidence-to-View ``MENTIONS`` relationship is the
    authoritative automatic-retention signal.  Explicit erasure repositories intentionally do not
    use this predicate: authorized erasure retires dependent Views before deleting their evidence.
    """
    non_derived = non_derived_view_cypher(variable)
    return (
        f"{non_derived} "
        "AND NOT EXISTS { "
        f"MATCH ({variable})-[:MENTIONS]->(retaining_view:Entity) "
        "WHERE coalesce(retaining_view.is_view, false) "
        "AND coalesce(retaining_view.view_current, retaining_view.qs_current, true) "
        "AND NOT coalesce(retaining_view.retired, false) }"
    )


def lifecycle_mutation_protection_cypher(variable: str = "n") -> str:
    """Automatic lifecycle protection plus exclusion of memory-retired nodes."""

    return (
        f"{automatic_lifecycle_protection_cypher(variable)} "
        f"AND NOT {memory_retired_cypher(variable, native=False)}"
    )


def harmful_automatic_mutation_allowed_cypher(variable: str = "n") -> str:
    """Guard destructive automation without changing beneficial lifecycle behavior."""

    return (
        f"{automatic_lifecycle_protection_cypher(variable)} "
        f"AND {destructive_retention_allowed_cypher(variable, native=False)} "
        f"AND NOT {memory_retired_cypher(variable, native=False)}"
    )


#: A removed node with more eligible neighbours than this is not bridged: k neighbours would add
#: k(k-1)/2 edges, so a hub would otherwise flood the graph with weak links.
MAX_BRIDGE_NEIGHBOURS = 20

#: Write-lock token set and removed in one statement by the conflict writers (see graph_text_inventory).
CONFLICT_RESOLVE_LOCK = "_conflict_resolve_lock"


class ConflictResolveRefused(ValueError):
    """A resolve that was refused as a whole: nothing was changed. ``reason`` names the check."""

    def __init__(self, reason: str, detail: str = "") -> None:
        suffix = f": {detail}" if detail else ""
        super().__init__(f"Conflict resolve refused ({reason}){suffix}. Nothing was changed.")
        self.reason = reason


def _bridge_neighbour_filter_cypher(
    removed: str, neighbor: str, excluded: str, extra: tuple[str, ...] = ()
) -> str:
    """WHERE body selecting the neighbours a removed node may bridge.

    Neighbours are reached over ``adjacency_edge_pattern()`` only (the edges recall treats as
    adjacency); ANCHORED_TO, SUPERSEDES, NEXT_EPISODE and evidence edges are not adjacency, so a
    cross-domain anchor or a supersession chain never becomes a semantic bridge. ``excluded`` is a
    Cypher list expression of the nodes being removed. A neighbour waiting for rederive (an erase
    scrub) is never given a new link.
    """
    clauses = [
        f"{neighbor}.structure_role IS NULL",
        non_derived_view_cypher(neighbor),
        f"coalesce({neighbor}.freshness, '') <> 'GONE'",
        f"NOT coalesce({neighbor}.rederive_pending, false)",
        f"NOT {memory_retired_cypher(neighbor, native=False)}",
        f"NOT {neighbor}.uuid IN {excluded}",
        # Bridges stay in the removed node's tenant: an existing cross-tenant edge on it must not
        # become a new link between two other tenants' nodes.
        same_tenant_cypher(removed, neighbor),
        *extra,
    ]
    return "\n              AND ".join(clauses)


def bridge_cypher(
    *,
    excluded: str,
    removed: str = "n",
    neighbor_filters: tuple[str, ...] = (),
    pair_filters: tuple[str, ...] = (),
    has_write_scope: bool = False,
) -> str:
    """Cypher block that bridges the neighbours of the bound node ``removed``.

    Shared by ``bridge_and_delete`` and ``bridge_edges_for_nodes``. Yields one row with
    ``edges_bridged`` (edges THIS block created), ``bridge_uuids`` (their uuids) and
    ``bridge_skipped`` (true when the node had more than ``MAX_BRIDGE_NEIGHBOURS`` eligible
    neighbours, so nothing was bridged). Neighbours are collected only up to the cap plus one.

    Each neighbour is write-locked (in uuid order; a deadlock with another locker is detected by
    Neo4j and retried) and re-checked
    before the pair MERGE: under read-committed a concurrent bridger of the same pair would
    otherwise create it twice. A pair already joined by any adjacency edge gets no new edge, and
    the MERGE is undirected between two bound nodes, so at most one RELATES_TO per unordered pair.
    A new edge carries ``created_at = datetime.statement()``, which is constant for the statement
    and cannot equal an edge made before it, and ``bridged_from``; counting both counts only edges
    created here.
    """
    adjacency = adjacency_edge_pattern()
    where = _bridge_neighbour_filter_cypher(removed, "neighbor", excluded, neighbor_filters)
    # The conflict-resolution caller can prove a write scope, unlike the decay sweep.
    # Retain the still-bound removed node until the pair is locked and the edge is created.
    removed_binding = f", {removed}" if has_write_scope else ""
    owner_stamp = (
        f",\n                                  r.namespace = {edge_create_namespace_cypher(removed, 'a', 'b')}"
        if has_write_scope else ""
    )
    pair_where = "".join(f"\n                  AND {f}" for f in pair_filters)
    return f"""
            CALL {{
                WITH {removed}
                CALL {{
                    WITH {removed}
                    OPTIONAL MATCH ({removed})-[:{adjacency}]-(neighbor:Entity)
                    WHERE {where}
                    WITH DISTINCT neighbor LIMIT {MAX_BRIDGE_NEIGHBOURS + 1}
                    RETURN collect(neighbor) AS neighbors
                }}
                WITH {removed}.uuid AS removed_uuid, neighbors{removed_binding},
                     size(neighbors) > {MAX_BRIDGE_NEIGHBOURS} AS hub
                CALL {{
                    WITH removed_uuid, neighbors, hub{removed_binding}
                    WITH removed_uuid{removed_binding}, CASE WHEN hub THEN [] ELSE neighbors END AS pool
                    UNWIND pool AS locked
                    WITH removed_uuid, locked{removed_binding} ORDER BY locked.uuid
                    SET locked._bridge_lock = true
                    REMOVE locked._bridge_lock
                    WITH removed_uuid, locked{removed_binding}
                    WHERE coalesce(locked.freshness, '') <> 'GONE'
                      AND NOT coalesce(locked.rederive_pending, false)
                      AND NOT {memory_retired_cypher("locked", native=False)}
                    WITH removed_uuid{removed_binding}, collect(locked) AS pool
                    UNWIND pool AS a
                    UNWIND pool AS b
                    WITH removed_uuid, a, b{removed_binding}
                    WHERE a.uuid < b.uuid{pair_where}
                      AND NOT EXISTS {{ (a)-[:{adjacency}]-(b) }}
                    MERGE (a)-[r:RELATES_TO]-(b)
                    ON CREATE SET r.uuid = randomUUID(),
                                  r.type = 'bridged',
                                  r.bridged_from = removed_uuid,
                                  r.weight = 1.0,
                                  r.source = 'system-derived',
                                  r.scope = 'PERSISTENT',
                                  r.created_at = datetime.statement(),
                                  r.last_traversed = datetime(){owner_stamp}
                    RETURN count(CASE WHEN r.created_at = datetime.statement()
                                       AND r.bridged_from = removed_uuid THEN 1 END) AS edges_bridged,
                           collect(CASE WHEN r.created_at = datetime.statement()
                                         AND r.bridged_from = removed_uuid THEN r.uuid END) AS bridge_uuids
                }}
                RETURN edges_bridged, bridge_uuids, hub AS bridge_skipped
            }}"""


def summary_sha256(text: str) -> str:
    """Marker binding a stored ``original_content`` to the summary of the compression that wrote it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _content_overlap_ratio(left: str | None, right: str | None) -> float:
    """Compute simple Jaccard overlap ratio over lowercase token sets."""

    left_tokens = set(re.findall(r"[A-Za-z0-9_]+", (left or "").lower()))
    right_tokens = set(re.findall(r"[A-Za-z0-9_]+", (right or "").lower()))
    if not left_tokens and not right_tokens:
        return 1.0
    union = left_tokens | right_tokens
    if not union:
        return 0.0
    intersection = left_tokens & right_tokens
    return len(intersection) / len(union)
