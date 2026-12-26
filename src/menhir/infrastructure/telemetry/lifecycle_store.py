"""Lifecycle, merge, revision, and operation-stat telemetry operations."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from menhir.infrastructure.telemetry.helpers import (
    _json_default,
    _span_days,
    _utc_now_iso,
    add_column_if_missing,
)
from menhir.infrastructure.telemetry.lifecycle_store_stats import TelemetryRetentionStatsMixin

if TYPE_CHECKING:
    from menhir.infrastructure.graph_operations_erasure_watermark import ErasureWatermark

logger = logging.getLogger(__name__)

#: Ceiling for an archived field value in `memory_revisions`. This is the ONLY surviving copy of
#: a node body once decay compresses it, so the old 2,000-character cap silently discarded the
#: tail of anything longer on the success path (CF-101). Sized to hold a whole memory body
#: rather than a preview; the truncation marker remains for the pathological case.
_MAX_REVISION_VALUE_LEN = 100_000


def initialize_lifecycle_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lifecycle_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at TEXT NOT NULL,
            phase TEXT NOT NULL,
            event TEXT NOT NULL,
            status TEXT NOT NULL,
            episode_uuid TEXT,
            details_json TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lifecycle_events_phase_recorded
        ON lifecycle_events (phase, recorded_at)
        """
    )
    lifecycle_columns = {
        row[1]
        for row in conn.execute(
            "PRAGMA table_info(lifecycle_events)"
        ).fetchall()
    }
    add_column_if_missing(conn, "lifecycle_events", "episode_uuid", "TEXT", lifecycle_columns)
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lifecycle_events_episode_recorded
        ON lifecycle_events (episode_uuid, recorded_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lifecycle_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at TEXT NOT NULL,
            action TEXT NOT NULL,
            node_uuid TEXT NOT NULL,
            session_id TEXT,
            trigger TEXT NOT NULL,
            before_freshness TEXT,
            after_freshness TEXT,
            llm_used INTEGER,
            duration_ms INTEGER,
            notes TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lifecycle_actions_node
        ON lifecycle_actions(node_uuid, recorded_at DESC)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lifecycle_actions_action
        ON lifecycle_actions(action, recorded_at DESC)
        """
    )


def select_lifecycle_events(
    conn: sqlite3.Connection, *, limit: int, component: str | None, episode_uuid: str | None,
) -> list[dict[str, Any]]:
    """Newest lifecycle events first, optionally for one component and one correlation id."""
    clauses: list[str] = []
    params: list[Any] = []
    if component:
        clauses.append("phase = ?")
        params.append(component)
    if episode_uuid:
        clauses.append("episode_uuid = ?")
        params.append(episode_uuid)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        f"""
        SELECT id,
               recorded_at,
               phase AS component,
               event,
               status AS state,
               episode_uuid,
               details_json
        FROM lifecycle_events
        {where}
        ORDER BY recorded_at DESC, id DESC
        LIMIT ?
        """,
        (*params, max(1, min(limit, 200))),
    ).fetchall()
    return [dict(row) for row in rows]


def read_lifecycle_events_readonly(
    db_path: Path, *, limit: int = 200, component: str | None = None,
    episode_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """Read events from a telemetry file without opening a store on it.

    Opening a store upgrades the file, which clears the audit details older versions saved.
    """
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
        return select_lifecycle_events(
            conn, limit=limit, component=component, episode_uuid=episode_uuid)


class MergeAuditUnavailable(RuntimeError):
    """The merge-audit read failed, so its result is unknown rather than empty (CF-205).

    Exists so a caller cannot accidentally treat a failed read as "no snapshot recorded". Any
    handler catching this must report the merge's recoverability as UNKNOWN; reporting it as
    unrecoverable is the exact wrong answer, because it discards recovery material that may
    well be sitting in the sidecar.
    """


def _released_subject(
    conn: sqlite3.Connection,
    tables: set[str],
    node_uuid: str,
    read_epoch: int | None,
) -> bool:
    """Whether an ``erased_subject_release`` epoch lets ``node_uuid`` archive again (W1)."""
    if read_epoch is None or "erased_subject_release" not in tables:
        return False
    release = conn.execute(
        "SELECT epoch FROM erased_subject_release WHERE subject_value = ?",
        (node_uuid,),
    ).fetchone()
    return release is not None and read_epoch >= int(release[0])


def _subject_rows_refuse(
    conn: sqlite3.Connection,
    tables: set[str],
    node_uuid: str,
    read_epoch: int | None,
) -> bool:
    """Whether an erasure row refuses a memory revision for ``node_uuid`` (W1)."""
    if "erasure_subjects" in tables:
        rows = conn.execute(
            """
            SELECT purged_at FROM erasure_subjects
            WHERE subject_type IN
                ('NODE_UUID', 'DERIVED_UUID', 'EPISODE_UUID', 'FLAGGED_UUID',
                 'DEPARTED_UUID')
              AND subject_value = ?
            """,
            (node_uuid,),
        ).fetchall()
        if any(row[0] is None for row in rows):
            return True
        if rows and not _released_subject(conn, tables, node_uuid, read_epoch):
            return True
    if "erased_subject_denylist" in tables:
        denied = conn.execute(
            "SELECT 1 FROM erased_subject_denylist WHERE subject_value = ? LIMIT 1",
            (node_uuid,),
        ).fetchone()
        if denied is not None:
            return True
    return False


# Facade: retention pruning and stats aggregation live in lifecycle_store_stats.py and are
# inherited via TelemetryRetentionStatsMixin so every symbol stays importable from here.
class TelemetryLifecycleStoreMixin(TelemetryRetentionStatsMixin):
    def record_lifecycle_event(
        self,
        *,
        recorded_at: str,
        component: str,
        event: str,
        state: str,
        episode_uuid: str | None,
        details_json: str | None,
    ) -> None:
        self._ensure_ready()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO lifecycle_events (
                    recorded_at,
                    phase,
                    event,
                    status,
                    episode_uuid,
                    details_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    recorded_at,
                    component,
                    event,
                    state,
                    episode_uuid,
                    details_json,
                ),
            )
            conn.commit()

    def fetch_recent_lifecycle_events(
        self,
        *,
        limit: int = 50,
        component: str | None = None,
        episode_uuid: str | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_ready()
        with self._connect() as conn:
            return select_lifecycle_events(
                conn, limit=limit, component=component, episode_uuid=episode_uuid)

    # "demote"/"delete" and their triggers back the F5 demote-with-TTL lifecycle
    # (LifecycleService: consolidation demote + TTL-expiry delete). They were added
    # to the caller but missing here, so every demote/delete telemetry write raised
    # ValueError and was silently dropped (the audit "chain of custody" for deletes).
    _VALID_ACTIONS = {"compress", "rehydrate", "gone", "demote", "delete"}
    _VALID_TRIGGERS = {
        "scheduler",
        "manual",
        "decay_sweep",
        "consolidation_demote",
        "demote_ttl_expiry",
    }
    _VALID_FIELDS = {"content", "summary", "scope", "freshness"}
    _VALID_CHANGED_BY = {"ingest", "consolidation", "conflict_resolution", "decay"}

    def record_lifecycle_action(
        self,
        *,
        action: str,
        node_uuid: str,
        session_id: str | None = None,
        trigger: str,
        before_freshness: str | None = None,
        after_freshness: str | None = None,
        llm_used: bool = False,
        duration_ms: int | None = None,
        notes: str | None = None,
        recorded_at: str | None = None,
    ) -> None:
        """Persist a compress/rehydrate/gone/demote/delete lifecycle action."""

        if action not in self._VALID_ACTIONS:
            raise ValueError(
                f"Invalid lifecycle action {action!r}; expected one of {self._VALID_ACTIONS}"
            )
        if trigger not in self._VALID_TRIGGERS:
            raise ValueError(
                f"Invalid trigger {trigger!r}; expected one of {self._VALID_TRIGGERS}"
            )
        self._ensure_ready()
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO lifecycle_actions (
                        recorded_at, action, node_uuid, session_id, trigger,
                        before_freshness, after_freshness, llm_used, duration_ms, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        recorded_at or _utc_now_iso(),
                        action,
                        node_uuid,
                        session_id,
                        trigger,
                        before_freshness,
                        after_freshness,
                        1 if llm_used else 0,
                        duration_ms,
                        notes,
                    ),
                )
                conn.commit()
        except sqlite3.Error:
            logger.warning(
                "Failed to record lifecycle action action=%s node=%s",
                action,
                node_uuid,
                exc_info=True,
            )

    def read_erasure_watermark(self) -> ErasureWatermark:
        """Read before loading the text a merge will audit; pass it to ``record_merge``."""
        from menhir.infrastructure.graph_operations_erasure_watermark import (
            read_erasure_watermark,
        )

        self._ensure_ready()
        with self._connect() as conn:
            return read_erasure_watermark(conn)

    def record_merge(
        self,
        *,
        survivor_uuid: str,
        absorbed_uuid: str,
        similarity: float | None,
        snapshot_json: str,
        survivor_namespace: str | None = None,
        absorbed_namespace: str | None = None,
        erasure_watermark: ErasureWatermark | None = None,
    ) -> bool:
        """Persist a merge to the durable sidecar audit; return whether the row was stored.

        ``snapshot_json`` is the same audit entry written to ``survivor.merge_audit``
        in the graph (absorbed node's properties, relationships, and MENTIONS
        provenance). Unlike the graph property, this row survives deletion of the
        survivor, so an absorbed node stays recoverable even after decay or orphan
        cleanup removes the node that absorbed it.

        Nothing is stored when an erase of anything the entry mentions is unfinished or ran
        after ``erasure_watermark``: its purge would never see this row. Without a watermark,
        any recorded erase of such an item refuses.
        """
        from menhir.infrastructure.graph_operations_erasure_watermark import (
            ErasedSubjectPrepareError,
            ErasureWatermark,
            refuse_erased_subjects,
            snapshot_subject_uuids,
        )

        subjects = snapshot_subject_uuids({}, snapshot_json) | {survivor_uuid, absorbed_uuid}
        self._ensure_ready()
        try:
            with self._connect() as conn:
                # The check and the insert share one write transaction, so no purge runs between.
                conn.execute("BEGIN IMMEDIATE")
                refuse_erased_subjects(
                    conn, subjects, erasure_watermark or ErasureWatermark(0, frozenset())
                )
                inserted = conn.execute(
                    """
                    INSERT INTO merge_audit (
                        recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json,
                        survivor_namespace, absorbed_namespace
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _utc_now_iso(),
                        survivor_uuid,
                        absorbed_uuid,
                        float(similarity) if similarity is not None else None,
                        snapshot_json,
                        survivor_namespace,
                        absorbed_namespace,
                    ),
                )
                # A trigger drops a row that no namespace can be derived for.
                stored = conn.execute(
                    "SELECT 1 FROM merge_audit WHERE id = ?", (inserted.lastrowid,)
                ).fetchone() is not None
                conn.commit()
            return stored
        except ErasedSubjectPrepareError:
            logger.info("Merge audit not stored: an erase covers an item it mentions")
        except sqlite3.Error:
            logger.warning(
                "Failed to record merge audit survivor=%s absorbed=%s",
                survivor_uuid,
                absorbed_uuid,
                exc_info=True,
            )
        return False

    def fetch_merge_audit(
        self,
        *,
        survivor_uuid: str | None = None,
        absorbed_uuid: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Read merge history from the durable sidecar.

        Filter by survivor (what did this node absorb?) or by absorbed uuid (what
        happened to this node?). With neither, returns the most recent merges.
        """
        self._ensure_ready()
        clauses: list[str] = []
        params: list[Any] = []
        if survivor_uuid:
            clauses.append("survivor_uuid = ?")
            params.append(survivor_uuid)
        if absorbed_uuid:
            clauses.append("absorbed_uuid = ?")
            params.append(absorbed_uuid)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        try:
            with self._connect() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    f"""
                    SELECT recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json
                    FROM merge_audit
                    {where}
                    ORDER BY recorded_at DESC
                    LIMIT ?
                    """,
                    tuple(params),
                ).fetchall()
                out = [dict(r) for r in rows]
        except sqlite3.Error as exc:
            # CF-205: this used to log and return []. An empty list is the caller's evidence that
            # NO snapshot exists, and both consumers turn that into a confident verdict --
            # ``legacy_unmerge_coordinator`` reports "this merge is NOT recoverable", and
            # ``merge_recoverability`` silently omits the merge from its degraded lane. A read
            # that failed is not evidence of absence, and here the wrong answer is the one that
            # discards recovery material. Raising is loud and correct; the caller may catch it
            # and report "unknown", but it can no longer mistake it for "none".
            #
            # Made reachable by the CF-1 logger fix: before that, this handler raised NameError
            # on the unbound logger, so the swallow never actually completed.
            logger.warning("Failed to fetch merge audit", exc_info=True)
            raise MergeAuditUnavailable(
                "merge audit read failed; this is not evidence that no snapshot exists"
            ) from exc

        # snapshot_json holds the absorbed node's content, and this read is keyed on uuids with
        # no graph-existence check -- the row outlives the node by design, which is what made it
        # readable after deletion. An erasure of EITHER participant suppresses it, matching the
        # two-party rule the purge uses; matching one side would serve the other's copy.
        from menhir.infrastructure.erasure_subjects import suppressed_node_uuids

        candidates = [r.get("survivor_uuid") for r in out]
        candidates += [r.get("absorbed_uuid") for r in out]
        suppressed = suppressed_node_uuids(self.db_path, candidates)
        if not suppressed:
            return out
        return [
            r
            for r in out
            if r.get("survivor_uuid") not in suppressed
            and r.get("absorbed_uuid") not in suppressed
        ]

    def record_memory_revision(
        self,
        *,
        node_uuid: str,
        field: str,
        old_value: str | None,
        new_value: str | None,
        changed_by: str,
        episode_uuid: str | None = None,
    ) -> None:
        """Persist a per-memory field revision for audit/debugging."""

        if field not in self._VALID_FIELDS:
            raise ValueError(
                f"Invalid revision field {field!r}; expected one of {self._VALID_FIELDS}"
            )
        if changed_by not in self._VALID_CHANGED_BY:
            raise ValueError(
                f"Invalid changed_by {changed_by!r}; expected one of {self._VALID_CHANGED_BY}"
            )
        max_val_len = _MAX_REVISION_VALUE_LEN
        if old_value and len(old_value) > max_val_len:
            old_value = old_value[:max_val_len] + "...[truncated]"
        if new_value and len(new_value) > max_val_len:
            new_value = new_value[:max_val_len] + "...[truncated]"
        self._ensure_ready()
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO memory_revisions (
                        recorded_at, node_uuid, field, old_value, new_value,
                        changed_by, episode_uuid
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _utc_now_iso(),
                        node_uuid,
                        field,
                        old_value,
                        new_value,
                        changed_by,
                        episode_uuid,
                    ),
                )
                conn.commit()
        except sqlite3.Error:
            logger.warning(
                "Failed to record memory revision node=%s field=%s",
                node_uuid,
                field,
                exc_info=True,
            )

    def record_memory_revision_unless_erased(
        self,
        *,
        node_uuid: str,
        field: str,
        old_value: str | None,
        new_value: str | None,
        changed_by: str,
        episode_uuid: str | None = None,
        read_epoch: int | None = None,
    ) -> bool:
        """Persist a revision unless the node is an erasure subject (W1).

        The erasure check and the insert run in ONE ``BEGIN IMMEDIATE``
        transaction, so an erasure recorded between a graph mutation and this
        write cannot be raced by a late archive row. An unpurged row always
        refuses; a purged subject stays erased unless ``erased_subject_release``
        records an epoch at or below *read_epoch*. Returns True when a row was
        written.
        """

        if field not in self._VALID_FIELDS:
            raise ValueError(
                f"Invalid revision field {field!r}; expected one of {self._VALID_FIELDS}"
            )
        if changed_by not in self._VALID_CHANGED_BY:
            raise ValueError(
                f"Invalid changed_by {changed_by!r}; expected one of {self._VALID_CHANGED_BY}"
            )
        max_val_len = _MAX_REVISION_VALUE_LEN
        if old_value and len(old_value) > max_val_len:
            old_value = old_value[:max_val_len] + "...[truncated]"
        if new_value and len(new_value) > max_val_len:
            new_value = new_value[:max_val_len] + "...[truncated]"
        self._ensure_ready()
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                tables = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' "
                        "AND name IN ('erasure_subjects', 'erased_subject_denylist', "
                        "'erased_subject_release')"
                    ).fetchall()
                }
                if _subject_rows_refuse(conn, tables, node_uuid, read_epoch):
                    return False
                conn.execute(
                    """
                    INSERT INTO memory_revisions (
                        recorded_at, node_uuid, field, old_value, new_value,
                        changed_by, episode_uuid
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _utc_now_iso(),
                        node_uuid,
                        field,
                        old_value,
                        new_value,
                        changed_by,
                        episode_uuid,
                    ),
                )
                conn.commit()
                return True
        except sqlite3.Error:
            logger.warning(
                "Failed to record memory revision node=%s field=%s",
                node_uuid,
                field,
                exc_info=True,
            )
            return False
