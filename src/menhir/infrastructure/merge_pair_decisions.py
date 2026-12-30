"""Durable operator decisions about a merge PAIR: approve or keep the pair separate.

A pending ``merge_proposal`` row (``PendingActionStore``) records "these two people may be the same"
and nothing more: it is a queue entry, cleared the moment the pair merges. An operator decision has
to outlive that: "I approved THIS merge" and "never join THESE two" are facts about an identity pair
that a later automatic pass must respect, durably and across restarts.

This store is that journal of pair decisions. It holds uuids, a decision enum, an id and timestamps
only -- never names, text or a similarity score. Both uuid columns are indexed so the lineage read
(``kept_separate_between``) can decide whether two merged trees may still be joined.

Schema (``merge_pair_decisions``):
    pair_key     TEXT PRIMARY KEY   -- ``merge_coordinator.pair_key`` (order-independent)
    uuid_a       TEXT NOT NULL      -- the two party uuids, in the order they were written
    uuid_b       TEXT NOT NULL
    decision     TEXT NOT NULL      -- 'keep_separate' | 'approved'
    decision_id  TEXT NOT NULL      -- a fresh uuid hex per write
    decided_at   TEXT NOT NULL

``record`` is last-write-wins per pair: an explicit approval supersedes an earlier keep_separate for
the SAME pair, and a later keep_separate supersedes an earlier approval. A reversal of intent is a
new decision, not an error.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid as uuidlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from menhir.clock import utc_now_iso as _utc_now_iso
from menhir.domain.merge_identity import pair_key
from menhir.infrastructure.telemetry import (
    connect_telemetry_db,
    default_telemetry_db_path,
)
from menhir.infrastructure.telemetry.erasure_denylist import ensure_erasure_denylist

logger = logging.getLogger(__name__)

KEEP_SEPARATE = "keep_separate"
APPROVED = "approved"

#: SQLite has a bind-parameter ceiling (SQLITE_MAX_VARIABLE_NUMBER, 999 on older builds). The
#: lineage read binds four chunks (left×right, both orders) in one statement, so a chunk of 200
#: keeps the worst case at 800 parameters -- safely under the 999 floor. A deep merge chain can
#: therefore never exceed the limit.
_PARAM_CHUNK = 200


@dataclass
class MergePairDecisionStore:
    """Manages the ``merge_pair_decisions`` table in the telemetry SQLite database.

    Schema initialization is memoized per resolved ``db_path`` at the class level, matching
    ``PendingActionStore``: cheap per-request constructions do not re-run DDL, and a test that
    redirects ``MENHIR_MCP_TELEMETRY_DB`` gets its own isolated database.
    """

    db_path: Path = field(default_factory=default_telemetry_db_path)

    _initialized_paths: ClassVar[set[Path]] = set()
    _class_lock: ClassVar[threading.Lock] = threading.Lock()

    def _resolve_db_key(self) -> Path:
        return self.db_path.expanduser().resolve()

    def ensure_ready(self) -> None:
        """Public wrapper so callers need not touch the private initialiser."""
        self._ensure_ready()

    def _ensure_ready(self) -> None:
        key = self._resolve_db_key()
        if key in self._initialized_paths:
            return
        with self._class_lock:
            if key in self._initialized_paths:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with connect_telemetry_db(self.db_path) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS merge_pair_decisions (
                        pair_key     TEXT PRIMARY KEY,
                        uuid_a       TEXT NOT NULL,
                        uuid_b       TEXT NOT NULL,
                        decision     TEXT NOT NULL,
                        decision_id  TEXT NOT NULL,
                        decided_at   TEXT NOT NULL
                    )
                    """
                )
                # Both uuid columns are indexed so the lineage read (kept_separate_between) can
                # answer "is any kept-separate party in this merged tree?" without a table scan.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_merge_pair_decisions_a "
                    "ON merge_pair_decisions (uuid_a)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_merge_pair_decisions_b "
                    "ON merge_pair_decisions (uuid_b)"
                )
                # Created outside schema_migrations, so the erasure denylist triggers (which skip
                # absent tables) are installed here too, exactly as PendingActionStore does.
                ensure_erasure_denylist(conn)
                conn.commit()
            self._initialized_paths.add(key)

    # ------------------------------------------------------------------ writes
    def record(self, uuid_a: str, uuid_b: str, decision: str) -> str:
        """Upsert a pair decision; last write wins. Returns the new ``decision_id``.

        ``decision`` is one of :data:`KEEP_SEPARATE` or :data:`APPROVED`. The pair key is
        order-independent, so recording ``(A, B)`` and ``(B, A)`` address the same row.
        """
        self._ensure_ready()
        decision_id = uuidlib.uuid4().hex
        now = _utc_now_iso()
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO merge_pair_decisions
                    (pair_key, uuid_a, uuid_b, decision, decision_id, decided_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(pair_key) DO UPDATE SET
                    uuid_a = excluded.uuid_a,
                    uuid_b = excluded.uuid_b,
                    decision = excluded.decision,
                    decision_id = excluded.decision_id,
                    decided_at = excluded.decided_at
                """,
                (pair_key(uuid_a, uuid_b), str(uuid_a), str(uuid_b), decision, decision_id, now),
            )
            conn.commit()
        return decision_id

    def clear(self, uuid_a: str, uuid_b: str) -> bool:
        """Remove the direct pair's row. Returns True if a row was deleted."""
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            cursor = conn.execute(
                "DELETE FROM merge_pair_decisions WHERE pair_key = ?",
                (pair_key(uuid_a, uuid_b),),
            )
            conn.commit()
            return cursor.rowcount > 0

    # ------------------------------------------------------------------ reads
    def get(self, uuid_a: str, uuid_b: str) -> dict[str, Any] | None:
        """The direct pair's row, or None. Reads are bounded (single row)."""
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT pair_key, uuid_a, uuid_b, decision, decision_id, decided_at "
                "FROM merge_pair_decisions WHERE pair_key = ? LIMIT 1",
                (pair_key(uuid_a, uuid_b),),
            ).fetchone()
            return dict(row) if row is not None else None

    def kept_separate_between(self, left: Sequence[str], right: Sequence[str]) -> list[dict[str, Any]]:
        """Any ``keep_separate`` row with one uuid in ``left`` and the other in ``right``.

        This is the lineage gate (I3): with ``left`` the survivor's ``merged_from`` lineage and
        ``right`` the absorbed's, a hit means an operator kept two sub-identities of these trees
        apart, so joining the trees would silently fuse them. Chunked so a long lineage cannot
        exceed SQLite's bind-parameter limit.
        """
        self._ensure_ready()
        lhs = _dedupe(left)
        rhs = _dedupe(right)
        if not lhs or not rhs:
            return []
        hits: dict[str, dict[str, Any]] = {}
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            for a_chunk in _chunks(lhs):
                for b_chunk in _chunks(rhs):
                    rows = conn.execute(
                        f"""
                        SELECT pair_key, uuid_a, uuid_b, decision, decision_id, decided_at
                        FROM merge_pair_decisions
                        WHERE decision = ?
                          AND ((uuid_a IN ({_placeholders(a_chunk)})
                                AND uuid_b IN ({_placeholders(b_chunk)}))
                            OR (uuid_a IN ({_placeholders(b_chunk)})
                                AND uuid_b IN ({_placeholders(a_chunk)})))
                        """,
                        (KEEP_SEPARATE, *a_chunk, *b_chunk, *b_chunk, *a_chunk),
                    ).fetchall()
                    for row in rows:
                        hits[str(row["pair_key"])] = dict(row)
        return list(hits.values())

    def kept_separate_pairs(self, pair_keys: Sequence[str]) -> list[dict[str, Any]]:
        """The ``keep_separate`` rows among ``pair_keys`` (bounded list read for reporting)."""
        self._ensure_ready()
        keys = _dedupe([str(k) for k in pair_keys])
        if not keys:
            return []
        out: list[dict[str, Any]] = []
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            for chunk in _chunks(keys):
                rows = conn.execute(
                    f"""
                    SELECT pair_key, uuid_a, uuid_b, decision, decision_id, decided_at
                    FROM merge_pair_decisions
                    WHERE decision = ? AND pair_key IN ({_placeholders(chunk)})
                    """,
                    (KEEP_SEPARATE, *chunk),
                ).fetchall()
                out.extend(dict(row) for row in rows)
        return out


def _dedupe(values: Sequence[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values:
        text = str(value)
        if text:
            seen.setdefault(text, None)
    return list(seen)


def _chunks(values: Sequence[str]) -> list[list[str]]:
    return [list(values[i : i + _PARAM_CHUNK]) for i in range(0, len(values), _PARAM_CHUNK)]


def _placeholders(values: Sequence[str]) -> str:
    return ", ".join("?" for _ in values)


__all__ = ["APPROVED", "KEEP_SEPARATE", "MergePairDecisionStore", "pair_key"]
