"""Read side of the graph-operations saga journal.

Split out of ``graph_operations.py`` (file-size refactor): single-row and paged state reads,
the exhaustive state cursor, and the committed merge/unmerge lineage extraction consumed by
the ScalarStateView repair passes. ``GraphOperationsJournal`` composes this mixin; every
method runs against the facade's ``self.db_path``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from typing import Any

from menhir.infrastructure.graph_operations_graph_step import (
    lenient_text_factory,
    operation_row_to_dict,
)
from menhir.infrastructure.graph_operations_model import (
    OPERATION_STATES,
    GraphOperationError,
)
from menhir.infrastructure.telemetry import connect_telemetry_db


class _GraphOperationsReadsMixin:
    """Read-only journal queries and committed-pair lineage extraction."""

    # ------------------------------------------------------------------ reads
    def get(self, op_id: str) -> dict[str, Any] | None:
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.text_factory = lenient_text_factory
            row = conn.execute(
                "SELECT * FROM graph_operations WHERE op_id = ?", (op_id,)
            ).fetchone()
            return operation_row_to_dict(row) if row else None

    def iter_by_state(
        self, state: str, *, batch_size: int = 500
    ) -> Iterator[dict[str, Any]]:
        """Yield EVERY row in ``state``, oldest first, with no horizon that can hide rows.

        ``list_by_state(limit=500)`` cannot be made exhaustive by calling it repeatedly: it always
        returns the same oldest page, so any row that never leaves the state makes the caller loop
        on it forever while newer rows are never seen. That is the deterministic starvation CF-20
        has to remove before recovery can be trusted, and it is why this is a cursor, not a bigger
        limit.

        The keyset is ``(created_at, op_id)``, and the op_id half is load-bearing. ``created_at`` is
        NOT unique -- operations prepared in the same instant share it -- so ordering by it alone is
        not a total order, and a page boundary falling inside a group of ties would silently skip or
        repeat rows. op_id is the PRIMARY KEY, so it breaks every tie.

        Each page is a separate connection and the scan holds no snapshot: rows that leave ``state``
        mid-scan simply stop appearing, and rows added with a later ``created_at`` will be picked up.
        For an observation pass that is correct. A pass that must see a FIXED backlog has to close
        the PREPARE gate first (CF-20c) -- the cursor guarantees progress, not isolation.
        """
        if state not in OPERATION_STATES:
            raise GraphOperationError(f"unknown state {state!r}")
        self._ensure_ready()
        page_size = max(1, int(batch_size))
        cursor_created_at: str | None = None
        cursor_op_id: str | None = None
        while True:
            with connect_telemetry_db(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                conn.text_factory = lenient_text_factory
                if cursor_created_at is None:
                    rows = conn.execute(
                        "SELECT * FROM graph_operations WHERE state = ? "
                        "ORDER BY created_at ASC, op_id ASC LIMIT ?",
                        (state, page_size),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM graph_operations WHERE state = ? "
                        "AND (created_at > ? OR (created_at = ? AND op_id > ?)) "
                        "ORDER BY created_at ASC, op_id ASC LIMIT ?",
                        (state, cursor_created_at, cursor_created_at, cursor_op_id, page_size),
                    ).fetchall()
            if not rows:
                return
            for row in rows:
                yield operation_row_to_dict(row)
            cursor_created_at = rows[-1]["created_at"]
            cursor_op_id = rows[-1]["op_id"]
            if len(rows) < page_size:
                return

    def prepared_erasure_ids(self) -> list[str]:
        """Op ids of every PREPARED erase: namespace erases first, each group oldest first.

        Reads no other column, so a damaged row cannot hide the rest: read each row with :meth:`get`.
        """
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.text_factory = lenient_text_factory
            rows = conn.execute(
                "SELECT op_id FROM graph_operations "
                "WHERE state = 'PREPARED' AND operation_kind = 'EXPLICIT_ERASURE' "
                "ORDER BY target_key IS NULL, created_at ASC, op_id ASC"
            ).fetchall()
        return [str(r[0]) for r in rows]

    def list_by_state(self, state: str, *, limit: int = 500) -> list[dict[str, Any]]:
        if state not in OPERATION_STATES:
            raise GraphOperationError(f"unknown state {state!r}")
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.text_factory = lenient_text_factory
            rows = conn.execute(
                "SELECT * FROM graph_operations WHERE state = ? ORDER BY created_at ASC LIMIT ?",
                (state, limit),
            ).fetchall()
            return [operation_row_to_dict(r) for r in rows]

    def list_by_batch(self, batch_id: str) -> list[dict[str, Any]]:
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.text_factory = lenient_text_factory
            rows = conn.execute(
                "SELECT * FROM graph_operations WHERE batch_id = ? ORDER BY created_at ASC",
                (batch_id,),
            ).fetchall()
            return [operation_row_to_dict(r) for r in rows]

    def pair_unmerge_op_ids(self, target_key: str) -> list[str]:
        """Op ids proving an operator split this entity pair (#939), oldest first.

        ``target_key`` is the order-independent ``merge_coordinator.pair_key``, which ENTITY_MERGE,
        ENTITY_UNMERGE and LEGACY_ENTITY_UNMERGE rows all carry. A forward merge is marked REVERSED
        only best-effort after its unmerge commits (#920), so a COMMITTED unmerge of the pair counts
        on its own.
        """
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            rows = conn.execute(
                "SELECT op_id FROM graph_operations WHERE target_key = ? AND ("
                "(operation_kind = 'ENTITY_MERGE' AND state = 'REVERSED') OR "
                "(operation_kind IN ('ENTITY_UNMERGE', 'LEGACY_ENTITY_UNMERGE') "
                "AND state = 'COMMITTED')) ORDER BY created_at ASC",
                (target_key,),
            ).fetchall()
        return [str(r[0]) for r in rows]

    def committed_split_undo_op_ids(self, split_op_id: str) -> list[str]:
        """Op ids of every COMMITTED undo of ``split_op_id``, oldest first (Unit 3a).

        Only a COMMITTED ``ENTITY_SPLIT_UNDO`` whose ``reverses_op_id`` is this split counts: a
        PREPARED undo may still fail or be quarantined, and a FAILED one asserts it made no graph
        mutation. An undo of another split never applies here. The split kinds deliberately do NOT
        appear in :meth:`pair_unmerge_op_ids` or the committed-merge listings.
        """
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            rows = conn.execute(
                "SELECT op_id FROM graph_operations "
                "WHERE operation_kind = 'ENTITY_SPLIT_UNDO' AND reverses_op_id = ? "
                "AND state = 'COMMITTED' ORDER BY created_at ASC, op_id ASC",
                (split_op_id,),
            ).fetchall()
        return [str(r[0]) for r in rows]

    def merge_rows_for_pair(
        self, target_key: str, *, states: tuple[str, ...] = ("PREPARED", "NEEDS_REVIEW", "COMMITTED"),
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """ENTITY_MERGE rows for ``target_key`` in ``states``, newest first, bounded by ``limit``.

        There is deliberately no unbounded listing: the caller reads the tail (newest) and never the
        whole history, so a large backlog of unrelated merged pairs cannot hide a pair's own rows.
        Newest-first is what lets a caller report the LATEST in-flight or committed op for a pair.
        Only ``op_id`` and ``state`` are returned -- this is a decision input, not a data surface.
        """
        self._ensure_ready()
        wanted = tuple(str(s) for s in states)
        if not wanted:
            return []
        placeholders = ", ".join("?" for _ in wanted)
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.text_factory = lenient_text_factory
            rows = conn.execute(
                "SELECT op_id, state FROM graph_operations "
                "WHERE operation_kind = 'ENTITY_MERGE' AND target_key = ? "
                f"AND state IN ({placeholders}) "
                "ORDER BY created_at DESC, op_id DESC LIMIT ?",
                (target_key, *wanted, max(1, int(limit))),
            ).fetchall()
        return [{"op_id": str(r["op_id"]), "state": str(r["state"])} for r in rows]

    def list_committed_merges(self, *, page_size: int = 5000) -> list[dict[str, Any]]:
        """Read-only merge-lineage source for the ScalarStateView C.4.4 repair passes: ALL COMMITTED
        ENTITY_MERGE ops as ``[{op_id, absorbed_uuid, survivor_uuid}]``, oldest first (chain order).
        Filters ``state='COMMITTED' AND operation_kind='ENTITY_MERGE'`` IN SQL and PAGES through the
        whole history (`page_size` is a batch size, NOT a total cap), so a later merge or a downstream
        chain crossing an arbitrary cutoff is never permanently hidden, and malformed rows cannot
        consume a limit ahead of valid lineage. A row missing a survivor/absorbed pair is skipped.
        Does not touch the write/fence path."""
        return self._committed_pairs("ENTITY_MERGE", page_size=page_size)

    def list_committed_unmerges(self, *, page_size: int = 5000) -> list[dict[str, Any]]:
        """Read-only lineage source for ALL committed ENTITY_UNMERGE ops as
        ``[{op_id, merge_op_id, absorbed_uuid, survivor_uuid}]`` (the shape
        `repair_incomplete_reconciliations` consumes). `merge_op_id` comes from the row's
        ``reverses_op_id``. Filtered in SQL and PAGED through the whole history; rows missing the pair
        or the reversed op are skipped. Read-only."""
        return self._committed_pairs("ENTITY_UNMERGE", page_size=page_size, with_reverses=True)

    def _committed_pairs(
        self, operation_kind: str, *, page_size: int, with_reverses: bool = False,
    ) -> list[dict[str, Any]]:
        self._ensure_ready()
        out: list[dict[str, Any]] = []
        cursor: tuple[str, int] | None = None
        batch = max(1, int(page_size))
        # Page to EXHAUSTION — there is no total cutoff. A ceiling here would permanently hide the
        # rows beyond it (every call restarts at the first page), so a beyond-ceiling receiptless op
        # would be invisible forever and a beyond-ceiling orphan would be marked unresolved on every
        # run. Keyset on (created_at, rowid): a row moving into COMMITTED mid-scan cannot shift later
        # rows past a page boundary (OFFSET would skip one).
        while True:
            sql = (
                "SELECT rowid AS _rk, created_at, op_id, request_json, reverses_op_id "
                "FROM graph_operations WHERE state = 'COMMITTED' AND operation_kind = ?"
            )
            params: list[Any] = [operation_kind]
            if cursor is not None:
                sql += " AND (created_at > ? OR (created_at = ? AND rowid > ?))"
                params += [cursor[0], cursor[0], cursor[1]]
            sql += " ORDER BY created_at ASC, rowid ASC LIMIT ?"
            params.append(batch)
            with connect_telemetry_db(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(sql, params).fetchall()
            if not rows:
                break
            cursor = (rows[-1]["created_at"], rows[-1]["_rk"])  # before any malformed-row skip
            for row in rows:
                try:
                    request = json.loads(row["request_json"] or "{}")
                except (json.JSONDecodeError, TypeError):
                    continue                    # malformed row skipped; it did NOT consume valid budget
                absorbed = request.get("absorbed_uuid")
                survivor = request.get("survivor_uuid")
                if not (absorbed and survivor):
                    continue
                item = {"op_id": str(row["op_id"]),
                        "absorbed_uuid": str(absorbed), "survivor_uuid": str(survivor)}
                if with_reverses:
                    merge_op_id = row["reverses_op_id"] or request.get("merge_op_id")
                    if not merge_op_id:
                        continue      # an unmerge with no forward-merge lineage cannot be reconciled
                    item["merge_op_id"] = str(merge_op_id)
                out.append(item)
            if len(rows) < batch:
                break                           # last page
        return out
