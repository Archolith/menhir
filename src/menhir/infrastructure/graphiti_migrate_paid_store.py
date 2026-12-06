"""Durable scratch store for the answers a migration paid for (#469 version migration, M3/M9).

A migration that stops (spend cap, a failed paid call, a crash) keeps every answer it paid for
here, keyed by the run, the episode and the match key (request digest, ordinal). The resumed run
loads them into the ``ReplayContext`` before the job runs, so no request is paid twice.

The store is the run's own SQLite file, not a telemetry table: it is scratch state for one run.
The answers it holds are model output about episode content, so the run drops an episode's rows
once its target observation is staged, and an erasure must drop a namespace's rows
(``drop_namespace``). Writes commit with ``synchronous=FULL`` before the caller sees the answer.
Each write is one small row, so it runs inline on the event loop by design.

The same file is the run's migration journal (Phase 4):

- ``graphiti_migrate_spend``: one row per charge (chat, unsettled chat, embedding), appended
  right after the charge and never dropped. ``spent_usd`` is the baseline a resumed run seeds
  its ``MigrationBudget`` with, so the cap holds across stops and crashes.
- ``graphiti_migrate_state``: the namespaces that left the source-identical state, and why. A
  resumed run starts those namespaces outside it.
- ``graphiti_rebuild_plan`` and ``graphiti_rebuild_state``: the rebuild plan is written before
  the namespace erase and is the read-only source of the plan after the erase.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from menhir.clock import utc_now_iso

__all__ = ["PaidAnswerStore"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS graphiti_migrate_paid (
    run_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    queue_uuid TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    response TEXT NOT NULL,
    cost_usd REAL NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, namespace, queue_uuid, request_sha256, ordinal)
);
CREATE TABLE IF NOT EXISTS graphiti_migrate_spend (
    run_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    queue_uuid TEXT NOT NULL,
    kind TEXT NOT NULL,
    usd REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS graphiti_migrate_spend_run ON graphiti_migrate_spend (run_id);
CREATE TABLE IF NOT EXISTS graphiti_migrate_state (
    run_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    left_reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, namespace)
);
CREATE TABLE IF NOT EXISTS graphiti_rebuild_plan (
    run_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    position INTEGER NOT NULL,
    queue_uuid TEXT NOT NULL,
    twin_uuid TEXT NOT NULL,
    seq INTEGER,
    observation_sha256 TEXT,
    twin_row TEXT NOT NULL,
    PRIMARY KEY (run_id, namespace, position)
);
CREATE TABLE IF NOT EXISTS graphiti_rebuild_state (
    run_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    plan_sha256 TEXT NOT NULL,
    planned_at TEXT NOT NULL,
    erased_at TEXT,
    entity_scope TEXT,
    PRIMARY KEY (run_id, namespace)
)
"""


class PaidAnswerStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.executescript(_SCHEMA)
        # A run store from before entity_scope: its saved plans load with no scope and refuse.
        columns = {r[1] for r in self._conn.execute("PRAGMA table_info(graphiti_rebuild_state)")}
        if "entity_scope" not in columns:
            self._conn.execute("ALTER TABLE graphiti_rebuild_state ADD COLUMN entity_scope TEXT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def put(
        self, run_id: str, namespace: str, queue_uuid: str, request_sha256: str, ordinal: int,
        response: Any, cost_usd: float,
    ) -> None:
        """Keep one paid answer. A row already there is kept (the first paid answer wins)."""
        if response is None:
            raise ValueError("a paid answer with no response body cannot be kept")
        body = json.dumps(response, sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO graphiti_migrate_paid (run_id, namespace, queue_uuid, "
                "request_sha256, ordinal, response, cost_usd, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, namespace, queue_uuid, request_sha256, int(ordinal), body,
                 float(cost_usd), utc_now_iso()),
            )

    def sink(self, run_id: str, namespace: str, queue_uuid: str) -> Callable[[str, int, Any, float], None]:
        """A ``ReplayContext.paid_sink`` for one episode of one run."""

        def keep(request_sha256: str, ordinal: int, response: Any, cost_usd: float) -> None:
            self.put(run_id, namespace, queue_uuid, request_sha256, ordinal, response, cost_usd)

        return keep

    def answers(self, run_id: str, namespace: str, queue_uuid: str) -> list[tuple[str, int, Any]]:
        """``(request digest, ordinal, response JSON)`` paid earlier for this episode."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT request_sha256, ordinal, response FROM graphiti_migrate_paid "
                "WHERE run_id = ? AND namespace = ? AND queue_uuid = ? "
                "ORDER BY request_sha256, ordinal",
                (run_id, namespace, queue_uuid),
            ).fetchall()
        return [(r[0], int(r[1]), json.loads(r[2])) for r in rows]

    def spend_sink(self, run_id: str, namespace: str, queue_uuid: str) -> Callable[[str, float], None]:
        """A ``ReplayContext.spend_sink`` for one episode of one run."""

        def charge(kind: str, usd: float) -> None:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO graphiti_migrate_spend (run_id, namespace, queue_uuid, kind, usd, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, namespace, queue_uuid, kind, float(usd), utc_now_iso()),
                )

        return charge

    def spent_usd(self, run_id: str) -> float:
        """Everything the run has been charged, across every attempt."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(usd), 0) FROM graphiti_migrate_spend WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return float(row[0])

    def note_left_source_identical(self, run_id: str, namespace: str, reason: str) -> None:
        """The first reason is kept."""
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO graphiti_migrate_state (run_id, namespace, left_reason, "
                "created_at) VALUES (?, ?, ?, ?)",
                (run_id, namespace, reason, utc_now_iso()),
            )

    def left_source_identical(self, run_id: str) -> dict[str, str]:
        """``{namespace: reason}`` for every namespace of the run outside the state."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT namespace, left_reason FROM graphiti_migrate_state WHERE run_id = ?",
                (run_id,),
            ).fetchall()
        return {r[0]: r[1] for r in rows}

    def drop_episode(self, run_id: str, namespace: str, queue_uuid: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM graphiti_migrate_paid WHERE run_id = ? AND namespace = ? "
                "AND queue_uuid = ?",
                (run_id, namespace, queue_uuid),
            )
        return cur.rowcount

    def drop_run_answers(self, run_id: str) -> int:
        """A run that applied: its paid answers live in the target's observations now."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM graphiti_migrate_paid WHERE run_id = ?", (run_id,))
        return cur.rowcount

    def save_rebuild_plan(
        self, run_id: str, namespace: str, rows: list[dict[str, Any]], *, entity_scope: str,
    ) -> str:
        """Store the rebuild plan, its digest and the entity scope to restore for one namespace."""
        if not rows:
            raise ValueError("rebuild plan cannot be empty")
        if not entity_scope:
            raise ValueError("rebuild plan needs an entity scope")
        plan_json = json.dumps(rows, sort_keys=True, separators=(",", ":"))
        plan_sha256 = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                state = self._conn.execute(
                    "SELECT plan_sha256, entity_scope FROM graphiti_rebuild_state "
                    "WHERE run_id = ? AND namespace = ?",
                    (run_id, namespace),
                ).fetchone()
                if state is not None:
                    if state[0] != plan_sha256:
                        raise ValueError(f"rebuild plan changed for {namespace}")
                    if state[1] != entity_scope:
                        raise ValueError(f"rebuild entity scope changed for {namespace}")
                    self._conn.execute("COMMIT")
                    return plan_sha256
                self._conn.executemany(
                    "INSERT INTO graphiti_rebuild_plan (run_id, namespace, position, queue_uuid, "
                    "twin_uuid, seq, observation_sha256, twin_row) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            run_id,
                            namespace,
                            position,
                            row["queue_uuid"],
                            row["twin_uuid"],
                            row["seq"],
                            row["observation_sha256"],
                            json.dumps(row["twin_row"], sort_keys=True),
                        )
                        for position, row in enumerate(rows)
                    ],
                )
                self._conn.execute(
                    "INSERT INTO graphiti_rebuild_state (run_id, namespace, plan_sha256, "
                    "planned_at, erased_at, entity_scope) VALUES (?, ?, ?, ?, NULL, ?)",
                    (run_id, namespace, plan_sha256, utc_now_iso(), entity_scope),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return plan_sha256

    def load_rebuild_plan(
        self, run_id: str, namespace: str,
    ) -> list[dict[str, Any]] | None:
        """Load the stored rebuild plan, or ``None`` when it has not been planned."""
        with self._lock:
            state = self._conn.execute(
                "SELECT 1 FROM graphiti_rebuild_state WHERE run_id = ? AND namespace = ?",
                (run_id, namespace),
            ).fetchone()
            if state is None:
                return None
            rows = self._conn.execute(
                "SELECT queue_uuid, twin_uuid, seq, observation_sha256, twin_row "
                "FROM graphiti_rebuild_plan WHERE run_id = ? AND namespace = ? "
                "ORDER BY position",
                (run_id, namespace),
            ).fetchall()
        return [
            {
                "queue_uuid": row[0],
                "twin_uuid": row[1],
                "seq": row[2],
                "observation_sha256": row[3],
                "twin_row": json.loads(row[4]),
            }
            for row in rows
        ]

    def rebuild_entity_scope(self, run_id: str, namespace: str) -> str | None:
        """The entity scope saved with the plan; ``None`` when unplanned or saved without one."""
        with self._lock:
            row = self._conn.execute(
                "SELECT entity_scope FROM graphiti_rebuild_state "
                "WHERE run_id = ? AND namespace = ?",
                (run_id, namespace),
            ).fetchone()
        return None if row is None else row[0]

    def mark_namespace_erased(self, run_id: str, namespace: str) -> None:
        """Mark a planned namespace as erased."""
        with self._lock:
            state = self._conn.execute(
                "SELECT erased_at FROM graphiti_rebuild_state "
                "WHERE run_id = ? AND namespace = ?",
                (run_id, namespace),
            ).fetchone()
            if state is None:
                raise ValueError(f"no rebuild plan for {namespace}")
            if state[0] is None:
                self._conn.execute(
                    "UPDATE graphiti_rebuild_state SET erased_at = ? "
                    "WHERE run_id = ? AND namespace = ? AND erased_at IS NULL",
                    (utc_now_iso(), run_id, namespace),
                )

    def namespace_erased(self, run_id: str, namespace: str) -> bool:
        """Whether the planned namespace has been marked as erased."""
        with self._lock:
            row = self._conn.execute(
                "SELECT erased_at FROM graphiti_rebuild_state "
                "WHERE run_id = ? AND namespace = ?",
                (run_id, namespace),
            ).fetchone()
        return row is not None and row[0] is not None

    def drop_namespace(self, namespace: str) -> int:
        """Erasure: every run's paid answers and rebuild plan for ``namespace``."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                paid = self._conn.execute(
                    "DELETE FROM graphiti_migrate_paid WHERE namespace = ?", (namespace,)
                ).rowcount
                plan = self._conn.execute(
                    "DELETE FROM graphiti_rebuild_plan WHERE namespace = ?", (namespace,)
                ).rowcount
                state = self._conn.execute(
                    "DELETE FROM graphiti_rebuild_state WHERE namespace = ?", (namespace,)
                ).rowcount
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return paid + plan + state
