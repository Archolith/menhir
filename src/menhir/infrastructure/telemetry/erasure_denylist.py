"""Erased-subject denylist and the generated content-table triggers (erasure rebuild, P3).

``erased_subject_denylist`` holds the uuids of closure subjects of an EXPLICIT_ERASURE op. A
BEFORE INSERT trigger per content-bearing table, and a BEFORE UPDATE OF <column> trigger per
content column, keep a late writer (an in-flight worker, a retry) from storing an erased subject's
text: ``RAISE(IGNORE)`` in the same write transaction, except in ``KEEP_ROW_TABLES`` (below).

Design rules (plan 2.2 G-sidecar, 3.5):

* Generated from ``CONTENT_COLUMNS``; never hand-listed. A column is either triggered or named
  in ``DENYLIST_EXCLUDED`` with a reason.
* The trigger matches the row's OWN uuid subject column (``node_uuid``, ``episode_uuid``, ...).
  Namespace and session keys are never matched.
* ``KEEP_ROW_TABLES`` keep the row and lose its text: the call log must still show that the
  erase itself ran (#892), and its row names the erased uuid.
* NEVER on ``graph_operations`` or ``graph_operation_subjects``: the saga's own journal row
  indexes its target as a subject.
* The UPDATE trigger lets a *blanking* write through (NULL, '' or the erasure marker), so the
  erase's own purge is not swallowed by the denylist the same erase populated.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.telemetry.erasure_inventory import (
    CONTENT_COLUMNS,
    DENYLIST_EXCLUDED,
    ErasureShape,
)

DENYLIST_TABLE = "erased_subject_denylist"
RELEASE_TABLE = "erased_subject_release"
TRIGGER_PREFIX = "trg_erased_deny_"
JOURNAL_TABLES = frozenset({"graph_operations", "graph_operation_subjects"})
#: Tables whose late rows are kept without their content instead of being dropped.
KEEP_ROW_TABLES = frozenset({"mcp_events"})

_DENYLIST_DDL = (
    f"CREATE TABLE IF NOT EXISTS {DENYLIST_TABLE} ("
    "subject_value TEXT PRIMARY KEY, op_id TEXT)"
)
_RELEASE_DDL = (
    "CREATE TABLE IF NOT EXISTS erased_subject_release ("
    "subject_value TEXT PRIMARY KEY, epoch INTEGER NOT NULL)"
)


def _is_uuid_key(column: str) -> bool:
    return not (column == "namespace" or column.endswith("_namespace") or column == "session_id")


def denylist_plan() -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """``table -> (subject columns, content columns)`` for every triggered table."""
    subjects: dict[str, list[str]] = defaultdict(list)
    contents: dict[str, list[str]] = defaultdict(list)
    for entry in CONTENT_COLUMNS:
        if (entry.table, entry.column) in DENYLIST_EXCLUDED:
            continue
        if entry.table in JOURNAL_TABLES or entry.shape is ErasureShape.INDEXED_SUBJECT:
            continue
        keys = [k for k in entry.key_columns if _is_uuid_key(k)]
        if not keys:
            continue
        for key in keys:
            if key not in subjects[entry.table]:
                subjects[entry.table].append(key)
        if entry.column not in contents[entry.table]:
            contents[entry.table].append(entry.column)
    return {t: (tuple(subjects[t]), tuple(contents[t])) for t in contents}


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _denied(subject_columns: tuple[str, ...]) -> str:
    return "(" + " OR ".join(
        f"NEW.{c} IN (SELECT subject_value FROM {DENYLIST_TABLE})" for c in subject_columns
    ) + ")"


def trigger_statements(
    table: str, subject_columns: tuple[str, ...], content_columns: tuple[str, ...]
) -> list[tuple[str, str]]:
    """``(trigger name, CREATE TRIGGER sql)`` pairs for one content table. Pure: no connection."""
    marker = ERASED_MARKER.replace("'", "''")
    insert_name = f"{TRIGGER_PREFIX}ins_{table}"
    if table in KEEP_ROW_TABLES:
        # AFTER, because a BEFORE trigger cannot change NEW. The namespace is set here too: for a
        # row without one, the UPDATE trigger below ignores trg_cf165_mcp_missing_lineage's whole
        # update, namespace included.
        blanked = ", ".join(f"{column} = NULL" for column in content_columns)
        insert_sql = (
            f"CREATE TRIGGER IF NOT EXISTS {insert_name} AFTER INSERT ON {table} "
            f"WHEN {_denied(subject_columns)} BEGIN UPDATE {table} SET {blanked}, "
            "namespace = coalesce(nullif(trim(NEW.namespace), ''), 'default') "
            "WHERE id = NEW.id; END"
        )
    else:
        insert_sql = (
            f"CREATE TRIGGER IF NOT EXISTS {insert_name} BEFORE INSERT ON {table} "
            f"WHEN {_denied(subject_columns)} BEGIN SELECT RAISE(IGNORE); END"
        )
    out = [(insert_name, insert_sql)]
    for column in content_columns:
        name = f"{TRIGGER_PREFIX}upd_{table}_{column}"
        out.append(
            (
                name,
                f"CREATE TRIGGER IF NOT EXISTS {name} BEFORE UPDATE OF {column} ON {table} "
                f"WHEN {_denied(subject_columns)} AND NEW.{column} IS NOT NULL "
                f"AND NEW.{column} != '' AND NEW.{column} != '{marker}' "
                "BEGIN SELECT RAISE(IGNORE); END",
            )
        )
    return out


REPLAY_OBSERVATIONS = "graphiti_observations"
REPLAY_VECTORS = "graphiti_replay_vectors"
_REPLAY_TABLES = (
    REPLAY_OBSERVATIONS, REPLAY_VECTORS, "graphiti_replay_subjects", "erasure_namespace_floor"
)


def replay_trigger_statements() -> list[tuple[str, str]]:
    """``(name, CREATE TRIGGER sql)`` for the two retained-observation tables (#469, Phase 3).

    The observation row is ignored when an index row of the same observation names a denylisted
    uuid, or when its ``gate_epoch`` is below the namespace's erasure floor. A vector row is
    ignored unless its parent payload exists and is not NULL (that row passed both checks in the
    same transaction). ``stage()`` reads the rows back, so an ignore becomes ``StageRefused``.
    """
    obs = f"{TRIGGER_PREFIX}ins_{REPLAY_OBSERVATIONS}"
    vec = f"{TRIGGER_PREFIX}ins_{REPLAY_VECTORS}"
    return [
        (
            obs,
            f"CREATE TRIGGER IF NOT EXISTS {obs} BEFORE INSERT ON {REPLAY_OBSERVATIONS} "
            "WHEN EXISTS (SELECT 1 FROM graphiti_replay_subjects s "
            "WHERE s.observation_sha256 = NEW.observation_sha256 "
            f"AND s.subject_uuid IN (SELECT subject_value FROM {DENYLIST_TABLE})) "
            "OR NEW.gate_epoch < COALESCE("
            "(SELECT epoch FROM erasure_namespace_floor WHERE namespace = NEW.namespace), 0) "
            "BEGIN SELECT RAISE(IGNORE); END",
        ),
        (
            vec,
            f"CREATE TRIGGER IF NOT EXISTS {vec} BEFORE INSERT ON {REPLAY_VECTORS} "
            f"WHEN NOT EXISTS (SELECT 1 FROM {REPLAY_OBSERVATIONS} o "
            "WHERE o.observation_sha256 = NEW.observation_sha256 AND o.payload IS NOT NULL) "
            "BEGIN SELECT RAISE(IGNORE); END",
        ),
    ]


def release_epoch_trigger_statement() -> tuple[str, str]:
    """``(name, CREATE TRIGGER sql)`` refusing an observation naming a released subject too early.

    An ``erased_subject_release`` row says history for that id may be written again by a writer
    that read at or after the erase epoch: an observation naming the subject is ignored while its
    ``gate_epoch`` is below the row's epoch.
    """
    name = f"{TRIGGER_PREFIX}ins_{REPLAY_OBSERVATIONS}_release_epoch"
    return (
        name,
        f"CREATE TRIGGER IF NOT EXISTS {name} BEFORE INSERT ON {REPLAY_OBSERVATIONS} "
        "WHEN EXISTS (SELECT 1 FROM graphiti_replay_subjects s "
        f"JOIN {RELEASE_TABLE} r ON r.subject_value = s.subject_uuid "
        "WHERE s.observation_sha256 = NEW.observation_sha256 "
        "AND s.namespace = NEW.namespace "
        "AND r.epoch > NEW.gate_epoch) "
        "BEGIN SELECT RAISE(IGNORE); END",
    )


def _drops_the_row(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?", (name,)
    ).fetchone()
    return row is not None and "RAISE(IGNORE)" in str(row[0])


def _replace_row_dropping_trigger(conn: sqlite3.Connection, name: str, sql: str) -> None:
    """Swap an older version's insert trigger for *sql*, in one transaction.

    The name stays the same, so an older process that is still running finds the trigger present
    and does not add its own back. sqlite3 opens no transaction for DDL, and a gap between the
    drop and the create would let a late writer's text through.
    """
    if not _drops_the_row(conn, name):
        return
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if _drops_the_row(conn, name):
            conn.execute(f"DROP TRIGGER {name}")
            conn.execute(sql)
        if own_transaction:
            conn.commit()
    except sqlite3.Error:
        if own_transaction:
            conn.rollback()
        raise


def ensure_erasure_denylist(conn: sqlite3.Connection) -> None:
    """Create the denylist and release tables, then triggers for every content table that exists.

    Idempotent. The tables are created first and in the same step as the triggers, so a process
    that never readies the subject store cannot hit a trigger over a missing table. A table or
    column absent from this database is skipped (the registry may name one not yet created).
    """
    conn.execute(_DENYLIST_DDL)
    conn.execute(_RELEASE_DDL)
    for table, (subject_cols, content_cols) in denylist_plan().items():
        existing = _table_columns(conn, table)
        if not existing:
            continue
        subjects = tuple(c for c in subject_cols if c in existing)
        contents = tuple(c for c in content_cols if c in existing)
        if not subjects or not contents:
            continue
        if table in KEEP_ROW_TABLES and not {"id", "namespace"} <= existing:
            continue
        for name, sql in trigger_statements(table, subjects, contents):
            if table in KEEP_ROW_TABLES and name == f"{TRIGGER_PREFIX}ins_{table}":
                _replace_row_dropping_trigger(conn, name, sql)
            conn.execute(sql)
    if all(_table_columns(conn, t) for t in _REPLAY_TABLES):
        for _name, sql in (*replay_trigger_statements(), release_epoch_trigger_statement()):
            conn.execute(sql)


def drop_erasure_denylist_triggers(conn: sqlite3.Connection, *, drop_table: bool = False) -> int:
    """Down-migration: drop every generated denylist trigger; optionally its two tables.

    Returns the number of triggers dropped. The denylist rows are kept unless ``drop_table``,
    so re-running ``ensure_erasure_denylist`` restores the fence without losing it.
    """
    names = [
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE ?",
            (TRIGGER_PREFIX + "%",),
        ).fetchall()
    ]
    for name in names:
        conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
    if drop_table:
        conn.execute(f"DROP TABLE IF EXISTS {DENYLIST_TABLE}")
        conn.execute(f"DROP TABLE IF EXISTS {RELEASE_TABLE}")
    return len(names)


__all__ = [
    "DENYLIST_TABLE",
    "KEEP_ROW_TABLES",
    "RELEASE_TABLE",
    "TRIGGER_PREFIX",
    "denylist_plan",
    "drop_erasure_denylist_triggers",
    "ensure_erasure_denylist",
    "release_epoch_trigger_statement",
    "replay_trigger_statements",
    "trigger_statements",
]
