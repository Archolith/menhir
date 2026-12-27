"""Durable erasure-subject inventory store.

An explicit erasure must persist WHICH subjects it is erasing BEFORE it destroys graph
discoverability. Once the graph namespace is deleted it can no longer be queried for the
UUIDs that still need sidecar cleanup, so a crash mid-erasure would strand content forever.
This store is that durable inventory: a normalized membership table keyed by erasure
operation id, so a large namespace erase stays bounded and resumable.

The table stores identifiers and status ONLY. It must never hold memory text, payload
previews, or snapshots -- the whole point is that the erasure record does not itself retain
the erased content. Reading this table after an erasure must reveal nothing about what was
erased beyond which subject keys were targeted.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from menhir.infrastructure.telemetry import connect_telemetry_db, default_telemetry_db_path
from menhir.infrastructure.telemetry.erasure_inventory import CLOSURE_SUBJECT_TYPES
from menhir.clock import utc_now_iso as _utc_now_iso
from menhir.domain.self_identity import self_uuids_for_namespace

# Closed enum of subject kinds a read-suppression check can ask about. Kept as a plain
# frozenset so callers pass validated strings.
# DERIVED_UUID: a derived entity/fact an erasure removed (#423); purged, never replayed as a delete.
# FLAGGED_UUID: a live shared item (e.g. memory_revisions) whose content columns are purged; the
# row is never deleted and the uuid is never denylisted.
# CONTEXT_HOLDER_UUID: a live publish that read closure text; only prompt-bearing telemetry
# columns are purged (erasure_inventory.CONTEXT_HOLDER_COLUMNS); never denylisted.
# GRAPH_MEMBER: `<label>|<sha256>` of a graph node a namespace erase may delete (ADR 0028 decision
# 6). It has no sidecar text to purge, so ``record_subjects`` stores it with ``purged_at`` already
# set: every "unpurged" reader ignores it, also in an older version. It never enters
# CLOSURE_SUBJECT_TYPES, the denylist or a purge bucket.
# DEPARTED_UUID: a node that already left the graph before a namespace erase; its sidecar
# history is purged and denylisted, but it is never a graph delete target.
# INVENTORY_RESTORED: marker recorded in the same call that restores an operator-named subject
# when a row's recorded subjects were missing. Value is the fixed text ``memory`` or ``namespace``.
# Born purged, never in CLOSURE_SUBJECT_TYPES, the denylist or a purge bucket.
# HELD_ENTITY: an entity uuid this op found late but could not lock; value is that uuid. Born
# purged, never in CLOSURE_SUBJECT_TYPES, the denylist or a purge bucket.
INVENTORY_RESTORED = "INVENTORY_RESTORED"
HELD_ENTITY = "HELD_ENTITY"
SUBJECT_TYPES = frozenset(
    {
        "NODE_UUID", "NAMESPACE", "EPISODE_UUID", "SESSION_ID", "DERIVED_UUID",
        "FLAGGED_UUID", "CONTEXT_HOLDER_UUID", "GRAPH_MEMBER", "DEPARTED_UUID",
        INVENTORY_RESTORED, HELD_ENTITY,
    }
)

#: Subject types with no sidecar text to purge: stored already purged.
_BORN_PURGED_SUBJECT_TYPES = frozenset({"GRAPH_MEMBER", INVENTORY_RESTORED, HELD_ENTITY})

_EXPLICIT_ERASURE_KIND = "EXPLICIT_ERASURE"


class ErasureSubjectError(Exception):
    """Raised when a subject_type is not one of the recognised SUBJECT_TYPES."""


_LOOKUP_CHUNK = 500


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def suppressed_node_uuids(db_path, candidates) -> frozenset[str]:
    """Of ``candidates``, which node uuids a live (unpurged) erasure covers.

    One query for the whole set, so a page of rows costs a single lookup instead of one per
    row. Used by sidecar readers that return content keyed by node uuid: between a committed
    erasure intent and a finished purge the rows still hold the text, and that window is
    exactly when the supposedly erased content would otherwise be served.

    Fails CLOSED -- an error suppresses every candidate. Serving content this exists to
    withhold is worse than a read returning nothing.
    """
    wanted = [str(c) for c in candidates if c]
    if not wanted:
        return frozenset()
    try:
        with contextlib.closing(connect_telemetry_db(db_path)) as conn, conn:
            # No table means no erasure has ever been recorded against this database, so
            # nothing is suppressed. That is positive evidence, not a failure -- unlike a query
            # error, which cannot distinguish "no erasures" from "cannot tell". Treating the
            # missing table as fail-closed suppressed EVERY content read on any deployment
            # where erasure had never run.
            found: set[str] = set()
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='erasure_subjects'"
            ).fetchone()
            denylist = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='erased_subject_denylist'"
            ).fetchone()
            # Chunked so a large candidate set stays under SQLite's bound-variable limit.
            for start in range(0, len(wanted), _LOOKUP_CHUNK):
                chunk = wanted[start : start + _LOOKUP_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                if exists is not None:
                    found.update(
                        str(r[0])
                        for r in conn.execute(
                            "SELECT DISTINCT subject_value FROM erasure_subjects "
                            # CF-335: a flagged live item's node-keyed rows quote the
                            # erased text until its column purge finishes.
                            "WHERE subject_type IN ('NODE_UUID', 'DERIVED_UUID', 'FLAGGED_UUID', 'DEPARTED_UUID', 'EPISODE_UUID') "
                            f"AND purged_at IS NULL AND subject_value IN ({placeholders})",
                            chunk,
                        ).fetchall()
                    )
                # The denylist outlives purged_at: a purged subject stays suppressed forever.
                if denylist is not None:
                    found.update(
                        str(r[0])
                        for r in conn.execute(
                            "SELECT subject_value FROM erased_subject_denylist "
                            f"WHERE subject_value IN ({placeholders})",
                            chunk,
                        ).fetchall()
                    )
        return frozenset(found)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "erasure suppression lookup failed; suppressing all %d candidates",
            len(wanted),
            exc_info=True,
        )
        return frozenset(wanted)




@dataclass
class ErasureSubjectStore:
    """The ``erasure_subjects`` table: the durable receipt of an in-flight erasure.

    Rows record only an erasure operation id, a subject identifier, and its purge status --
    never any of the erased content. The ``purged_at`` stamp turns a read-suppression
    predicate ("is this subject being erased right now") and a resumed-erasure worklist
    ("which subjects still need cleanup") into the same query.
    """

    db_path: Path = field(default_factory=default_telemetry_db_path)
    _initialized: bool = field(default=False, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    # ------------------------------------------------------------------ schema
    def ensure_ready(self) -> None:
        """Ready the tables now, for a caller about to open its own write transaction.

        The first call writes on its own connection, which that transaction would block.
        """
        self._ensure_ready()

    def _ensure_ready(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(connect_telemetry_db(self.db_path)) as conn, conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS erasure_subjects (
                        id            INTEGER PRIMARY KEY AUTOINCREMENT,
                        op_id         TEXT NOT NULL,
                        subject_type  TEXT NOT NULL,
                        subject_value TEXT NOT NULL,
                        recorded_at   TEXT NOT NULL,
                        purged_at     TEXT,
                        UNIQUE(op_id, subject_type, subject_value)
                    )
                    """
                )
                # Bounded, resumable cleanup: a resumed erasure finds its remaining work by
                # (op_id, purged_at IS NULL), so keying on the operation keeps one namespace
                # erase's rows together even when it spans many subject values.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_erasure_subjects_op_purged "
                    "ON erasure_subjects (op_id, purged_at)"
                )
                # The read-suppression check asks "is this subject being erased right now",
                # which is a lookup by subject, not by op.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_erasure_subjects_subject "
                    "ON erasure_subjects (subject_type, subject_value)"
                )
                # Keys only. Created here as well as with the triggers so recording a subject
                # never meets a missing table, whichever store readied the file first.
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS erased_subject_denylist ("
                    "subject_value TEXT PRIMARY KEY, op_id TEXT)"
                )
                # Release epochs (#883): a subject key and the erase epoch that may be reopened,
                # for a namespace's self ids and an erase's survivors. Same literal DDL as the trigger side.
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS erased_subject_release ("
                    "subject_value TEXT PRIMARY KEY, epoch INTEGER NOT NULL)"
                )
                conn.commit()
            self._initialized = True

    # ------------------------------------------------------------------ writes
    def record_subjects(
        self,
        op_id: str,
        subjects: Iterable[tuple[str, str]],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        """Insert (subject_type, subject_value) pairs for ``op_id``; return rows inserted.

        Validates every subject_type against SUBJECT_TYPES, raising ErasureSubjectError on an
        unknown one, and skips empty/blank subject_value entries. Uses INSERT OR IGNORE so
        re-running PREPARE after a crash is idempotent.

        Pass ``conn`` to enlist this insert in a caller-owned SQLite transaction. When ``conn``
        is given, this method does NOT commit -- the caller commits (or rolls back). When it is
        None, a connection is opened and committed here.
        """
        self._ensure_ready()
        now = _utc_now_iso()
        rows: list[tuple[str, str, str, str, str | None]] = []
        for subject_type, subject_value in subjects:
            if subject_type not in SUBJECT_TYPES:
                raise ErasureSubjectError(f"unknown subject_type {subject_type!r}")
            subject_value = str(subject_value or "").strip()
            if not subject_value:
                continue
            purged = now if subject_type in _BORN_PURGED_SUBJECT_TYPES else None
            rows.append((op_id, subject_type, subject_value, now, purged))
        if not rows:
            return 0
        owns = conn is None
        connection = connect_telemetry_db(self.db_path) if owns else conn
        try:
            cursor = connection.executemany(
                "INSERT OR IGNORE INTO erasure_subjects "
                "(op_id, subject_type, subject_value, recorded_at, purged_at) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            inserted = cursor.rowcount
            # Only an EXPLICIT_ERASURE op's closure subjects fence late writers. Flagged and
            # context-holder subjects are live items and must never be denylisted.
            deny = [(r[2], op_id) for r in rows if r[1] in CLOSURE_SUBJECT_TYPES]
            if deny and self._is_explicit_erasure(connection, op_id):
                connection.executemany(
                    "INSERT OR IGNORE INTO erased_subject_denylist (subject_value, op_id) "
                    "VALUES (?, ?)",
                    deny,
                )
            if owns:
                connection.commit()
            return inserted
        finally:
            if owns:
                connection.close()

    @staticmethod
    def _is_explicit_erasure(connection: sqlite3.Connection, op_id: str) -> bool:
        # Standalone inventories have no journal and only confer temporary suppression.
        # A damaged journal, by contrast, must abort the write.
        if not _has_table(connection, "graph_operations"):
            logging.getLogger(__name__).warning(
                "No graph_operations journal. Recording temporary suppression only."
            )
            return False
        row = connection.execute(
            "SELECT 1 FROM graph_operations WHERE op_id = ? AND operation_kind = ?",
            (op_id, _EXPLICIT_ERASURE_KIND),
        ).fetchone()
        return row is not None

    def mark_purged(
        self,
        op_id: str,
        *,
        subject_type: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        """Stamp ``purged_at`` on the op's unpurged rows; return rows affected.

        Only stamps rows where ``purged_at IS NULL`` so a resumed run does not rewrite earlier
        timestamps. Same ``conn`` semantics as :meth:`record_subjects`.
        """
        self._ensure_ready()
        now = _utc_now_iso()
        owns = conn is None
        connection = connect_telemetry_db(self.db_path) if owns else conn
        try:
            sql = "UPDATE erasure_subjects SET purged_at = ? WHERE op_id = ? AND purged_at IS NULL"
            params: list[Any] = [now, op_id]
            if subject_type is not None:
                if subject_type not in SUBJECT_TYPES:
                    raise ErasureSubjectError(f"unknown subject_type {subject_type!r}")
                sql += " AND subject_type = ?"
                params.append(subject_type)
            cursor = connection.execute(sql, params)
            if owns:
                connection.commit()
            return cursor.rowcount
        finally:
            if owns:
                connection.close()

    # ------------------------------------------------------------------ reads
    def fetch_subjects(
        self,
        op_id: str,
        *,
        subject_type: str | None = None,
        unpurged_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return rows for ``op_id`` as dicts.

        ``unpurged_only=True`` filters to ``purged_at IS NULL`` -- that is how a resumed
        erasure finds the remaining work.
        """
        sql = "SELECT * FROM erasure_subjects WHERE op_id = ?"
        params: list[Any] = [op_id]
        if subject_type is not None:
            if subject_type not in SUBJECT_TYPES:
                raise ErasureSubjectError(f"unknown subject_type {subject_type!r}")
            sql += " AND subject_type = ?"
            params.append(subject_type)
        if unpurged_only:
            sql += " AND purged_at IS NULL"
        sql += " ORDER BY id ASC"
        with contextlib.closing(connect_telemetry_db(self.db_path)) as conn, conn:
            if not _has_table(conn, "erasure_subjects"):
                return []
            conn.row_factory = sqlite3.Row
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def has_live_erasure(self, *, subject_type: str, subject_value: str) -> bool:
        """Check pending work and permanent explicit-erasure closure keys."""
        return bool(self.suppressed_subjects([(subject_type, subject_value)]))

    def suppressed_subjects(
        self, subjects: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """Resolve one page with a single connection and bounded indexed lookups."""
        by_kind: dict[str, set[str]] = {}
        for kind, value in subjects:
            if kind not in SUBJECT_TYPES:
                raise ErasureSubjectError(f"unknown subject_type {kind!r}")
            by_kind.setdefault(kind, set()).add(value)
        found: set[tuple[str, str]] = set()
        if not by_kind:
            return found
        with contextlib.closing(connect_telemetry_db(self.db_path)) as conn, conn:
            inventory = _has_table(conn, "erasure_subjects")
            denied = _has_table(conn, "erased_subject_denylist")
            for kind, candidates in by_kind.items():
                values = list(candidates)
                for start in range(0, len(values), _LOOKUP_CHUNK):
                    chunk = values[start : start + _LOOKUP_CHUNK]
                    slots = ",".join("?" for _ in chunk)
                    if inventory:
                        rows = conn.execute(
                            "SELECT subject_value FROM erasure_subjects "
                            "WHERE subject_type = ? AND purged_at IS NULL "
                            f"AND subject_value IN ({slots})",
                            (kind, *chunk),
                        )
                        found.update((kind, row[0]) for row in rows)
                    if denied and kind in CLOSURE_SUBJECT_TYPES:
                        rows = conn.execute(
                            "SELECT subject_value FROM erased_subject_denylist "
                            f"WHERE subject_value IN ({slots})",
                            chunk,
                        )
                        found.update((kind, row[0]) for row in rows)
        return found

    def count_unpurged(self, op_id: str) -> int:
        """Count the op's rows still awaiting purge."""
        with contextlib.closing(connect_telemetry_db(self.db_path)) as conn, conn:
            if not _has_table(conn, "erasure_subjects"):
                return 0
            row = conn.execute(
                "SELECT COUNT(*) FROM erasure_subjects WHERE op_id = ? AND purged_at IS NULL",
                (op_id,),
            ).fetchone()
            return int(row[0])


def _known_erasure_subject(conn: sqlite3.Connection, subject_value: str) -> bool:
    """Whether the erasure record already knows *subject_value*.

    A denylist row (the id is fenced) or any inventory row -- purged or not, any subject type --
    means an erasure named this id. An id no erasure ever named has no history to reopen and
    nothing to clear, so it is left alone.
    """
    if _has_table(conn, "erased_subject_denylist") and conn.execute(
        "SELECT 1 FROM erased_subject_denylist WHERE subject_value = ?", (subject_value,)
    ).fetchone() is not None:
        return True
    if not _has_table(conn, "erasure_subjects"):
        return False
    return conn.execute(
        "SELECT 1 FROM erasure_subjects WHERE subject_value = ?", (subject_value,)
    ).fetchone() is not None


def _release_blocked(conn: sqlite3.Connection, subject_value: str) -> bool:
    """Whether an unpurged closure row still covers *subject_value*.

    A second op naming the same id may not have destroyed its sidecar text yet: releasing on the
    first op's purge would let history for the id back in before the second purge runs.
    """
    if not _has_table(conn, "erasure_subjects"):
        return False
    return conn.execute(
        "SELECT 1 FROM erasure_subjects WHERE subject_value = ? AND purged_at IS NULL "
        "AND subject_type IN ('NODE_UUID', 'EPISODE_UUID', 'DERIVED_UUID', 'DEPARTED_UUID')",
        (subject_value,),
    ).fetchone() is not None


def _record_release_epoch(conn: sqlite3.Connection, subject_value: str, epoch: int) -> None:
    """Store *epoch* for *subject_value*, never lowering an epoch already recorded."""
    conn.execute(
        "INSERT INTO erased_subject_release (subject_value, epoch) VALUES (?, ?) "
        "ON CONFLICT(subject_value) DO UPDATE SET epoch = MAX(epoch, excluded.epoch)",
        (subject_value, epoch),
    )


def release_self_subjects(
    conn: sqlite3.Connection, *, namespaces: Iterable[str], epoch: int
) -> int:
    """Release each namespace's self ids from the denylist at erase *epoch* (#883).

    The release row says history for the id may be written again by a writer that read at or
    after *epoch*; the epoch is recorded even while the id stays denylisted, so a writer cannot
    race a purge that has not finished. The id leaves the denylist only once no unpurged closure
    row for it remains. Only the self ids of a namespace (anchored and inferred) are written.

    Caller owns the transaction: this never commits. Returns the number of ids released AND not
    blocked. ``epoch`` below 1 is not an erase epoch and writes nothing.
    """
    if epoch < 1:
        return 0
    released = 0
    seen: set[str] = set()
    for namespace in namespaces:
        for subject_value in self_uuids_for_namespace(namespace):
            if subject_value in seen:
                continue
            seen.add(subject_value)
            if not _known_erasure_subject(conn, subject_value):
                continue
            _record_release_epoch(conn, subject_value, epoch)
            if _release_blocked(conn, subject_value):
                continue
            if _has_table(conn, "erased_subject_denylist"):
                conn.execute(
                    "DELETE FROM erased_subject_denylist WHERE subject_value = ?",
                    (subject_value,),
                )
            released += 1
    return released


def release_flagged_survivors(
    conn: sqlite3.Connection,
    *,
    op_id: str,
    epoch: int,
    subject_epochs: Mapping[str, int] | None = None,
) -> int:
    """Release flagged uuids that survived *op_id* at *epoch*.

    A flagged uuid is skipped if any op holds a closure row for it or a denylist row fences
    it; denylist rows are never deleted or changed. One with no epoch (below 1) loses the release
    an earlier erase gave it, which would accept text read before this erase. Caller owns the
    transaction.
    """
    if not _has_table(conn, "erasure_subjects"):
        return 0
    epochs = subject_epochs or {}
    for (subject_value,) in conn.execute(
        "SELECT DISTINCT subject_value FROM erasure_subjects "
        "WHERE op_id = ? AND subject_type = 'FLAGGED_UUID'",
        (op_id,),
    ).fetchall():
        if epochs.get(subject_value, epoch) < 1:
            conn.execute(
                "DELETE FROM erased_subject_release WHERE subject_value = ?", (subject_value,)
            )
    sql = (
        "SELECT DISTINCT f.subject_value FROM erasure_subjects AS f "
        "WHERE f.op_id = ? AND f.subject_type = 'FLAGGED_UUID' "
        "AND NOT EXISTS (SELECT 1 FROM erasure_subjects AS s "
        "WHERE s.subject_value = f.subject_value AND s.subject_type IN "
        "('NODE_UUID', 'EPISODE_UUID', 'DERIVED_UUID', 'DEPARTED_UUID'))"
    )
    if _has_table(conn, "erased_subject_denylist"):
        sql += (
            " AND NOT EXISTS (SELECT 1 FROM erased_subject_denylist AS d "
            "WHERE d.subject_value = f.subject_value)"
        )
    released = 0
    for (subject_value,) in conn.execute(sql, (op_id,)).fetchall():
        e = epochs.get(subject_value, epoch)
        if e < 1:
            continue
        _record_release_epoch(conn, subject_value, int(e))
        released += 1
    return released
