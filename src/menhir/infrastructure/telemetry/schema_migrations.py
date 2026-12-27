"""Additive schema migrations for the SQLite telemetry sidecar.

``CREATE TABLE IF NOT EXISTS`` does nothing to a table that already exists, so a sidecar
created before a column was introduced keeps its old column set forever. Columns added
after a table shipped therefore need an explicit ``PRAGMA table_info`` / ``ALTER TABLE``
pass, following the idiom in ``infrastructure/graph_operations.py``.

These live outside ``store.py`` because that module is budgeted as a thin owner of
connection + schema only (enforced by ``tests/test_large_module_boundaries.py``), and
migrations accumulate over time.

Every function here must be idempotent: ``_ensure_ready()`` runs on first use in every
process, so a migration re-runs constantly and must be a no-op once applied.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.telemetry.erasure_denylist import ensure_erasure_denylist
from menhir.infrastructure.telemetry.erasure_inventory import (
    CONTENT_COLUMNS,
    PRE_CF29_SENTINEL as _PRE_CF29_SENTINEL,
    unreachable_row_sql,
)
from menhir.infrastructure.telemetry.failure_text import ensure_schema as ensure_failure_text_schema
from menhir.infrastructure.telemetry.helpers import add_column_if_missing

logger = logging.getLogger(__name__)

_NON_EPISODE_SUBJECT_KEY = "__non_episode__"
_EXTRACTION_LAB_UNSCOPED_KEY = "__extraction_lab_unscoped__"


def _normalize_recall_query_log_namespaces(conn: sqlite3.Connection) -> None:
    """Rewrite legacy ``recall_query_log.namespace`` spellings to the canonical silo name.

    The column is matched exactly by a namespace erasure, so a row stored as ``' alpha '`` --
    an old REST request wrote the caller's string verbatim -- is invisible to the erase of
    ``alpha``. :func:`normalize_namespace` is the one rule for "which silo does this value
    mean": it strips surrounding whitespace (spaces, tabs, newlines) and collapses the empty
    and whitespace-only cases to ``default``, preserving case. Rows already canonical are not
    rewritten, so a re-run is a no-op.

    A ``recall_history`` row whose namespace is whitespace-only loses its query text here, for
    the same reason the migration nulls it for NULL/blank: SQLite's ``trim`` only strips spaces,
    so a tab-only namespace slipped past that pass and would otherwise be handed the default
    silo's ownership while still carrying text it never had an owner for.
    """
    cursor = conn.execute(
        "SELECT id, namespace, operation, query FROM recall_query_log WHERE namespace IS NOT NULL"
    )
    while True:
        # Fetched in batches: the table is append-only and can hold far more rows than fit
        # comfortably in memory, and most rows are already canonical.
        rows = cursor.fetchmany(500)
        if not rows:
            return
        for row_id, stored, operation, query in rows:
            canonical = normalize_namespace(stored)
            if canonical == stored:
                continue
            if operation == "recall_history" and query is not None and not stored.strip():
                conn.execute(
                    "UPDATE recall_query_log SET namespace = ?, query = NULL WHERE id = ?",
                    (canonical, row_id),
                )
            else:
                conn.execute(
                    "UPDATE recall_query_log SET namespace = ? WHERE id = ?", (canonical, row_id)
                )


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _ensure_forward_lineage_guards(conn: sqlite3.Connection) -> None:
    """Make the sidecar itself reject/minimize new content that lacks an erasure key.

    CF-165 originally fixed the normal wrapper writers. That is not a sufficient closure
    invariant: ``McpTelemetryStore`` also exposes lower-level insert methods, and a future caller
    can bypass a wrapper without realizing it is also bypassing its lineage/minimization logic.
    These triggers put the invariant at the persistence boundary, in the same transaction as the
    write. Historical rows are deliberately untouched here (apart from the separately documented
    recall-feedback scrub); the guards apply to NEW forward traffic.

    Rules:
    * feedback prose has no sound tenant owner, so it is never persisted;
    * genuinely non-episode diagnostics are retained only after their free-text payload is
      minimized and they receive an explicit operational sentinel rather than a NULL key;
    * a raw MCP event with no namespace is minimized before commit and assigned the reserved
      default scope;
    * Extraction Lab direct inserts with no owner are minimized and placed in the explicit
      synthetic-lab scope;
    * merge snapshots and node-specific lifecycle/revision content fail closed when their
      required ownership key cannot be derived. Silently assigning those records a fake owner
      would make later namespace erasure report success while leaving private recovery content.
    """

    if "reason" in _table_columns(conn, "recall_receipts"):
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_cf165_recall_reason_insert
            AFTER INSERT ON recall_receipts
            WHEN NEW.reason IS NOT NULL
            BEGIN
                UPDATE recall_receipts SET reason = NULL WHERE id = NEW.id;
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_cf165_recall_reason_update
            AFTER UPDATE OF reason ON recall_receipts
            WHEN NEW.reason IS NOT NULL
            BEGIN
                UPDATE recall_receipts SET reason = NULL WHERE id = NEW.id;
            END
            """
        )

    mcp_columns = _table_columns(conn, "mcp_events")
    if {"namespace", "payload_preview", "error"}.issubset(mcp_columns):
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_cf165_mcp_missing_lineage
            AFTER INSERT ON mcp_events
            WHEN NEW.namespace IS NULL OR trim(NEW.namespace) = ''
            BEGIN
                UPDATE mcp_events
                SET namespace = 'default',
                    payload_preview = CASE
                        WHEN NEW.payload_preview IS NULL OR NEW.payload_preview = ''
                            THEN NEW.payload_preview
                        ELSE '[redacted]'
                    END,
                    error = CASE
                        WHEN NEW.error IS NULL OR NEW.error = '' THEN NEW.error
                        ELSE '[redacted]'
                    END
                WHERE id = NEW.id;
            END
            """
        )

    failure_columns = _table_columns(conn, "failure_events")
    if {"episode_uuid", "error", "details_json"}.issubset(failure_columns):
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_cf165_failure_missing_lineage
            AFTER INSERT ON failure_events
            WHEN NEW.episode_uuid IS NULL OR trim(NEW.episode_uuid) = ''
            BEGIN
                UPDATE failure_events
                SET episode_uuid = '{_NON_EPISODE_SUBJECT_KEY}',
                    error = '[redacted]',
                    details_json = CASE
                        WHEN NEW.details_json IS NULL OR NEW.details_json = '' THEN NEW.details_json
                        ELSE '{{}}'
                    END
                WHERE id = NEW.id;
            END
            """
        )

    lifecycle_columns = _table_columns(conn, "lifecycle_events")
    if {"episode_uuid", "details_json"}.issubset(lifecycle_columns):
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_cf165_lifecycle_missing_lineage
            AFTER INSERT ON lifecycle_events
            WHEN NEW.episode_uuid IS NULL OR trim(NEW.episode_uuid) = ''
            BEGIN
                UPDATE lifecycle_events
                SET episode_uuid = '{_NON_EPISODE_SUBJECT_KEY}',
                    details_json = CASE
                        WHEN NEW.details_json IS NULL OR NEW.details_json = '' THEN NEW.details_json
                        WHEN json_valid(NEW.details_json)
                         AND NOT EXISTS (
                                SELECT 1
                                FROM json_tree(NEW.details_json)
                                WHERE type = 'text' AND atom IS NOT NULL AND atom != ''
                            )
                            THEN NEW.details_json
                        ELSE '{{}}'
                    END
                WHERE id = NEW.id;
            END
            """
        )

    llm_columns = _table_columns(conn, "llm_usage_events")
    if {"episode_uuid", "provider_usage_json", "error"}.issubset(llm_columns):
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_cf165_llm_missing_lineage
            AFTER INSERT ON llm_usage_events
            WHEN NEW.episode_uuid IS NULL OR trim(NEW.episode_uuid) = ''
            BEGIN
                UPDATE llm_usage_events
                SET episode_uuid = '{_NON_EPISODE_SUBJECT_KEY}',
                    provider_usage_json = CASE
                        WHEN NEW.provider_usage_json IS NULL OR NEW.provider_usage_json = ''
                            THEN NEW.provider_usage_json
                        ELSE '{{}}'
                    END,
                    error = CASE
                        WHEN NEW.error IS NULL OR NEW.error = '' THEN NEW.error
                        ELSE '[redacted]'
                    END
                WHERE call_id = NEW.call_id;
            END
            """
        )

    task_columns = _table_columns(conn, "episode_task_events")
    if {"episode_uuid", "details_json"}.issubset(task_columns):
        # Episode-task telemetry is semantically episode-specific. A blank UUID is therefore a
        # malformed writer, not a legitimate global event. Keep the operational row but strip the
        # only content-bearing field before assigning the non-episode sentinel.
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_cf165_episode_task_blank_lineage
            AFTER INSERT ON episode_task_events
            WHEN trim(NEW.episode_uuid) = ''
            BEGIN
                UPDATE episode_task_events
                SET episode_uuid = '{_NON_EPISODE_SUBJECT_KEY}',
                    details_json = CASE
                        WHEN NEW.details_json IS NULL OR NEW.details_json = '' THEN NEW.details_json
                        ELSE '{{}}'
                    END
                WHERE id = NEW.id;
            END
            """
        )

    extraction_columns = _table_columns(conn, "extraction_lab_runs")
    extraction_payload = {"namespace", "current_message", "arms_json", "request_json", "result_json"}
    if extraction_payload.issubset(extraction_columns):
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_cf165_extraction_missing_lineage
            AFTER INSERT ON extraction_lab_runs
            WHEN NEW.namespace IS NULL OR trim(NEW.namespace) = ''
            BEGIN
                UPDATE extraction_lab_runs
                SET namespace = '{_EXTRACTION_LAB_UNSCOPED_KEY}',
                    current_message = CASE
                        WHEN NEW.current_message IS NULL OR NEW.current_message = ''
                            THEN NEW.current_message
                        ELSE '[redacted]'
                    END,
                    arms_json = CASE
                        WHEN NEW.arms_json IS NULL OR NEW.arms_json = '' THEN NEW.arms_json
                        ELSE '[]'
                    END,
                    request_json = CASE
                        WHEN NEW.request_json IS NULL OR NEW.request_json = '' THEN NEW.request_json
                        ELSE '{{}}'
                    END,
                    result_json = CASE
                        WHEN NEW.result_json IS NULL OR NEW.result_json = '' THEN NEW.result_json
                        ELSE '{{}}'
                    END
                WHERE id = NEW.id;
            END
            """
        )

    merge_columns = _table_columns(conn, "merge_audit")
    merge_needed = {
        "snapshot_json",
        "survivor_namespace",
        "absorbed_namespace",
    }
    if merge_needed.issubset(merge_columns):
        # Current merge snapshots carry absorbed properties, including namespace. Derive missing
        # lineage at the DB boundary so a direct store call cannot bypass the wrapper's inference.
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_cf165_merge_infer_lineage
            AFTER INSERT ON merge_audit
            WHEN (NEW.survivor_namespace IS NULL OR trim(NEW.survivor_namespace) = '')
              OR (NEW.absorbed_namespace IS NULL OR trim(NEW.absorbed_namespace) = '')
            BEGIN
                UPDATE merge_audit
                SET survivor_namespace = coalesce(
                        nullif(trim(NEW.survivor_namespace), ''),
                        nullif(trim(NEW.absorbed_namespace), ''),
                        CASE WHEN json_valid(NEW.snapshot_json)
                             THEN nullif(trim(json_extract(NEW.snapshot_json, '$.properties.namespace')), '')
                        END
                    ),
                    absorbed_namespace = coalesce(
                        nullif(trim(NEW.absorbed_namespace), ''),
                        nullif(trim(NEW.survivor_namespace), ''),
                        CASE WHEN json_valid(NEW.snapshot_json)
                             THEN nullif(trim(json_extract(NEW.snapshot_json, '$.properties.namespace')), '')
                        END
                    )
                WHERE id = NEW.id;
            END
            """
        )
        # AFTER inference, a genuinely namespace-less snapshot is not safe to keep: its UUID keys
        # may disappear from the graph before a later namespace erasure, making the recovery text
        # invisible to that purge. Remove the inserted row rather than retain unowned content.
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_cf165_merge_drop_unowned
            AFTER INSERT ON merge_audit
            WHEN (NEW.survivor_namespace IS NULL OR trim(NEW.survivor_namespace) = '')
             AND (NEW.absorbed_namespace IS NULL OR trim(NEW.absorbed_namespace) = '')
             AND (
                    json_valid(NEW.snapshot_json) = 0
                 OR json_extract(NEW.snapshot_json, '$.properties.namespace') IS NULL
                 OR trim(json_extract(NEW.snapshot_json, '$.properties.namespace')) = ''
                 )
            BEGIN
                DELETE FROM merge_audit WHERE id = NEW.id;
            END
            """
        )

    action_columns = _table_columns(conn, "lifecycle_actions")
    if {"node_uuid", "notes"}.issubset(action_columns):
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_cf165_lifecycle_action_blank_key
            AFTER INSERT ON lifecycle_actions
            WHEN trim(NEW.node_uuid) = '' AND NEW.notes IS NOT NULL AND NEW.notes != ''
            BEGIN
                UPDATE lifecycle_actions SET notes = NULL WHERE id = NEW.id;
            END
            """
        )

    revision_columns = _table_columns(conn, "memory_revisions")
    if {"node_uuid", "old_value", "new_value"}.issubset(revision_columns):
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_cf165_revision_blank_key
            AFTER INSERT ON memory_revisions
            WHEN trim(NEW.node_uuid) = ''
            BEGIN
                UPDATE memory_revisions
                SET old_value = NULL, new_value = NULL
                WHERE id = NEW.id;
            END
            """
        )


