"""The indexes a running FalkorDB install has, for tests that open a bare graph file.

FalkorDB plans a statement differently once an index exists, and can then fail one that works on
a graph with no indexes, so an erase or View test on a bare file does not prove the real case.
The installed set therefore holds both Menhir's schema and every range index Graphiti creates at
startup on FalkorDB, on nodes and on relationships.
"""

from __future__ import annotations

import re
from typing import Any

from graphiti_core.driver.driver import GraphProvider
from graphiti_core.graph_queries import get_range_indices

from menhir.infrastructure.falkor_schema import (
    INDEXES,
    activate_scalar_state,
    bootstrap_phase_one,
    ensure_evidence_lifecycle_schema,
)
from menhir.infrastructure.schema import GRAPHITI_OWNED_INDEXES

_NODE_INDEX_RE = re.compile(r"^CREATE INDEX FOR \(\w+:(\w+)\) ON \((.+)\)$")
_EDGE_INDEX_RE = re.compile(r"^CREATE INDEX FOR \(\)-\[\w+:(\w+)\]-\(\) ON \((.+)\)$")


def _parse_range_index(statement: str) -> tuple[str, str, list[str]]:
    """Return the entity type, label and properties of one Graphiti FalkorDB index statement."""
    match = _NODE_INDEX_RE.match(statement)
    entity_type = "NODE"
    if match is None:
        match = _EDGE_INDEX_RE.match(statement)
        entity_type = "RELATIONSHIP"
    if match is None:
        raise ValueError(f"Unrecognized FalkorDB range index statement: {statement!r}")
    label, properties = match.group(1), match.group(2)
    return entity_type, label, [entry.strip().rsplit(".", 1)[-1] for entry in properties.split(",")]


def _indexed_properties(repo: Any) -> dict[tuple[str, str], set[str]]:
    indexed: dict[tuple[str, str], set[str]] = {}
    for row in repo.execute("CALL db.indexes()", timeout_s=3):
        key = (row.get("entitytype"), row.get("label"))
        types = row.get("types", {})
        indexed.setdefault(key, set()).update(p for p, kinds in types.items() if "RANGE" in kinds)
    return indexed


def _is_already_indexed(exc: Exception) -> bool:
    """FalkorDB refuses a second index on an attribute; anything else is a real failure."""
    return "already indexed" in str(exc).lower()


def _single_property_index(entity_type: str, label: str, prop: str) -> str:
    if entity_type == "NODE":
        return f"CREATE INDEX FOR (n:{label}) ON (n.{prop})"
    return f"CREATE INDEX FOR ()-[e:{label}]-() ON (e.{prop})"


def build_installed_indexes(repo: Any) -> None:
    """Create Menhir's schema plus every range index Graphiti creates at startup.

    Graphiti's FalkorDB driver creates one range index per statement, several properties at a
    time on nodes and on relationships. FalkorDB errors when an attribute is already indexed, so
    each missing property is created on its own and only that error is tolerated.
    """
    bootstrap_phase_one(repo)
    ensure_evidence_lifecycle_schema(repo)
    activate_scalar_state(repo)
    graph = repo._get_db().select_graph(repo.database)
    for name in sorted(GRAPHITI_OWNED_INDEXES):
        label, properties, kind = INDEXES[name]
        if kind == "RANGE":
            graph.create_node_range_index(label, *properties)
    indexed = _indexed_properties(repo)
    for statement in get_range_indices(GraphProvider.FALKORDB):
        entity_type, label, properties = _parse_range_index(statement)
        existing = indexed.get((entity_type, label), set())
        for prop in properties:
            if prop in existing:
                continue
            try:
                graph.query(_single_property_index(entity_type, label, prop))
            except Exception as exc:
                if not _is_already_indexed(exc):
                    raise
