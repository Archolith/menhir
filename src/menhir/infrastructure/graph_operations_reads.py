"""Read side of the graph-operations saga journal.

Split out of ``graph_operations.py`` (file-size refactor): single-row and paged state reads,
the exhaustive state cursor, and the committed merge/unmerge lineage extraction consumed by
the ScalarStateView repair passes. ``GraphOperationsJournal`` composes this mixin; every
method runs against the facade's ``self.db_path``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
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

    def standing_split_rows(
        self, original_uuids: Sequence[str]
    ) -> list[dict[str, Any]]:
        """STANDING ENTITY_SPLIT rows for ``original_uuids``, oldest first (Unit 4a).

        A split is STANDING when its state is not FAILED and no COMMITTED ENTITY_SPLIT_UNDO
        reverses it (``reverses_op_id``). Returns only op_id, state, original_uuid (the row's
        ``target_uuid``) and request_json -- never snapshots. The IN list is split into chunks of
        500 so a large candidate set cannot hit SQLite's parameter limit, and there is no row cap.
        """
        self._ensure_ready()
        targets = list(dict.fromkeys(str(u) for u in original_uuids if u))
        if not targets:
            return []
        found: list[tuple[str, int, dict[str, Any]]] = []
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.text_factory = lenient_text_factory
            for start in range(0, len(targets), 500):
                chunk = targets[start:start + 500]
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT s.op_id, s.state, s.target_uuid AS original_uuid, s.request_json, "
                    "s.created_at, s.rowid AS _rk "
                    "FROM graph_operations s "
                    "WHERE s.operation_kind = 'ENTITY_SPLIT' "
                    f"AND s.target_uuid IN ({placeholders}) "
                    "AND s.state != 'FAILED' "
                    "AND NOT EXISTS ("
                    "SELECT 1 FROM graph_operations u "
                    "WHERE u.operation_kind = 'ENTITY_SPLIT_UNDO' "
                    "AND u.reverses_op_id = s.op_id AND u.state = 'COMMITTED') "
                    "ORDER BY s.created_at ASC, s.rowid ASC",
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    found.append((
                        str(r["created_at"]),
                        int(r["_rk"]),
                        {
                            "op_id": str(r["op_id"]),
                            "state": str(r["state"]),
                            "original_uuid": str(r["original_uuid"] or ""),
                            "request_json": r["request_json"],
                        },
                    ))
        found.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in found]

    def row_is_older(self, op_id: str, than_op_id: str) -> bool:
        """True only when both rows exist and ``op_id`` has a smaller created_at AND rowid."""
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            rows = conn.execute(
                "SELECT op_id, created_at, rowid AS _rk FROM graph_operations "
                "WHERE op_id IN (?, ?)",
                (op_id, than_op_id),
            ).fetchall()
        by_id = {str(r[0]): (str(r[1]), int(r[2])) for r in rows}
        if op_id not in by_id or than_op_id not in by_id:
            return False
        left, right = by_id[op_id], by_id[than_op_id]
        return left[0] < right[0] and left[1] < right[1]

    def unresolved_requests(self, operation_kinds: Sequence[str]) -> list[dict[str, Any]]:
        """Request payloads of UNRESOLVED rows (PREPARED or NEEDS_REVIEW) of these kinds.

        Returns op_id, operation_kind and request_json only, oldest first. Called by the split /
        unmerge guards, which inspect the request to decide whether a fact is touched.
        """
        self._ensure_ready()
        kinds = list(dict.fromkeys(str(k) for k in operation_kinds if k))
        if not kinds:
            return []
        placeholders = ", ".join("?" for _ in kinds)
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.text_factory = lenient_text_factory
            rows = conn.execute(
                "SELECT op_id, operation_kind, request_json FROM graph_operations "
                f"WHERE operation_kind IN ({placeholders}) "
                "AND state IN ('PREPARED', 'NEEDS_REVIEW') "
                "ORDER BY created_at ASC, rowid ASC",
                tuple(kinds),
            ).fetchall()
        return [
            {
                "op_id": str(r["op_id"]),
                "operation_kind": str(r["operation_kind"]),
                "request_json": r["request_json"],
            }
            for r in rows
        ]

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

    def list_committed_splits(self, *, page_size: int = 5000) -> list[dict[str, Any]]:
        """Read-only split-lineage source: COMMITTED ENTITY_SPLIT rows with NO committed undo of
        that split, as ``[{op_id, original_uuid, new_uuid, source_keys}]``. The NOT EXISTS join is
        the one `standing_split_rows` uses — the REVERSED mark is written best-effort and is never
        trusted. ``source_keys`` are the journaled request's ``moved_source_keys``; a malformed row
        or one with none is skipped."""
        out: list[dict[str, Any]] = []
        for row in self._committed_rows(
            "ENTITY_SPLIT", page_size=page_size, exclude_undone=True
        ):
            request = self._request_dict(row)
            if request is None:
                continue
            original = request.get("original_uuid")
            new = request.get("new_uuid")
            raw_keys = request.get("moved_source_keys")
            if not (original and new) or not isinstance(raw_keys, list):
                continue
            keys = [key for key in raw_keys if isinstance(key, str) and key.strip()]
            if not keys:
                continue
            out.append({
                "op_id": str(row["op_id"]),
                "original_uuid": str(original),
                "new_uuid": str(new),
                "source_keys": keys,
            })
        return out

    def list_committed_split_undos(self, *, page_size: int = 5000) -> list[dict[str, Any]]:
        """Read-only undo-lineage source: ALL COMMITTED ENTITY_SPLIT_UNDO rows as
        ``[{op_id, split_op_id, original_uuid, new_uuid}]``. ``split_op_id`` comes from the row's
        ``reverses_op_id``, else the journaled request. Malformed rows are skipped."""
        out: list[dict[str, Any]] = []
        for row in self._committed_rows("ENTITY_SPLIT_UNDO", page_size=page_size):
            request = self._request_dict(row)
            if request is None:
                continue
            split_op_id = row["reverses_op_id"] or request.get("split_op_id")
            original = request.get("original_uuid")
            new = request.get("new_uuid")
            if not (split_op_id and original and new):
                continue
            out.append({
                "op_id": str(row["op_id"]),
                "split_op_id": str(split_op_id),
                "original_uuid": str(original),
                "new_uuid": str(new),
            })
        return out

    def _committed_rows(
        self, operation_kind: str, *, page_size: int, exclude_undone: bool = False,
    ) -> Iterator[sqlite3.Row]:
        """Yield EVERY COMMITTED row of ``operation_kind`` oldest first, one page at a time.

        Page to EXHAUSTION — there is no total cutoff. A ceiling here would permanently hide the
        rows beyond it (every call restarts at the first page), so a beyond-ceiling receiptless op
        would be invisible forever and a beyond-ceiling orphan would be marked unresolved on every
        run. Keyset on (created_at, rowid): a row moving into COMMITTED mid-scan cannot shift later
        rows past a page boundary (OFFSET would skip one). `exclude_undone` adds the NOT EXISTS join
        for a split a COMMITTED ENTITY_SPLIT_UNDO reverses."""
        self._ensure_ready()
        cursor: tuple[str, int] | None = None
        batch = max(1, int(page_size))
        while True:
            sql = (
                "SELECT s.rowid AS _rk, s.created_at, s.op_id, s.request_json, s.reverses_op_id "
                "FROM graph_operations s WHERE s.state = 'COMMITTED' AND s.operation_kind = ?"
            )
            params: list[Any] = [operation_kind]
            if exclude_undone:
                sql += (
                    " AND NOT EXISTS (SELECT 1 FROM graph_operations u "
                    "WHERE u.operation_kind = 'ENTITY_SPLIT_UNDO' "
                    "AND u.reverses_op_id = s.op_id AND u.state = 'COMMITTED')"
                )
            if cursor is not None:
                sql += " AND (s.created_at > ? OR (s.created_at = ? AND s.rowid > ?))"
                params += [cursor[0], cursor[0], cursor[1]]
            sql += " ORDER BY s.created_at ASC, s.rowid ASC LIMIT ?"
            params.append(batch)
            with connect_telemetry_db(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(sql, params).fetchall()
            if not rows:
                return
            cursor = (rows[-1]["created_at"], rows[-1]["_rk"])  # before any malformed-row skip
            yield from rows
            if len(rows) < batch:
                return                           # last page

    @staticmethod
    def _request_dict(row: sqlite3.Row) -> dict[str, Any] | None:
        """Decode one row's request payload; None when malformed or not a JSON object."""
        try:
            request = json.loads(row["request_json"] or "{}")
        except (TypeError, ValueError):
            return None
        return request if isinstance(request, dict) else None

    def _committed_pairs(
        self, operation_kind: str, *, page_size: int, with_reverses: bool = False,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self._committed_rows(operation_kind, page_size=page_size):
            request = self._request_dict(row)
            if request is None:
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
        return out