def ensure_lineage_columns(conn: sqlite3.Connection) -> None:
    """Ensure current sidecar content has a sound erasure key where one is derivable (CF-165).

    ``recall_receipts.reason`` is scrubbed instead of assigned fake ownership: a usefulness
    receipt can cover a global/workspace read, so there is no sound session->namespace mapping.

    Recall Lab is different. Its historical ``namespace=NULL`` means exactly "unscoped/default
    recall"; that maps to Menhir's reserved ``default`` namespace. Backfill is therefore provable,
    and a trigger keeps future direct-store callers from recreating NULL-keyed raw query/results.
    """
    additions: dict[str, tuple[str, ...]] = {
        "merge_audit": ("survivor_namespace", "absorbed_namespace"),
        # CF-29: caller identity and execution stage. `track_mcp_call` recorded what ran and how
        # long it took, but not who invoked it, under which tier, or where a failure landed.
        "mcp_events": (
            "namespace", "node_uuid",
            "client_name", "client_id", "session_id", "tier", "stage",
        ),
        "extraction_lab_runs": ("namespace",),
    }
    for table, columns in additions.items():
        existing = _table_columns(conn, table)
        if not existing:
            continue
        for column in columns:
            add_column_if_missing(conn, table, column, "TEXT", existing)

    ensure_failure_text_schema(conn)

    # CF-29 (owner ruling 2026-08-21): stamp pre-existing rows with an explicit sentinel rather
    # than leaving them NULL, so a consumer never has to branch on NULL for these columns.
    #
    # THE TRADE THIS MAKES, recorded because it is not free: NULL would have distinguished "this
    # row predates the column" from "we had no identity for this call". The sentinel collapses
    # both into one value. It is chosen to be unmistakable rather than plausible -- nothing will
    # ever read `pre-cf29` as a real client, whereas an empty string or "unknown" could be
    # confused with a live call that carried no session.
    #
    # Bounded and idempotent: it touches only rows where the column IS NULL, so a second run is a
    # no-op, and rows written after this migration are never rewritten.
    mcp_columns = _table_columns(conn, "mcp_events")
    for column in ("client_name", "client_id", "session_id", "tier", "stage"):
        if column in mcp_columns:
            conn.execute(
                f"UPDATE mcp_events SET {column} = ? WHERE {column} IS NULL",
                (_PRE_CF29_SENTINEL,),
            )

    recall_columns = _table_columns(conn, "recall_receipts")
    if "reason" in recall_columns:
        conn.execute("UPDATE recall_receipts SET reason = NULL WHERE reason IS NOT NULL")

    recall_lab_columns = _table_columns(conn, "recall_lab_runs")
    if "namespace" in recall_lab_columns:
        # In RecallLabRequest, None is the normal unscoped/default graph read -- unlike
        # Extraction Lab's synthetic fixtures, this ownership is deterministic.
        conn.execute(
            "UPDATE recall_lab_runs SET namespace = 'default' "
            "WHERE namespace IS NULL OR namespace = ''"
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_recall_lab_namespace_lineage
            AFTER INSERT ON recall_lab_runs
            WHEN NEW.namespace IS NULL OR NEW.namespace = ''
            BEGIN
                UPDATE recall_lab_runs SET namespace = 'default' WHERE id = NEW.id;
            END
            """
        )

    if "namespace" in _table_columns(conn, "recall_query_log"):
        # recall_history never recorded the namespace it ran in, so its unowned text could belong
        # to any silo: drop it. Everywhere else NULL meant the default silo. This runs BEFORE the
        # default is assigned below, so a row that only becomes owned by that assignment still
        # loses its text -- after it, the row would look owned and keep it.
        conn.execute(
            "UPDATE recall_query_log SET query = NULL "
            "WHERE operation = 'recall_history' AND (namespace IS NULL OR trim(namespace) = '')"
        )
        conn.execute(
            "UPDATE recall_query_log SET namespace = 'default' "
            "WHERE namespace IS NULL OR trim(namespace) = ''"
        )
        # Legacy spellings (' alpha ', 'alpha\t') are matched exactly by a namespace erasure, so
        # the erase of 'alpha' would miss them. Normalize to the canonical silo name.
        _normalize_recall_query_log_namespaces(conn)
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_recall_query_log_namespace_lineage
            AFTER INSERT ON recall_query_log
            WHEN NEW.namespace IS NULL OR trim(NEW.namespace) = ''
            BEGIN
                UPDATE recall_query_log
                SET namespace = 'default',
                    query = CASE WHEN NEW.operation = 'recall_history' THEN NULL ELSE query END
                WHERE id = NEW.id;
            END
            """
        )

    if "details_json" in _table_columns(conn, "lifecycle_events"):
        # Older recall_audit rows hold a raw slice of the query under a correlation id that no
        # erasure resolves. CASE, not AND: SQLite may evaluate AND terms in either order, and
        # json_extract raises on invalid JSON.
        conn.execute(
            """
            UPDATE lifecycle_events
            SET details_json = json_remove(details_json, '$.query')
            WHERE phase = 'recall_audit'
              AND CASE WHEN json_valid(details_json)
                       THEN json_type(details_json, '$.query') IS NOT NULL ELSE 0 END
            """
        )

    _ensure_forward_lineage_guards(conn)
    ensure_replay_observation_schema(conn)
    ensure_erasure_denylist(conn)

    conn.execute("CREATE TABLE IF NOT EXISTS lab_runs_cleared (done_at TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS audit_details_cleared (done_at TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS unreachable_call_text_cleared (done_at TEXT NOT NULL)")


