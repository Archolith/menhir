"""SQLite persistence for Menhir's noticing layer (P1).

All TEXT columns in the noticing tables are registered in
``erasure_inventory.NON_CONTENT_COLUMNS``. To make that classification true by
construction, every write re-validates identifier/token shapes and rejects
free-text prose, URLs, or raw filesystem paths. No column is keyed by
``node_uuid``.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from menhir.domain.noticing import Notice, ensure_utc, parse_timestamp

#: Monotonic fold schema/algorithm version; older writers never overwrite newer rows.
#: v2: keys changed when raw namespaces became the stored identity (contract C1).
CURRENT_FOLD_VERSION = 2

#: Domain token shape (lowercase identifier chars) plus ``:`` for composite keys such as
#: ``<alert>:<threshold>`` and ``<run>:<job>``. No ``@``, ``=`` or uppercase.
_IDENT_RE = re.compile(r"^[a-z0-9_.:#-]{1,64}$")
_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SUBJECT_SEG_RE = re.compile(r"^[a-z0-9_.#=-]{1,64}$")
_STATE_KEY_RE = re.compile(r"^[a-zA-Z0-9_.:/#|=-]{1,256}$")
_AFTER_EVENT_RE = re.compile(r"^restart at \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$")
_ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_VALID_KINDS = frozenset({"number", "outcome", "category", "occurrence"})
_VALID_HABITUATION_STATES = frozenset({"NORMAL", "ALERTED", "ADAPTED"})
_VALID_NOTICE_STATES = frozenset({"OPEN", "PROMOTING", "PROMOTED", "SKIPPED", "FAILED"})
_PROMOTION_DEFAULT_NAMESPACE = "agent-experience"


def validate_ident(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or "://" in value or "\\" in value or not _IDENT_RE.fullmatch(value):
        raise ValueError(f"Invalid noticing {field_name}")
    return value


def validate_namespace(value: str, *, field_name: str = "namespace") -> str:
    """Raw namespace as recorded (contract C1), including the ``_deployment`` pseudo-namespace."""
    if not isinstance(value, str) or not _NAMESPACE_RE.fullmatch(value):
        raise ValueError(f"Invalid noticing {field_name}")
    return value


def validate_promotion_namespace(value: str | None) -> str | None:
    if value is None:
        return None
    if value == _PROMOTION_DEFAULT_NAMESPACE:
        return value
    return validate_namespace(value, field_name="promotion_namespace")


def validate_promotion_error_code(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _ERROR_CODE_RE.fullmatch(value):
        raise ValueError("Invalid noticing promotion_error_code")
    return value


def validate_episode_uuid(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value):
        raise ValueError("Invalid noticing promoted_episode_uuid")
    return value


def validate_notice_state(value: str) -> str:
    if value not in _VALID_NOTICE_STATES:
        raise ValueError("Invalid noticing notice state")
    return value


def validate_promoted_at(value: str | None) -> str | None:
    """ISO-8601 UTC timestamp (``Z`` or ``+00:00``)."""
    if value is None:
        return None
    if not isinstance(value, str) or not _ISO_UTC_RE.fullmatch(value):
        raise ValueError("Invalid noticing promoted_at")
    return value


def validate_subject(value: str) -> str:
    if not isinstance(value, str) or not value or "://" in value or "\\" in value or len(value) > 192:
        raise ValueError("Invalid noticing subject")
    parts = value.split("/")
    if not parts or any(not _SUBJECT_SEG_RE.fullmatch(p) for p in parts):
        raise ValueError("Invalid noticing subject segment")
    return value


def validate_state_key(value: str) -> str:
    if not isinstance(value, str) or "://" in value or "\\" in value or not _STATE_KEY_RE.fullmatch(value):
        raise ValueError("Invalid noticing state key")
    return value


def validate_timestamp(value: str | None, *, field_name: str, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"Missing noticing timestamp {field_name}")
        return None
    if not isinstance(value, str) or not _ISO_TS_RE.fullmatch(value):
        raise ValueError(f"Invalid noticing timestamp {field_name}")
    return value


def validate_after_event(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _AFTER_EVENT_RE.fullmatch(value):
        raise ValueError("Invalid noticing after_event")
    return value


def validate_evidence(refs: Sequence[tuple[str, str]]) -> list[list[str]]:
    out: list[list[str]] = []
    for tbl, key in refs:
        validate_ident(str(tbl), field_name="evidence_table")
        validate_ident(str(key), field_name="evidence_key")
        out.append([str(tbl), str(key)])
    return out


def _validate_json_string_leaf(value: str, *, field_name: str) -> None:
    """Enforce identifier/timestamp-only leaves inside non-content JSON columns."""
    if not isinstance(value, str):
        raise TypeError(f"Invalid noticing {field_name} string")
    if (
        not value
        or "://" in value
        or "\\" in value
        or value.startswith("/")
        or "\n" in value
        or "\r" in value
        or " " in value
        or len(value) > 64
    ):
        raise ValueError(f"Invalid noticing {field_name} string value")
    if not (_IDENT_RE.fullmatch(value) or _ISO_TS_RE.fullmatch(value)):
        raise ValueError(f"Invalid noticing {field_name} string value")


def _validate_compact_json_dict(data: dict[str, Any], *, field_name: str) -> str:
    """Validate that a JSON payload holds only identifier keys and numeric/identifier values."""
    if not isinstance(data, dict):
        raise TypeError(f"Invalid noticing {field_name}: expected dict")
    for k, v in data.items():
        validate_ident(str(k), field_name=f"{field_name}.key")
        if isinstance(v, (int, float, bool)) or v is None:
            continue
        if isinstance(v, str):
            _validate_json_string_leaf(v, field_name=field_name)
            continue
        if isinstance(v, dict):
            _validate_compact_json_dict(v, field_name=f"{field_name}.{k}")
            continue
        if isinstance(v, list):
            for item in v:
                if not isinstance(item, (str, int, float)):
                    raise TypeError(f"Invalid noticing {field_name} list item")
                if isinstance(item, str):
                    _validate_json_string_leaf(item, field_name=f"{field_name}.item")
            continue
        raise ValueError(f"Unsupported value type in noticing {field_name}: {type(v).__name__}")
    return json.dumps(data, sort_keys=True)


@dataclass(frozen=True)
class BaselineRecord:
    namespace: str
    subject: str
    signal: str
    kind: str
    normal: dict[str, Any]
    n_eff: float
    first_seen_at: str
    last_seen_at: str
    built_at: str
    source_cutoff: dict[str, Any]
    fold_version: int = CURRENT_FOLD_VERSION


@dataclass(frozen=True)
class StateRecord:
    key: str
    state: str
    alert_key: str
    onset_at: str | None
    last_notice_id: str | None
    last_notice_at: str | None
    magnitude: float
    fold_version: int = CURRENT_FOLD_VERSION


@dataclass(frozen=True)
class DigestRecord:
    namespace: str
    subject: str
    signal: str
    week_start: str
    kind: str
    normal: dict[str, Any]
    n_eff: float
    notice_counts: dict[str, int]
    built_at: str
    fold_version: int = CURRENT_FOLD_VERSION
    #: False when the week's start predates the rebuild's input lookback (partial slice);
    #: partial slices use INSERT OR IGNORE so they never clobber a previously complete snapshot.
    complete_window: bool = True


def initialize_noticing_schema(conn: sqlite3.Connection) -> None:
    """Create noticing tables if absent (safe across mixed-version servers)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS noticing_baselines (
            namespace TEXT NOT NULL,
            subject TEXT NOT NULL,
            signal TEXT NOT NULL,
            kind TEXT NOT NULL,
            normal_json TEXT NOT NULL,
            n_eff REAL NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            built_at TEXT NOT NULL,
            source_cutoff_json TEXT NOT NULL,
            fold_version INTEGER NOT NULL,
            PRIMARY KEY (namespace, subject, signal)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS noticing_state (
            key TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            alert_key TEXT NOT NULL,
            onset_at TEXT,
            last_notice_id TEXT,
            last_notice_at TEXT,
            magnitude REAL NOT NULL,
            fold_version INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS noticing_notices (
            notice_id TEXT PRIMARY KEY,
            namespace TEXT NOT NULL,
            subject TEXT NOT NULL,
            signal TEXT NOT NULL,
            detector TEXT NOT NULL,
            kind TEXT NOT NULL,
            onset_at TEXT NOT NULL,
            noticed_at TEXT NOT NULL,
            observed_json TEXT NOT NULL,
            expected_json TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            after_event TEXT,
            state TEXT NOT NULL,
            promoted_episode_uuid TEXT,
            promoted_at TEXT,
            fold_version INTEGER NOT NULL DEFAULT 1,
            promotion_namespace TEXT,
            promotion_error_code TEXT,
            promotion_attempts INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    for _col, _ddl in (
        ("fold_version", "INTEGER NOT NULL DEFAULT 1"),
        ("promotion_namespace", "TEXT"),
        ("promotion_error_code", "TEXT"),
        ("promotion_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ):
        notice_cols = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(noticing_notices)").fetchall()
        }
        if _col not in notice_cols:
            conn.execute(f"ALTER TABLE noticing_notices ADD COLUMN {_col} {_ddl}")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_noticing_notices_noticed_at
        ON noticing_notices (noticed_at DESC)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS noticing_digests (
            namespace TEXT NOT NULL,
            subject TEXT NOT NULL,
            signal TEXT NOT NULL,
            week_start TEXT NOT NULL,
            kind TEXT NOT NULL,
            normal_json TEXT NOT NULL,
            n_eff REAL NOT NULL,
            notice_counts_json TEXT NOT NULL,
            built_at TEXT NOT NULL,
            fold_version INTEGER NOT NULL,
            PRIMARY KEY (namespace, subject, signal, week_start)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS noticing_deliveries (
            session_id TEXT NOT NULL,
            state_key TEXT NOT NULL,
            delivered_state TEXT NOT NULL,
            onset_at TEXT NOT NULL DEFAULT '',
            magnitude REAL NOT NULL,
            last_notice_id TEXT,
            delivered_at TEXT NOT NULL,
            PRIMARY KEY (session_id, state_key)
        )
        """
    )
    # Migrate existing noticing_deliveries tables that predate the onset_at column.
    deliv_cols = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(noticing_deliveries)").fetchall()
    }
    if "onset_at" not in deliv_cols:
        conn.execute(
            "ALTER TABLE noticing_deliveries ADD COLUMN onset_at TEXT NOT NULL DEFAULT ''"
        )


def persist_noticing_rebuild(
    conn: sqlite3.Connection,
    *,
    baselines: Sequence[BaselineRecord],
    states: Sequence[StateRecord],
    notices: Sequence[Notice],
    digests: Sequence[DigestRecord] = (),
    fold_version: int = CURRENT_FOLD_VERSION,
    require_lease: Callable[[], None] | None = None,
    snapshot_built_at: datetime | None = None,
) -> dict[str, int]:
    """Atomically persist a P1 noticing rebuild under ``BEGIN IMMEDIATE``.

    Enforces identifier-only validation on every TEXT column and refuses to
    overwrite any baseline, state, or digest row written by a higher
    ``fold_version`` (mixed-version safety). Only rows of this ``fold_version`` are replaced.

    ``require_lease`` is called right before COMMIT and must raise to abort (the transaction is
    rolled back). When ``snapshot_built_at`` is given and the stored newest ``built_at`` for this
    ``fold_version`` is newer, nothing is written and ``stale_snapshot`` is 1 in the result.
    """
    validated_baselines: list[tuple[Any, ...]] = []
    for b in baselines:
        validate_namespace(b.namespace)
        validate_subject(b.subject)
        validate_ident(b.signal, field_name="signal")
        if b.kind not in _VALID_KINDS:
            raise ValueError("Invalid noticing baseline kind")
        normal_json = _validate_compact_json_dict(b.normal, field_name="normal_json")
        cutoff_json = _validate_compact_json_dict(b.source_cutoff, field_name="source_cutoff_json")
        validate_timestamp(b.first_seen_at, field_name="first_seen_at")
        validate_timestamp(b.last_seen_at, field_name="last_seen_at")
        validate_timestamp(b.built_at, field_name="built_at")
        validated_baselines.append(
            (
                b.namespace,
                b.subject,
                b.signal,
                b.kind,
                normal_json,
                float(b.n_eff),
                b.first_seen_at,
                b.last_seen_at,
                b.built_at,
                cutoff_json,
                int(b.fold_version),
            )
        )

    validated_states: list[tuple[Any, ...]] = []
    for s in states:
        validate_state_key(s.key)
        if s.state not in _VALID_HABITUATION_STATES:
            raise ValueError("Invalid noticing habituation state")
        validate_ident(s.alert_key, field_name="alert_key")
        validate_timestamp(s.onset_at, field_name="onset_at", required=False)
        if s.last_notice_id is not None:
            validate_ident(s.last_notice_id, field_name="last_notice_id")
        validate_timestamp(s.last_notice_at, field_name="last_notice_at", required=False)
        validated_states.append(
            (
                s.key,
                s.state,
                s.alert_key,
                s.onset_at,
                s.last_notice_id,
                s.last_notice_at,
                float(s.magnitude),
                int(s.fold_version),
            )
        )

    validated_notices: list[tuple[Any, ...]] = []
    for n in notices:
        validate_ident(n.notice_id, field_name="notice_id")
        validate_namespace(n.namespace)
        validate_subject(n.subject)
        validate_ident(n.signal, field_name="signal")
        validate_ident(n.detector, field_name="detector")
        validate_ident(n.kind, field_name="kind")
        onset_iso = ensure_utc(n.onset_at).isoformat()
        noticed_iso = ensure_utc(n.noticed_at).isoformat()
        obs_json = _validate_compact_json_dict(n.observed, field_name="observed_json")
        exp_json = _validate_compact_json_dict(n.expected, field_name="expected_json")
        ev_json = json.dumps(validate_evidence(n.evidence))
        after_ev = validate_after_event(n.after_event)
        validated_notices.append(
            (
                n.notice_id,
                n.namespace,
                n.subject,
                n.signal,
                n.detector,
                n.kind,
                onset_iso,
                noticed_iso,
                obs_json,
                exp_json,
                ev_json,
                after_ev,
                "OPEN",
                None,
                None,
                int(fold_version),
                None,
                None,
            )
        )

    validated_digests: list[tuple[tuple[Any, ...], bool]] = []
    for d in digests:
        validate_namespace(d.namespace)
        validate_subject(d.subject)
        validate_ident(d.signal, field_name="signal")
        validate_timestamp(d.week_start, field_name="week_start")
        if d.kind not in _VALID_KINDS:
            raise ValueError("Invalid noticing digest kind")
        normal_json = _validate_compact_json_dict(d.normal, field_name="normal_json")
        counts_json = _validate_compact_json_dict(dict(d.notice_counts), field_name="notice_counts_json")
        validate_timestamp(d.built_at, field_name="built_at")
        validated_digests.append(
            (
                (
                    d.namespace,
                    d.subject,
                    d.signal,
                    d.week_start,
                    d.kind,
                    normal_json,
                    float(d.n_eff),
                    counts_json,
                    d.built_at,
                    int(d.fold_version),
                ),
                bool(d.complete_window),
            )
        )

    old_isolation = conn.isolation_level
    conn.isolation_level = None
    baselines_written = 0
    states_written = 0
    notices_inserted = 0
    digests_written = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        if snapshot_built_at is not None:
            newest_row = conn.execute(
                "SELECT MAX(built_at) FROM noticing_baselines WHERE fold_version = ?",
                (int(fold_version),),
            ).fetchone()
            newest = parse_timestamp(newest_row[0]) if newest_row and newest_row[0] else None
            if newest is not None and newest > ensure_utc(snapshot_built_at):
                # A newer rebuild already committed; this snapshot is stale and must not replace it.
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                return {
                    "baselines_written": 0,
                    "states_written": 0,
                    "notices_inserted": 0,
                    "digests_written": 0,
                    "stale_snapshot": 1,
                }
        # Replace only this fold_version's baselines and habituation state so expired alarms are
        # reconciled while rows from any other fold_version are never touched.
        conn.execute("DELETE FROM noticing_baselines WHERE fold_version = ?", (int(fold_version),))
        conn.execute("DELETE FROM noticing_state WHERE fold_version = ?", (int(fold_version),))
        for row in validated_baselines:
            cur = conn.execute(
                """
                INSERT INTO noticing_baselines (
                    namespace, subject, signal, kind, normal_json, n_eff,
                    first_seen_at, last_seen_at, built_at, source_cutoff_json, fold_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, subject, signal) DO UPDATE SET
                    kind = excluded.kind,
                    normal_json = excluded.normal_json,
                    n_eff = excluded.n_eff,
                    first_seen_at = excluded.first_seen_at,
                    last_seen_at = excluded.last_seen_at,
                    built_at = excluded.built_at,
                    source_cutoff_json = excluded.source_cutoff_json,
                    fold_version = excluded.fold_version
                WHERE excluded.fold_version >= noticing_baselines.fold_version
                """,
                row,
            )
            baselines_written += cur.rowcount

        for row in validated_states:
            cur = conn.execute(
                """
                INSERT INTO noticing_state (
                    key, state, alert_key, onset_at, last_notice_id,
                    last_notice_at, magnitude, fold_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    state = excluded.state,
                    alert_key = excluded.alert_key,
                    onset_at = excluded.onset_at,
                    last_notice_id = excluded.last_notice_id,
                    last_notice_at = excluded.last_notice_at,
                    magnitude = excluded.magnitude,
                    fold_version = excluded.fold_version
                WHERE excluded.fold_version >= noticing_state.fold_version
                """,
                row,
            )
            states_written += cur.rowcount

        for row in validated_notices:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO noticing_notices (
                    notice_id, namespace, subject, signal, detector, kind,
                    onset_at, noticed_at, observed_json, expected_json,
                    evidence_json, after_event, state, promoted_episode_uuid, promoted_at,
                    fold_version, promotion_namespace, promotion_error_code
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
            notices_inserted += cur.rowcount

        for row, complete_window in validated_digests:
            if complete_window:
                cur = conn.execute(
                    """
                    INSERT INTO noticing_digests (
                        namespace, subject, signal, week_start, kind, normal_json,
                        n_eff, notice_counts_json, built_at, fold_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(namespace, subject, signal, week_start) DO UPDATE SET
                        kind = excluded.kind,
                        normal_json = excluded.normal_json,
                        n_eff = excluded.n_eff,
                        notice_counts_json = excluded.notice_counts_json,
                        built_at = excluded.built_at,
                        fold_version = excluded.fold_version
                    WHERE excluded.fold_version >= noticing_digests.fold_version
                    """,
                    row,
                )
            else:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO noticing_digests (
                        namespace, subject, signal, week_start, kind, normal_json,
                        n_eff, notice_counts_json, built_at, fold_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )
            digests_written += cur.rowcount

        if require_lease is not None:
            require_lease()
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = old_isolation

    return {
        "baselines_written": baselines_written,
        "states_written": states_written,
        "notices_inserted": notices_inserted,
        "digests_written": digests_written,
    }


def fetch_noticing_baselines(
    conn: sqlite3.Connection,
    *,
    namespace: str | None = None,
    subject_prefix: str = "",
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if namespace:
        clauses.append("namespace = ?")
        params.append(namespace)
    if subject_prefix:
        clauses.append("subject LIKE ?")
        params.append(f"{subject_prefix}%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        f"SELECT * FROM noticing_baselines {where} ORDER BY namespace, subject, signal",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_noticing_notices(
    conn: sqlite3.Connection,
    *,
    namespace: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    where = "WHERE namespace = ?" if namespace else ""
    params: list[Any] = [namespace, int(limit)] if namespace else [int(limit)]
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        f"SELECT * FROM noticing_notices {where} ORDER BY noticed_at DESC, notice_id ASC LIMIT ?",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def week_start_utc(dt: datetime) -> datetime:
    """Return Monday 00:00:00 UTC of the ISO week containing ``dt``."""
    u = ensure_utc(dt)
    monday = u.replace(hour=0, minute=0, second=0, microsecond=0)
    return monday.fromordinal(monday.toordinal() - monday.weekday()).replace(tzinfo=UTC)
