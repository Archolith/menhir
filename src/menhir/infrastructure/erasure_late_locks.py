"""Claim participant locks on entities an erase only found late.

Caller owns the transaction: nothing here commits or rolls back.
"""

from __future__ import annotations

import sqlite3

from menhir.clock import utc_now_iso as _utc_now_iso

#: Bound-variable chunk for the IN list of late-found uuids.
_CHUNK = 500


class LateEntityLockedError(RuntimeError):
    """A late-found entity is locked by another PREPARED operation.

    Raised before anything is written, so a refused claim leaves the journal untouched. The
    message names no uuid.
    """


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    """Whether the sidecar holds a table called ``name``."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _lock_holders(
    conn: sqlite3.Connection, late: set[str]
) -> dict[str, tuple[str, str | None]]:
    """Map each locked uuid in ``late`` to its ``(holder_op_id, journal_state)``."""
    holders: dict[str, tuple[str, str | None]] = {}
    wanted = sorted(late)
    for start in range(0, len(wanted), _CHUNK):
        chunk = wanted[start : start + _CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT l.entity_uuid, l.op_id, o.state FROM graph_operation_locks AS l "
            "LEFT JOIN graph_operations AS o ON o.op_id = l.op_id "
            f"WHERE l.entity_uuid IN ({placeholders})",
            chunk,
        ).fetchall()
        for entity_uuid, holder, state in rows:
            holders[str(entity_uuid)] = (str(holder), state)
    return holders


def _classify(
    late: set[str], holders: dict[str, tuple[str, str | None]], op_id: str
) -> tuple[set[str], set[str]]:
    """Split ``late`` into claimable uuids and uuids held by another operation."""
    claimed: set[str] = set()
    held: set[str] = set()
    for entity_uuid in late:
        holder = holders.get(entity_uuid)
        if holder is None or holder[0] == op_id:
            claimed.add(entity_uuid)
        elif holder[1] == "PREPARED":
            raise LateEntityLockedError(
                "a late-found entity is locked by another prepared operation"
            )
        else:
            held.add(entity_uuid)
    return claimed, held


def _write_claims(
    conn: sqlite3.Connection, op_id: str, operation_kind: str, claimed: set[str]
) -> None:
    """Insert the missing locks for ``claimed`` and drop this op's HELD_ENTITY rows for them."""
    if not claimed:
        return
    now = _utc_now_iso()
    for entity_uuid in sorted(claimed):
        conn.execute(
            "INSERT OR IGNORE INTO graph_operation_locks "
            "(entity_uuid, op_id, operation_kind, created_at) VALUES (?, ?, ?, ?)",
            (entity_uuid, op_id, operation_kind, now),
        )
    if not _has_table(conn, "erasure_subjects"):
        return
    conn.executemany(
        "DELETE FROM erasure_subjects "
        "WHERE op_id = ? AND subject_type = 'HELD_ENTITY' AND subject_value = ?",
        [(op_id, entity_uuid) for entity_uuid in sorted(claimed)],
    )


def claim_late_entities(
    conn: sqlite3.Connection,
    *,
    op_id: str,
    operation_kind: str,
    late: set[str],
) -> tuple[set[str], set[str]]:
    """Claim participant locks for ``late`` and return ``(claimed, held)``.

    A free uuid, or one this op already locks, is claimed: its lock is inserted if missing and
    any HELD_ENTITY row this op recorded for it is deleted. A uuid locked by another PREPARED
    op raises :class:`LateEntityLockedError` before anything is written; one locked by any
    other op (another state, or no journal row) is returned as held and left untouched.

    Caller owns the transaction: this never commits. The journal and subject tables must
    already exist.
    """
    holders = _lock_holders(conn, late)
    claimed, held = _classify(late, holders, op_id)
    _write_claims(conn, op_id, operation_kind, claimed)
    return claimed, held