def ensure_replay_observation_schema(conn: sqlite3.Connection) -> None:
    """Tables of the retained Graphiti observation store (#469, Phase 3).

    ``payload`` and ``vector`` are nullable so the erasure purge can blank them. Vectors are keyed
    by observation, never shared, so erasing one episode cannot touch another's rows. Created
    before the denylist triggers, which read these tables.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS graphiti_observations (
            observation_sha256 TEXT PRIMARY KEY,
            namespace          TEXT NOT NULL,
            queue_uuid         TEXT,
            twin_uuid          TEXT,
            schema_id          TEXT NOT NULL,
            gate_epoch         INTEGER NOT NULL,
            payload            BLOB,
            created_at         TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_graphiti_observations_ns_created "
        "ON graphiti_observations (namespace, created_at)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS graphiti_replay_vectors (
            observation_sha256 TEXT NOT NULL,
            input_sha256       TEXT NOT NULL,
            namespace          TEXT NOT NULL,
            model              TEXT NOT NULL,
            dimensions         INTEGER NOT NULL,
            vector             BLOB,
            PRIMARY KEY (observation_sha256, input_sha256)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS graphiti_replay_subjects (
            namespace          TEXT NOT NULL,
            subject_uuid       TEXT NOT NULL,
            observation_sha256 TEXT NOT NULL,
            role               TEXT NOT NULL,
            PRIMARY KEY (subject_uuid, observation_sha256)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_graphiti_replay_subjects_obs "
        "ON graphiti_replay_subjects (observation_sha256)"
    )
    # #469 4b: structural replay outcomes (ids, a label and a reason code; never content).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS graphiti_replay_outcomes (
            run_id       TEXT NOT NULL,
            namespace    TEXT NOT NULL,
            queue_uuid   TEXT NOT NULL,
            twin_uuid    TEXT,
            seq          INTEGER,
            outcome      TEXT NOT NULL,
            reason       TEXT,
            started_at   TEXT NOT NULL,
            completed_at TEXT,
            PRIMARY KEY (run_id, queue_uuid)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS erasure_namespace_floor (
            namespace TEXT PRIMARY KEY,
            epoch     INTEGER NOT NULL
        )
        """
    )


