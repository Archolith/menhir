"""Durable operator decisions about a SPLIT SUGGESTION: this entity is one person.

A split suggestion says one stored person may really be two, because two relation labels in its
evidence conflict. An operator who answers "no, this is one person" has settled that conflict for
that entity, and the answer must survive restarts -- otherwise the same suggestion is raised
again on every scan.

This store is that journal of suggestion decisions. It holds uuids, a closed-vocabulary decision
code, an id and timestamps only -- never names, text or a similarity score.

Schema (``split_suggestion_decisions``):
    entity_uuid   TEXT NOT NULL   -- the identity the suggestion was raised against
    conflict_key  TEXT NOT NULL   -- the two conflicting relation labels, 'left|right'
    decision      TEXT NOT NULL   -- 'same_person'
    decision_id   TEXT NOT NULL   -- a fresh uuid hex per write
    decided_at    TEXT NOT NULL
    PRIMARY KEY (entity_uuid, conflict_key)

``record`` is last-write-wins per ``(entity_uuid, conflict_key)``: a second decision replaces the
first and issues a new ``decision_id``. A reversal of intent is a new decision, not an error.
"""

from __future__ import annotations

import logging
import threading
import uuid as uuidlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from menhir.clock import utc_now_iso as _utc_now_iso
from menhir.infrastructure.telemetry import (
    connect_telemetry_db,
    default_telemetry_db_path,
)
from menhir.infrastructure.telemetry.erasure_denylist import ensure_erasure_denylist

logger = logging.getLogger(__name__)

SAME_PERSON = "same_person"

#: SQLite has a bind-parameter ceiling (SQLITE_MAX_VARIABLE_NUMBER, 999 on older builds). The
#: read below binds one chunk of entity uuids per statement, so a chunk of 200 keeps the worst
#: case at 200 parameters -- safely under the 999 floor. A long suggestion list can therefore
#: never exceed the limit.
_SPLIT_PARAM_CHUNK = 200


@dataclass
class SplitSuggestionDecisionStore:
    """Manages the ``split_suggestion_decisions`` table in the telemetry SQLite database.

    Schema initialization is memoized per resolved ``db_path`` at the class level, matching
    ``MergePairDecisionStore``: cheap per-request constructions do not re-run DDL, and a test
    that redirects ``MENHIR_MCP_TELEMETRY_DB`` gets its own isolated database.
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
                    CREATE TABLE IF NOT EXISTS split_suggestion_decisions (
                        entity_uuid   TEXT NOT NULL,
                        conflict_key  TEXT NOT NULL,
                        decision      TEXT NOT NULL,
                        decision_id   TEXT NOT NULL,
                        decided_at    TEXT NOT NULL,
                        PRIMARY KEY (entity_uuid, conflict_key)
                    )
                    """
                )
                # Created outside schema_migrations, so the erasure denylist triggers (which skip
                # absent tables) are installed here too, exactly as MergePairDecisionStore does.
                ensure_erasure_denylist(conn)
                conn.commit()
            self._initialized_paths.add(key)

    # ------------------------------------------------------------------ writes
    def record(self, entity_uuid: str, conflict_key: str) -> str:
        """Upsert a suggestion decision; last write wins. Returns the new ``decision_id``.

        The decision recorded is :data:`SAME_PERSON`: the operator rejected the suggestion that
        this entity is two people.
        """
        self._ensure_ready()
        decision_id = uuidlib.uuid4().hex
        now = _utc_now_iso()
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO split_suggestion_decisions
                    (entity_uuid, conflict_key, decision, decision_id, decided_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(entity_uuid, conflict_key) DO UPDATE SET
                    decision = excluded.decision,
                    decision_id = excluded.decision_id,
                    decided_at = excluded.decided_at
                """,
                (str(entity_uuid), str(conflict_key), SAME_PERSON, decision_id, now),
            )
            conn.commit()
        return decision_id

    def clear(self, entity_uuid: str, conflict_key: str) -> bool:
        """Remove the pair's row. Returns True if a row was deleted."""
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            cursor = conn.execute(
                "DELETE FROM split_suggestion_decisions "
                "WHERE entity_uuid = ? AND conflict_key = ?",
                (str(entity_uuid), str(conflict_key)),
            )
            conn.commit()
            return cursor.rowcount > 0

    # ------------------------------------------------------------------ reads
    def dismissed(self, pairs: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
        """The pairs among ``pairs`` that carry a stored decision.

        ``pairs`` is an iterable of ``(entity_uuid, conflict_key)``. The read is chunked by
        entity uuid so a long suggestion list cannot exceed SQLite's bind-parameter limit.
        """
        self._ensure_ready()
        wanted = _dedupe_pairs(pairs)
        if not wanted:
            return set()
        by_entity: dict[str, set[str]] = {}
        for entity_uuid, conflict_key in wanted:
            by_entity.setdefault(entity_uuid, set()).add(conflict_key)
        hits: set[tuple[str, str]] = set()
        with connect_telemetry_db(self.db_path) as conn:
            for chunk in _split_chunks(list(by_entity)):
                rows = conn.execute(
                    f"""
                    SELECT entity_uuid, conflict_key
                    FROM split_suggestion_decisions
                    WHERE entity_uuid IN ({_split_placeholders(chunk)})
                    """,
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    pair = (str(row[0]), str(row[1]))
                    if pair in wanted:
                        hits.add(pair)
        return hits


def _dedupe_pairs(pairs: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    wanted: set[tuple[str, str]] = set()
    for entity_uuid, conflict_key in pairs:
        entity_text = str(entity_uuid)
        conflict_text = str(conflict_key)
        if entity_text and conflict_text:
            wanted.add((entity_text, conflict_text))
    return wanted


def _split_chunks(values: Sequence[str]) -> list[list[str]]:
    return [
        list(values[i : i + _SPLIT_PARAM_CHUNK])
        for i in range(0, len(values), _SPLIT_PARAM_CHUNK)
    ]


def _split_placeholders(values: Sequence[str]) -> str:
    return ", ".join("?" for _ in values)


__all__ = ["SAME_PERSON", "SplitSuggestionDecisionStore"]
