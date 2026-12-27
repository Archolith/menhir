"""Crash-recovery erasure receipt helpers for Neo4j and FalkorDB.

Builds the Cypher snippet that records erasure/purge receipts and provides
small helpers to read and clear those receipts through a store handle.  The
store only needs an ``execute(query, params=...)`` method; no driver-specific
types are imported here.
"""

from typing import Any, Iterable, Protocol

__all__ = [
    "receipt_clause",
    "read_receipt",
    "read_receipt_nodes",
    "merge_receipt_nodes",
    "receipt_unknown",
    "clear_receipt",
]


class Store(Protocol):
    """Duck-typed store handle: anything with ``execute(query, params=...)``."""

    def execute(self, query: str, params: dict[str, Any]) -> Iterable[Any]:
        """Execute *query* with *params* and return an iterable of records."""


def receipt_clause(deleted: str, flagged: str, unknown: str | None = None) -> str:
    """Return a Cypher FOREACH clause for an erasure purge receipt.

    The returned text is a complete clause meant to be spliced between a
    ``WITH`` and a ``RETURN``.  It merges one
    ``ErasurePurgeReceipt {op_id: $receipt_op, target_uuid: $node_uuid}`` node
    and appends the trusted expression strings *deleted* and *flagged* to the
    node's list properties.

    The receipt is only created when ``$receipt_op`` is bound and at least one
    of the two expressions evaluates to a non-empty list, so no receipt node
    is created when both expressions are empty.

    *unknown* counts derived items left in place for want of provenance. A positive count also
    creates the receipt, which keeps the largest count seen for the node. Without *unknown* the
    text is unchanged.
    """
    unknown_when = f" OR coalesce({unknown}, 0) > 0" if unknown else ""
    unknown_set = (
        f", receipt.unknown = CASE WHEN coalesce({unknown}, 0) > coalesce(receipt.unknown, 0) "
        f"THEN coalesce({unknown}, 0) ELSE coalesce(receipt.unknown, 0) END"
        if unknown
        else ""
    )
    return (
        "\nFOREACH (_receipt IN CASE WHEN $receipt_op IS NOT NULL "
        f"AND (size(coalesce({deleted}, [])) > 0 OR size(coalesce({flagged}, [])) > 0{unknown_when}) "
        "THEN [1] ELSE [] END | "
        "MERGE (receipt:ErasurePurgeReceipt {op_id: $receipt_op, target_uuid: $node_uuid}) "
        f"SET receipt.deleted = coalesce(receipt.deleted, []) + coalesce({deleted}, []), "
        f"receipt.flagged = coalesce(receipt.flagged, []) + coalesce({flagged}, []){unknown_set})\n"
    )


def _record_field(record: object, name: str) -> object:
    """Return field *name* from a mapping- or attribute-style record."""
    try:
        return record[name]  # type: ignore[index]
    except (TypeError, KeyError):
        return getattr(record, name)


def _uuid_list(value: object) -> list[str]:
    """Coerce a stored property value to a list of UUID strings."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(item) for item in value]
    return [str(value)]


#: One receipt node as read: ``(target_uuid, deleted, flagged, unknown)``.
ReceiptNode = tuple[str, list[str], list[str], int]


def receipt_unknown(node: tuple) -> int:
    """The node's unknown-provenance count; 0 for a node that carries none."""
    return int(node[3] or 0) if len(node) > 3 else 0


def _count_of(record: object) -> int:
    """The receipt's ``unknown`` count; 0 when the row has none."""
    try:
        return int(_record_field(record, "unknown") or 0)
    except AttributeError:
        return 0


def _target_of(record: object) -> str:
    """The receipt's ``target_uuid``; blank when the row has none (only ``clear_receipt`` needs it)."""
    try:
        return str(_record_field(record, "target_uuid"))
    except AttributeError:
        return ""


def read_receipt_nodes(store: Store, op_id: str) -> list[ReceiptNode]:
    """Return every receipt node of *op_id* with its lists as stored, for ``clear_receipt``."""
    query = (
        "MATCH (r:ErasurePurgeReceipt {op_id: $op_id}) "
        "RETURN r.target_uuid AS target_uuid, coalesce(r.deleted, []) AS deleted, "
        "coalesce(r.flagged, []) AS flagged, coalesce(r.unknown, 0) AS unknown"
    )
    return [
        (
            _target_of(record),
            _uuid_list(_record_field(record, "deleted")),
            _uuid_list(_record_field(record, "flagged")),
            _count_of(record),
        )
        for record in store.execute(query, params={"op_id": op_id})
    ]


def merge_receipt_nodes(nodes: Iterable[ReceiptNode]) -> tuple[set[str], set[str]]:
    """Union the lists of *nodes* into ``(deleted, flagged)``.

    ``deleted`` takes priority: a UUID appearing in both lists is reported only as deleted.
    """
    deleted: set[str] = set()
    flagged: set[str] = set()
    for node in nodes:
        deleted.update(node[1])
        flagged.update(node[2])
    flagged.difference_update(deleted)
    return deleted, flagged


def read_receipt(store: Store, op_id: str) -> tuple[set[str], set[str]]:
    """Return ``(deleted, flagged)`` UUID sets for receipt *op_id*."""
    return merge_receipt_nodes(read_receipt_nodes(store, op_id))


def clear_receipt(store: Store, op_id: str, nodes: Iterable[ReceiptNode] | None = None) -> None:
    """Delete only the ``ErasurePurgeReceipt`` nodes for *op_id*.

    With ``nodes``, each node is deleted only while its lists still equal those read, so entries
    another attempt appended since the read are not lost before they reach the sidecar.
    """
    match = "MATCH (r:ErasurePurgeReceipt {op_id: $op_id}) "
    if nodes is None:
        statements = [(match + "DELETE r", {"op_id": op_id})]
    else:
        unchanged = (
            "WHERE r.target_uuid = $target_uuid AND coalesce(r.deleted, []) = $deleted "
            "AND coalesce(r.flagged, []) = $flagged AND coalesce(r.unknown, 0) = $unknown "
        )
        statements = [
            (
                match + unchanged + "DELETE r",
                {
                    "op_id": op_id,
                    "target_uuid": node[0],
                    "deleted": node[1],
                    "flagged": node[2],
                    "unknown": receipt_unknown(node),
                },
            )
            for node in nodes
        ]
    for query, params in statements:
        store.execute(query, params=params)
