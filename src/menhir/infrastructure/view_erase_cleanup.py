"""Graph reads and writes that blank Views retired by erasures done before #901.

A View is an ``:Entity`` carrying any of the three View markers, as the erases test it. Erasures before
#901 retired the dependent View versions without blanking their text and name fields; this
module finds those heads (a View whose ``retired_reason`` is an erasure reason), walks outgoing
``SUPERSEDES`` edges one hop at a time to every older View version, and applies the shared
``blank_view_text`` keep-list to the versions that are not current. It also clears the text and
key name fields left on ``:ViewProjectionRepair`` receipts.

All Cypher for the cleanup lives here; the service layer only coordinates these plain functions.
Every statement is portable across Neo4j and FalkorDB: one Cypher text, no engine switches, no
pattern comprehensions inside ``WHERE`` and no grouping by a list.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.view_erase_blank import (
    blank_view_text,
    blanked_property_names,
    scalar_view_kind_predicate,
)

#: Reasons an erase stamps on a View version it retires.
ERASED_RETIRED_REASONS: tuple[str, ...] = (
    "contributing_evidence_erased",
    "contributing_namespace_erased",
)

#: Maximum rows one write statement receives.
MAX_WRITE_ROWS: int = 200


def _is_view(variable: str) -> str:
    return f"NOT ({non_derived_view_cypher(variable)})"


_REASONS_LIST = ", ".join(f"'{reason}'" for reason in ERASED_RETIRED_REASONS)
_SCALAR_V = scalar_view_kind_predicate("coalesce(v.view_kind, '')")
_NOT_SCALAR_V = f"NOT ({_SCALAR_V})"
_SCALAR_R = scalar_view_kind_predicate("coalesce(r.view_kind, '')")
_NOT_SCALAR_R = f"NOT ({_SCALAR_R})"

_VIEW_PREDICATE = _is_view("v")
_NOT_CURRENT_PREDICATE = "NOT coalesce(v.view_current, v.qs_current, true)"
_HOLDS_SOMETHING_PREDICATE = (
    "any(k IN keys(v) WHERE NOT k IN $blanked)"
    " OR coalesce(v.name, '') <> ''"
    " OR coalesce(v.summary, '') <> ''"
    " OR coalesce(v.content, '') <> ''"
    f" OR (v.view_key IS NOT NULL AND {_NOT_SCALAR_V})"
)
# A claim copies the name fields to the claimed_* ones, and nothing clears the copies.
_RECEIPT_NAME_FIELDS: tuple[str, ...] = (
    "view_key",
    "predicate",
    "domain",
    "claimed_view_key",
    "claimed_predicate",
    "claimed_domain",
)
_RECEIPT_HOLDS_NAME = " OR ".join(f"coalesce(r.{f}, '') <> ''" for f in _RECEIPT_NAME_FIELDS)
_RECEIPT_CLEAR_NAMES = ",\n    ".join(
    f"r.{f} = CASE WHEN {_NOT_SCALAR_R} THEN null ELSE r.{f} END" for f in _RECEIPT_NAME_FIELDS
)
# A terminal receipt is never retried and its error is a fixed text, so on its own it stays; a
# retryable one gets a new error from its next attempt.
_RECEIPT_CLEAR_PREDICATE = (
    f"(({_NOT_SCALAR_R} AND ({_RECEIPT_HOLDS_NAME}))"
    " OR (NOT (coalesce(r.status, '') IN ['claimed', 'terminal_not_rebuildable'])"
    " AND coalesce(r.last_error, '') <> ''))"
)

_HEAD_PAGE_CYPHER = f"""
// view_erase_cleanup:list_heads
MATCH (n:Entity)
WHERE toString(n.uuid) > $after
  AND {_is_view("n")}
  AND n.retired_reason IN [{_REASONS_LIST}]
RETURN n.uuid AS uuid
ORDER BY uuid
LIMIT $limit
"""

_SUPERSEDES_CYPHER = f"""
// view_erase_cleanup:walk_supersedes
MATCH (newer:Entity)-[:SUPERSEDES]->(older:Entity)
WHERE newer.uuid IN $uuids
  AND {_is_view("newer")}
  AND {_is_view("older")}