def clear_saved_lab_runs_once(conn: sqlite3.Connection) -> None:
    """Delete the lab runs older versions saved, once per sidecar (#895), and commit.

    They can quote a memory, no erase of one memory can find them, and nothing saves new ones.
    Its own transaction, after the schema commit: a clear that fails must not close the store.
    """
    if conn.execute("SELECT 1 FROM lab_runs_cleared LIMIT 1").fetchone():
        return
    for table in ("recall_lab_runs", "extraction_lab_runs"):
        if _table_columns(conn, table):
            conn.execute(f"DELETE FROM {table}")
    conn.execute(
        "INSERT INTO lab_runs_cleared (done_at) VALUES (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"
    )
    conn.commit()


def clear_saved_audit_details_once(conn: sqlite3.Connection) -> None:
    """Null the audit details older versions saved, once per sidecar, and commit.

    Older consolidation/recall audit rows could quote a memory, no erase of one memory can find
    them, and current writers keep only ids, counts, outcomes and fixed reason codes. Runs whether
    or not an audit flag is on, and a fresh database records the marker too. Its own transaction,
    after the schema commit: a clear that fails must not close the store.

    The marker is read first without a lock, so later opens never wait here. It is checked again
    inside the write transaction: two processes opening together would otherwise both read "not
    done", and the second would clear rows written after the marker exists.
    """
    if conn.execute("SELECT 1 FROM audit_details_cleared LIMIT 1").fetchone():
        return
    if conn.in_transaction:
        # BEGIN IMMEDIATE fails while a transaction is already open on this connection.
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM audit_details_cleared LIMIT 1").fetchone():
            conn.commit()
            return
        conn.execute(
            "UPDATE lifecycle_events SET details_json = NULL "
            "WHERE phase IN ('consolidation_audit', 'recall_audit') "
            "AND details_json IS NOT NULL"
        )
        conn.execute(
            "INSERT INTO audit_details_cleared (done_at) "
            "VALUES (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"
        )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
    _try_checkpoint(conn)


