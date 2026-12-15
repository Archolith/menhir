"""Crash-recovery erasure receipt helpers for Neo4j and FalkorDB.

Builds the Cypher snippet that records erasure/purge receipts and provides
small helpers to read and clear those receipts through a store handle.  The
store only needs an ``execute(query, params=...)`` method; no driver-specific
types are imported here.
"""

from typing import Any, Iterable, Protocol

__all__ = ["receipt_clause", "read_receipt", "clear_receipt"]


class Store(Protocol):
    """Duck-typed store handle: anything with ``execute(query, params=...)``."""

    def execute(self, query: str, params: dict[str, Any]) -> Iterable[Any]:
        """Execute *query* with *params* and return an iterable of records."""


def receipt_clause(deleted: str, flagged: str) -> str:
    """Return a Cypher FOREACH clause for an erasure purge receipt.

    The returned text is a complete clause meant to be spliced between a
    ``WITH`` and a ``RETURN``.  It merges one
    ``ErasurePurgeReceipt {op_id: $receipt_op, target_uuid: $node_uuid}`` node
    and appends the trusted expression strings *deleted* and *flagged* to the
    node's list properties.

    The receipt is only created when ``$receipt_op`` is bound and at least one
    of the two expressions evaluates to a non-empty list, so no receipt node
    is created when both expressions are empty.
    """
    return (
        "\nFOREACH (_receipt IN CASE WHEN $receipt_op IS NOT NULL "
        f"AND (size(coalesce({deleted}, [])) > 0 OR size(coalesce({flagged}, [])) > 0) "
        "THEN [1] ELSE [] END | "
        "MERGE (receipt:ErasurePurgeReceipt {op_id: $receipt_op, target_uuid: $node_uuid}) "
        f"SET receipt.deleted = coalesce(receipt.deleted, []) + coalesce({deleted}, []), "
        f"receipt.flagged = coalesce(receipt.flagged, []) + coalesce({flagged}, []))\n"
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


def read_receipt(store: Store, op_id: str) -> tuple[set[str], set[str]]:
    """Return ``(deleted, flagged)`` UUID sets for receipt *op_id*.

    Reads every ``ErasurePurgeReceipt`` node with the given ``op_id`` and unions
    their ``deleted`` and ``flagged`` properties.  ``deleted`` takes priority:
    a UUID appearing in both lists is reported only as deleted.
    """
    query = (
        "MATCH (r:ErasurePurgeReceipt {op_id: $op_id}) "
        "RETURN coalesce(r.deleted, []) AS deleted, "
        "coalesce(r.flagged, []) AS flagged"
    )
    records = store.execute(query, params={"op_id": op_id})
    deleted: set[str] = set()
    flagged: set[str] = set()
    for record in records:
        deleted.update(_uuid_list(_record_field(record, "deleted")))
        flagged.update(_uuid_list(_record_field(record, "flagged")))
    flagged.difference_update(deleted)
    return deleted, flagged


def clear_receipt(store: Store, op_id: str) -> None:
    """Delete only the ``ErasurePurgeReceipt`` nodes for *op_id*."""
    query = "MATCH (r:ErasurePurgeReceipt {op_id: $op_id}) DELETE r"
    store.execute(query, params={"op_id": op_id})