RETURN DISTINCT newer.uuid AS parent, older.uuid AS uuid
ORDER BY parent, uuid
"""

_TARGET_VIEWS_CYPHER = f"""
// view_erase_cleanup:list_target_views
UNWIND $uuids AS candidate
MATCH (v:Entity {{uuid: candidate}})
WHERE {_VIEW_PREDICATE}
  AND {_NOT_CURRENT_PREDICATE}
  AND ({_HOLDS_SOMETHING_PREDICATE})
RETURN v.uuid AS uuid,
       coalesce(v.view_kind, '') AS view_kind,
       v.uuid IN $head_uuids AS is_head
ORDER BY uuid
"""

_BLANK_VIEWS_CYPHER = f"""
// view_erase_cleanup:blank_views
UNWIND $rows AS row
MATCH (v:Entity {{uuid: row.uuid}})
SET v.uuid = v.uuid
WITH row, v
WHERE {_VIEW_PREDICATE}
  AND {_NOT_CURRENT_PREDICATE}
  AND ({_HOLDS_SOMETHING_PREDICATE})
MATCH p = (h:Entity {{uuid: row.head}})-[:SUPERSEDES*0..]->(v)
WHERE h.retired_reason IN [{_REASONS_LIST}]
  AND all(n IN nodes(p) WHERE {_is_view("n")} AND 'Entity' IN labels(n))
WITH DISTINCT v
{blank_view_text("v")}
RETURN v.uuid AS uuid
"""

_LIST_RECEIPTS_CYPHER = f"""
// view_erase_cleanup:list_receipts
MATCH (r:ViewProjectionRepair)
WHERE toString(r.repair_key) > $after
  AND {_RECEIPT_CLEAR_PREDICATE}
RETURN r.repair_key AS repair_key
ORDER BY repair_key
LIMIT $limit
"""

_CLEAR_RECEIPTS_CYPHER = f"""
// view_erase_cleanup:clear_receipts
UNWIND $repair_keys AS repair_key
MATCH (r:ViewProjectionRepair {{repair_key: repair_key}})
SET r.repair_key = r.repair_key
WITH r
WHERE {_RECEIPT_CLEAR_PREDICATE}
SET {_RECEIPT_CLEAR_NAMES},
    r.last_error = CASE WHEN coalesce(r.status, '') <> 'claimed' THEN null ELSE r.last_error END