def _try_checkpoint(conn: sqlite3.Connection) -> None:
    """Move committed pages into the main file now, so cleared text leaves it.

    Best effort: with another connection reading, the text stays until a later checkpoint. The
    wait is short because a truncating checkpoint blocks writers while it waits for readers.
    """
    busy_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        conn.execute("PRAGMA busy_timeout = 500")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error:
        logger.debug("Checkpoint after the audit clear did not run", exc_info=True)
    finally:
        conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")


def clear_saved_audit_details_or_warn(conn: sqlite3.Connection, db_path: Path) -> None:
    """Run :func:`clear_saved_audit_details_once`, warning instead of failing the open.

    A failed clear must not keep the store closed, and the next start tries again. Only the
    exception class is logged: the sqlite message can quote the row content being cleared.
    """
    try:
        clear_saved_audit_details_once(conn)
    except sqlite3.Error as exc:
        # Its own rollback: a failed lab-run clear must not skip it, nor the reverse.
        conn.rollback()
        logger.warning(
            "Could not clear saved audit details in %s (%s); the next start tries again",
            db_path, type(exc).__name__,
        )


#: Rows one transaction of the old call text clear rewrites, so other writers get the lock between.
_CLEAR_BATCH = 500


def clear_unreachable_call_text_once(conn: sqlite3.Connection) -> None:
    """Null the ``mcp_events`` text no erase can reach, once per sidecar (#894).

    Rows older versions wrote with no node, namespace or session can quote a memory. Ids, times and
    outcomes stay. Current writers always store a namespace, so no new row matches; that is why the
    ids can be found without the write lock, and why a second process doing the same is harmless.
    The marker is written last: a clear that stops half way runs again on the next open. Residue an
    operator accepted with a waiver is cleared too.
    """
    if conn.execute("SELECT 1 FROM unreachable_call_text_cleared LIMIT 1").fetchone():
        return
    if conn.in_transaction:
        # The scan below must not hold the write lock, nor a failure undo the caller's work.
        conn.commit()
    entries = [entry for entry in CONTENT_COLUMNS if entry.table == "mcp_events"]
    unreachable = " AND ".join(sorted({f"({unreachable_row_sql(entry)})" for entry in entries}))
    has_text = " OR ".join(f"({e.column} IS NOT NULL AND {e.column} != '')" for e in entries)
    blanked = ", ".join(f"{entry.column} = NULL" for entry in entries)
    last_id = 0
    while ids := [
        int(row[0])
        for row in conn.execute(
            f"SELECT id FROM mcp_events WHERE id > ? AND {unreachable} AND ({has_text}) "
            "ORDER BY id LIMIT ?",
            (last_id, _CLEAR_BATCH),
        )
    ]:
        marks = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE mcp_events SET {blanked} WHERE id IN ({marks}) AND {unreachable}", ids
        )
        conn.commit()
        last_id = ids[-1]
    conn.execute(
        "INSERT INTO unreachable_call_text_cleared (done_at) "
        "VALUES (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"
    )
    conn.commit()
    _try_checkpoint(conn)


def clear_unreachable_call_text_or_warn(conn: sqlite3.Connection, db_path: Path) -> None:
    """Run :func:`clear_unreachable_call_text_once`, warning instead of failing the open.

    Until it succeeds the census counts what is left, so an erase reports itself incomplete, unless
    a waiver covers those rows. Only the exception class is logged: the sqlite message can quote the
    text being cleared.
    """
    try:
        clear_unreachable_call_text_once(conn)
    except sqlite3.Error as exc:
        conn.rollback()
        logger.warning(
            "Could not clear old call log text in %s (%s); the next start tries again",
            db_path, type(exc).__name__,
        )


__all__ = [
    "clear_saved_audit_details_once",
    "clear_saved_audit_details_or_warn",
    "clear_saved_lab_runs_once",
    "clear_unreachable_call_text_once",
    "clear_unreachable_call_text_or_warn",
    "ensure_lineage_columns",
    "ensure_replay_observation_schema",
]
