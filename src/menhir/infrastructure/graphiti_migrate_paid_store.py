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
"""

from __future__ import annotations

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

    def drop_namespace(self, namespace: str) -> int:
        """Erasure: every run's paid answers for ``namespace`` (spend rows hold no content)."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM graphiti_migrate_paid WHERE namespace = ?", (namespace,)
            )
        return cur.rowcount