RETURN r.repair_key AS repair_key
"""


def list_head_uuids(store: GraphExecutor, *, after: str, limit: int) -> list[str]:
    """One page of erased-View head uuids, in uuid order (blank heads included)."""
    rows = store.execute(_HEAD_PAGE_CYPHER, params={"after": after, "limit": int(limit)})
    return [str(row["uuid"]) for row in rows]


def list_supersedes_edges(
    store: GraphExecutor, uuids: list[str]
) -> list[dict[str, str]]:
    """One outgoing SUPERSEDES hop from *uuids*, following only Entity Views."""
    rows = store.execute(_SUPERSEDES_CYPHER, params={"uuids": [str(u) for u in uuids]})
    return [
        {"parent": str(row["parent"]), "uuid": str(row["uuid"])}
        for row in rows
    ]


def walk_supersedes(
    store: GraphExecutor, head_uuids: list[str], *, page_size: int
) -> dict[str, str]:
    """Every candidate uuid mapped to one witness head uuid (itself for a head).

    The walk is one hop per statement, keeps its own ``seen`` set (so a cycle terminates), and
    chunks the frontier by *page_size*. It never traverses a non-View node.
    """
    witnesses: dict[str, str] = {str(uuid): str(uuid) for uuid in head_uuids}
    frontier = sorted(set(witnesses))
    while frontier:
        discovered: list[str] = []
        for start in range(0, len(frontier), page_size):
            chunk = frontier[start:start + page_size]
            for edge in list_supersedes_edges(store, chunk):
                parent, child = edge["parent"], edge["uuid"]
                if child in witnesses:
                    continue
                witnesses[child] = witnesses[parent]
                discovered.append(child)
        frontier = sorted(set(discovered))
    return witnesses


def list_target_views(
    store: GraphExecutor,
    candidate_uuids: list[str],
    *,
    head_uuids: list[str],
    page_size: int,
) -> list[dict[str, Any]]:
    """Candidate Views that are targets, paged over sorted candidate uuids.

    Each returned row holds only ``uuid``, ``view_kind`` and ``is_head``; no text, key, name or
    subject leaves the graph for this read.
    """
    ordered = sorted({str(uuid) for uuid in candidate_uuids})
    head_set = {str(uuid) for uuid in head_uuids}
    blanked = sorted(blanked_property_names())
    targets: list[dict[str, Any]] = []
    for start in range(0, len(ordered), page_size):
        chunk = ordered[start:start + page_size]
        page_heads = [uuid for uuid in chunk if uuid in head_set]
        rows = store.execute(
            _TARGET_VIEWS_CYPHER,
            params={"uuids": chunk, "head_uuids": page_heads, "blanked": blanked},
        )
        for row in rows:
            targets.append(
                {
                    "uuid": str(row["uuid"]),
                    "view_kind": str(row.get("view_kind") or ""),
                    "is_head": bool(row.get("is_head")),
                }
            )
    return targets


def write_blank_views(store: GraphExecutor, rows: list[dict[str, str]]) -> list[str]:
    """Blank the listed View rows in pages of at most 200, returning the uuids written."""
    ordered = sorted(rows, key=lambda row: str(row["uuid"]))
    blanked = sorted(blanked_property_names())
    written: list[str] = []
    for start in range(0, len(ordered), MAX_WRITE_ROWS):
        page = [
            {"uuid": str(row["uuid"]), "head": str(row["head"])}
            for row in ordered[start:start + MAX_WRITE_ROWS]
        ]
        result = store.execute(
            _BLANK_VIEWS_CYPHER,
            params={"rows": page, "blanked": blanked},
        )
        written.extend(str(row["uuid"]) for row in result)
    return written


def list_receipt_keys(store: GraphExecutor, *, after: str, limit: int) -> list[str]:
    """One page of repair receipt keys that still hold something to clear."""
    rows = store.execute(
        _LIST_RECEIPTS_CYPHER,
        params={"after": after, "limit": int(limit)},
    )
    return [str(row["repair_key"]) for row in rows]


def list_all_receipt_keys(store: GraphExecutor, page_size: int) -> list[str]:
    """Every repair receipt key that still holds something to clear, read page by page."""
    keys: list[str] = []
    after = ""
    while True:
        page = list_receipt_keys(store, after=after, limit=page_size)
        if not page:
            break
        keys.extend(page)
        after = page[-1]
        if len(page) < page_size:
            break
    return keys


def write_clear_receipts(store: GraphExecutor, repair_keys: list[str]) -> list[str]:
    """Clear the listed receipt keys in pages of at most 200, returning keys written."""
    ordered = sorted({str(key) for key in repair_keys})
    written: list[str] = []
    for start in range(0, len(ordered), MAX_WRITE_ROWS):
        page = ordered[start:start + MAX_WRITE_ROWS]
        result = store.execute(
            _CLEAR_RECEIPTS_CYPHER,
            params={"repair_keys": page},
        )
        written.extend(str(row["repair_key"]) for row in result)
    return written


def clear_old_receipts(store: GraphExecutor, *, page_size: int = MAX_WRITE_ROWS) -> int:
    """Clear names and old error text from every repair receipt that holds any; returns the count.

    Runs at every normal start: a claimed receipt keeps its error until the claim ends, and a process of
    an older version can still write names.
    """
    if page_size < 1:
        raise ValueError("page_size must be positive")
    return len(write_clear_receipts(store, list_all_receipt_keys(store, page_size)))


__all__ = [
    "ERASED_RETIRED_REASONS",
    "MAX_WRITE_ROWS",
    "clear_old_receipts",
    "list_all_receipt_keys",
    "list_head_uuids",
    "list_receipt_keys",
    "list_supersedes_edges",
    "list_target_views",
    "walk_supersedes",
    "write_blank_views",
    "write_clear_receipts",
]
