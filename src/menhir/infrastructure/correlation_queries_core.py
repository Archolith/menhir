"""Provenance-guard constants and helpers for the correlation queries.

Part of menhir.infrastructure.correlation_queries; re-exported by that facade.
"""

from __future__ import annotations

import logging
from typing import Any
from menhir.infrastructure.cypher_dialect import CypherDialect, literal_identifier

logger = logging.getLogger("menhir.infrastructure.correlation_queries")


def merge_copy_sources(survivor_uuid: str, absorbed_uuid: str) -> list[str]:
    """The items whose text a merge copies: the sources of its write and of its forecast."""
    return [survivor_uuid, absorbed_uuid]


def undo_copy_sources(survivor_uuid: str) -> list[str]:
    """The items whose text a merge undo copies: the sources of its write and of its forecast."""
    return [survivor_uuid]


def _unchanged_since_phase_one(node: str, prop: str, param: str) -> str:
    """Null-safe `node.prop` is still exactly what Phase 1 read -- the Phase 2 race guard.

    A bare `n.p = $expected` can never hold when the property is absent: Cypher evaluates
    `null = null` to null, so the row drops and a node with no stored provenance would be permanently
    unmergeable. Coalescing both sides to a sentinel fixes that but BLURS the comparison -- absent and
    sentinel-valued become indistinguishable, so a concurrent writer setting the property TO the
    sentinel, or clearing it, slips past. Coercing malformed values to a sentinel is worse still: the
    Cypher side sees the raw value while the parameter says sentinel, so a node whose confidence is,
    say, a string could never merge again.

    This idiom keeps the comparison EXACT on every value the graph can hold -- numeric, string, list,
    or absent -- and treats "both absent" as unchanged without inventing a value for either side.
    """
    return (
        f"coalesce({node}.{prop} = ${param}, "
        f"{node}.{prop} IS NULL AND ${param} IS NULL)"
    )


GUARDED_PROVENANCE: tuple[tuple[str, str, str], ...] = (
    ("survivor", "source", "expected_survivor_source"),
    ("survivor", "sources", "expected_survivor_sources"),
    ("survivor", "source_confidence", "expected_survivor_confidence"),
    ("absorbed", "source", "expected_absorbed_source"),
    ("absorbed", "sources", "expected_absorbed_sources"),
    ("absorbed", "source_confidence", "expected_absorbed_confidence"),
    ("absorbed", "corroboration", "expected_absorbed_corroboration"),
)


_PROVENANCE_GUARD_CYPHER = "\n".join(
    f"              AND {_unchanged_since_phase_one(node, prop, param)}"
    for node, prop, param in GUARDED_PROVENANCE
)


def _moved_fact_where(dialect: CypherDialect) -> str:
    return (
        f"f.fact IS NOT NULL AND {dialect.is_string_not_null('f.uuid')} AND f.uuid <> '' "
        "AND peer.uuid IS NOT NULL AND peer.uuid <> survivor.uuid AND peer.uuid <> absorbed.uuid"
    )


_DYNAMIC_RESTORE_REL_BLOCKS = """            CALL {
                WITH a
                UNWIND $out_rels AS rel
                MATCH (peer {uuid: rel.peer_uuid})
                CREATE (a)-[r:$(rel.type)]->(peer)
                SET r += rel.properties
                RETURN count(r) AS out_restored
            }
            CALL {
                WITH a
                UNWIND $in_rels AS rel
                MATCH (peer {uuid: rel.peer_uuid})
                CREATE (peer)-[r:$(rel.type)]->(a)
                SET r += rel.properties
                RETURN count(r) AS in_restored
            }
"""


def _native_restore_rel_groups(
    out_rels: list[dict[str, Any]], in_rels: list[dict[str, Any]]
) -> tuple[list[tuple[str, str, str]], str, dict[str, Any]]:
    """Group restored relationships for FalkorDB's form of `_DYNAMIC_RESTORE_REL_BLOCKS`.

    Returns one ``(pattern, param, count)`` per (direction, literal type), the ``out_restored`` /
    ``in_restored`` sum expression, and the parameters. The Cypher that writes the properties is
    built by ``restore_merge_snapshot`` itself, so the erasure copier registry entry covers it.
    """
    groups: list[tuple[str, str, str]] = []
    params: dict[str, Any] = {}
    totals: dict[str, list[str]] = {"out": [], "in": []}
    for direction, rels in (("out", out_rels), ("in", in_rels)):
        by_type: dict[str, list[dict[str, Any]]] = {}
        for rel in rels:
            by_type.setdefault(rel["type"], []).append(rel)
        for index, (rel_type, group) in enumerate(sorted(by_type.items())):
            literal = literal_identifier(rel_type)
            param = f"{direction}_rels_{index}"
            count = f"{direction}_restored_{index}"
            params[param] = group
            totals[direction].append(count)
            pattern = (
                f"(a)-[r:{literal}]->(peer)" if direction == "out" else f"(peer)-[r:{literal}]->(a)"
            )
            groups.append((pattern, param, count))
    sums = ", ".join(f"{' + '.join(totals[d]) or '0'} AS {d}_restored" for d in ("out", "in"))
    return groups, sums, params
