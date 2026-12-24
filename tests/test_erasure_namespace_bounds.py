"""Frozen namespace bounds for sidecar purges (P1 fix).

A namespace erase seals the graph at an epoch, then purges the sidecar. Without a
boundary the purge keeps matching rows written after the seal -- rows that belong to
traffic the erase never sealed. ``NamespaceBounds`` freezes the sidecar at capture time:
a row written before the freeze is blanked, a row written after survives untouched and is
not counted as residue. ``bounds=None`` keeps the historical (unbounded) behaviour.

Every namespace-keyed content column in ``CONTENT_COLUMNS`` (key bucket "namespace") must
declare a rule in ``NAMESPACE_BOUND_RULES``; a missing rule fails the purge closed.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from menhir.infrastructure.telemetry.erasure_inventory import (
    CONTENT_COLUMNS,
    ErasureShape,
)
from menhir.infrastructure.telemetry.erasure_purge import (
    NAMESPACE_BOUND_RULES,
    ErasureSubjects,
    NamespaceBounds,
    _bucket_for,
    capture_namespace_bounds,
    count_residual_content,
    purge_content,
)
from menhir.infrastructure.telemetry.helpers import connect_telemetry_db
from menhir.infrastructure.telemetry.store import McpTelemetryStore

pytestmark = [pytest.mark.unit]

NS = "ns-bounds"
OTHER_NS = "ns-other"
UUID_NS = "ns-uuid"
SEALED_EPOCH = 7


def _db(tmp_path) -> Path:
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    return db


def _hash() -> str:
    return uuid.uuid4().hex


def _bounds(conn) -> NamespaceBounds:
    """Capture bounds with every table empty, i.e. freeze BEFORE any row is written."""
    return capture_namespace_bounds(conn, sealed_epoch=SEALED_EPOCH)


def _seed_before_and_after(db: Path) -> dict[str, int]:
    """Write one pre-freeze row and one post-freeze row into every namespace-keyed table.

    Bounds are captured BETWEEN the two writes, so the pre-freeze row is inside the boundary
    and the post-freeze row is outside it. Returns ids/handles per table.
    """
    pre: dict[str, int] = {}
    with connect_telemetry_db(db) as conn:
        pre["merge_audit"] = _insert_before(conn, "merge_audit")
        pre["mcp_events"] = _insert_before(conn, "mcp_events")
        pre["recall_lab_runs"] = _insert_before(conn, "recall_lab_runs")
        pre["recall_query_log"] = _insert_before(conn, "recall_query_log")
        pre["extraction_lab_runs"] = _insert_before(conn, "extraction_lab_runs")
        pre["obs_before"] = _insert_observation(conn, SEALED_EPOCH - 1, "before")
        conn.commit()

    with connect_telemetry_db(db) as conn:
        pre["_bounds"] = capture_namespace_bounds(conn, sealed_epoch=SEALED_EPOCH)

    with connect_telemetry_db(db) as conn:
        pre["merge_audit_after"] = _insert_before(conn, "merge_audit", after=True)
        pre["mcp_events_after"] = _insert_before(conn, "mcp_events", after=True)
        pre["recall_lab_runs_after"] = _insert_before(conn, "recall_lab_runs", after=True)
        pre["recall_query_log_after"] = _insert_before(conn, "recall_query_log", after=True)
        pre["extraction_lab_runs_after"] = _insert_before(
            conn, "extraction_lab_runs", after=True
        )
        pre["obs_after"] = _insert_observation(conn, SEALED_EPOCH + 1, "after")
        conn.commit()
    return pre


def _insert_before(conn, table: str, *, after: bool = False) -> int:
    tag = "after" if after else "before"
    if table == "merge_audit":
        cur = conn.execute(
            "INSERT INTO merge_audit (recorded_at, survivor_uuid, absorbed_uuid, "
            "snapshot_json, survivor_namespace) VALUES ('t', ?, ?, ?, ?)",
            (_hash(), _hash(), f'{{"secret": "{tag}"}}', NS),
        )
    elif table == "mcp_events":
        cur = conn.execute(
            "INSERT INTO mcp_events (started_at, completed_at, duration_ms, operation, "
            "kind, success, payload_preview, namespace) "
            "VALUES ('t', 't', 1, 'op', 'k', 1, ?, ?)",
            (f"secret-{tag}", NS),
        )
    elif table == "recall_lab_runs":
        cur = conn.execute(
            "INSERT INTO recall_lab_runs (recorded_at, query, preset, namespace, "
            "judge_enabled, tied_ids_json, arms_json, request_json, result_json) "
            "VALUES ('t', ?, 'p', ?, 0, '[]', '[]', '{}', '{}')",
            (f"secret-{tag}", NS),
        )
    elif table == "recall_query_log":
        cur = conn.execute(
            "INSERT INTO recall_query_log (operation, query, namespace) VALUES ('op', ?, ?)",
            (f"secret-{tag}", NS),
        )
    elif table == "extraction_lab_runs":
        cur = conn.execute(
            "INSERT INTO extraction_lab_runs (recorded_at, current_message, arms_json, "
            "request_json, result_json, namespace) VALUES ('t', ?, '[]', '{}', '{}', ?)",
            (f"secret-{tag}", NS),
        )
    else:  # pragma: no cover - guard against a typo'd table name in a test
        raise AssertionError(table)
    return int(cur.lastrowid)


def _insert_observation(conn, gate_epoch: int, tag: str) -> str:
    digest = _hash()
    conn.execute(
        "INSERT INTO graphiti_observations (observation_sha256, namespace, schema_id, "
        "gate_epoch, payload, created_at) VALUES (?, ?, 's', ?, ?, 't')",
        (digest, NS, gate_epoch, f"secret-{tag}".encode()),
    )
    # graphiti_replay_vectors: bounded THROUGH the observation's gate_epoch.
    conn.execute(
        "INSERT INTO graphiti_replay_vectors (observation_sha256, input_sha256, "
        "namespace, model, dimensions, vector) VALUES (?, ?, ?, 'm', 3, ?)",
        (digest, _hash(), NS, f"vec-{tag}".encode()),
    )
    return digest


def _scalar(db: Path, sql: str, params: tuple = ()):
    with connect_telemetry_db(db) as conn:
        return conn.execute(sql, params).fetchone()[0]


# ------------------------------------------------------------------ capture


def test_capture_namespace_bounds_records_max_pk_per_table(tmp_path):
    db = _db(tmp_path)
    with connect_telemetry_db(db) as conn:
        # No rows yet: every bound is 0, empty tables included.
        bounds = capture_namespace_bounds(conn, sealed_epoch=SEALED_EPOCH)
    assert bounds.sealed_epoch == SEALED_EPOCH
    for table in (
        "merge_audit", "mcp_events", "recall_lab_runs", "recall_query_log",
        "extraction_lab_runs",
    ):
        assert bounds.id_bounds[table] == 0
    # gate_epoch-bounded tables are not in id_bounds at all.
    assert "graphiti_observations" not in bounds.id_bounds
    assert "graphiti_replay_vectors" not in bounds.id_bounds


def test_capture_namespace_bounds_after_rows_records_ids(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    with connect_telemetry_db(db) as conn:
        bounds = capture_namespace_bounds(conn, sealed_epoch=SEALED_EPOCH)
    assert bounds.id_bounds["mcp_events"] == pre["mcp_events_after"]
    assert bounds.id_bounds["merge_audit"] == pre["merge_audit_after"]


# ------------------------------------------------------------------ per-table freeze


def _purge_and_count(db: Path, bounds: NamespaceBounds | None) -> dict[str, int]:
    subjects = ErasureSubjects(namespaces=frozenset({NS}))
    with connect_telemetry_db(db) as conn:
        purge_content(conn, subjects, bounds=bounds)
        conn.commit()
    with connect_telemetry_db(db) as conn:
        return count_residual_content(conn, subjects, bounds=bounds)


def test_merge_audit_pre_freeze_blanked_post_freeze_survives(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    residual = _purge_and_count(db, pre["_bounds"])
    assert "merge_audit.snapshot_json" not in residual
    # snapshot_json is NOT NULL -> blanked with the erasure marker, never NULL/''.
    assert _scalar(
        db, "SELECT snapshot_json FROM merge_audit WHERE id = ?", (pre["merge_audit"],)
    ) == '{"__erased__": true, "by": "CF-165"}'
    assert _scalar(
        db, "SELECT snapshot_json FROM merge_audit WHERE id = ?",
        (pre["merge_audit_after"],),
    ) == '{"secret": "after"}'


def test_mcp_events_pre_freeze_blanked_post_freeze_survives(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    residual = _purge_and_count(db, pre["_bounds"])
    assert "mcp_events.payload_preview" not in residual
    assert _scalar(
        db, "SELECT payload_preview FROM mcp_events WHERE id = ?", (pre["mcp_events"],)
    ) is None
    assert _scalar(
        db, "SELECT payload_preview FROM mcp_events WHERE id = ?", (pre["mcp_events_after"],)
    ) == "secret-after"


def test_recall_lab_runs_pre_freeze_blanked_post_freeze_survives(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    residual = _purge_and_count(db, pre["_bounds"])
    assert "recall_lab_runs.query" not in residual
    # recall_lab_runs.query is NOT NULL -> the erasure marker.
    assert _scalar(
        db, "SELECT query FROM recall_lab_runs WHERE id = ?", (pre["recall_lab_runs"],)
    ) == '{"__erased__": true, "by": "CF-165"}'
    assert _scalar(
        db, "SELECT query FROM recall_lab_runs WHERE id = ?", (pre["recall_lab_runs_after"],)
    ) == "secret-after"


def test_recall_query_log_pre_freeze_blanked_post_freeze_survives(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    residual = _purge_and_count(db, pre["_bounds"])
    assert "recall_query_log.query" not in residual
    assert _scalar(
        db, "SELECT query FROM recall_query_log WHERE id = ?", (pre["recall_query_log"],)
    ) is None
    assert _scalar(
        db, "SELECT query FROM recall_query_log WHERE id = ?",
        (pre["recall_query_log_after"],),
    ) == "secret-after"


def test_extraction_lab_runs_pre_freeze_blanked_post_freeze_survives(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    residual = _purge_and_count(db, pre["_bounds"])
    assert "extraction_lab_runs.current_message" not in residual
    # current_message is NOT NULL -> the erasure marker.
    assert _scalar(
        db, "SELECT current_message FROM extraction_lab_runs WHERE id = ?",
        (pre["extraction_lab_runs"],),
    ) == '{"__erased__": true, "by": "CF-165"}'
    assert _scalar(
        db, "SELECT current_message FROM extraction_lab_runs WHERE id = ?",
        (pre["extraction_lab_runs_after"],),
    ) == "secret-after"


def test_graphiti_observations_bounded_by_gate_epoch(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    residual = _purge_and_count(db, pre["_bounds"])
    assert "graphiti_observations.payload" not in residual
    # Pre-freeze observation (gate_epoch < sealed) is blanked; post-freeze survives.
    assert _scalar(
        db, "SELECT payload FROM graphiti_observations WHERE observation_sha256 = ?",
        (pre["obs_before"],),
    ) is None
    assert _scalar(
        db, "SELECT payload FROM graphiti_observations WHERE observation_sha256 = ?",
        (pre["obs_after"],),
    ) == b"secret-after"


def test_graphiti_replay_vectors_bounded_through_observation_gate_epoch(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    residual = _purge_and_count(db, pre["_bounds"])
    assert "graphiti_replay_vectors.vector" not in residual
    assert _scalar(
        db, "SELECT vector FROM graphiti_replay_vectors WHERE observation_sha256 = ?",
        (pre["obs_before"],),
    ) is None
    assert _scalar(
        db, "SELECT vector FROM graphiti_replay_vectors WHERE observation_sha256 = ?",
        (pre["obs_after"],),
    ) == b"vec-after"


def test_gate_epoch_bound_is_inclusive_at_sealed_epoch(tmp_path):
    """The bound is ``gate_epoch <= sealed_epoch``: a row AT the sealed epoch is blanked,
    a row one epoch later survives (the release bumps the epoch again)."""
    db = _db(tmp_path)
    with connect_telemetry_db(db) as conn:
        bounds = _bounds(conn)
        at_seal = _insert_observation(conn, SEALED_EPOCH, "at-seal")
        after_seal = _insert_observation(conn, SEALED_EPOCH + 1, "after-seal")
        conn.commit()
    residual = _purge_and_count(db, bounds)
    assert "graphiti_observations.payload" not in residual
    assert "graphiti_replay_vectors.vector" not in residual
    # gate_epoch == SEALED_EPOCH is inside the inclusive bound -> blanked.
    assert _scalar(
        db, "SELECT payload FROM graphiti_observations WHERE observation_sha256 = ?",
        (at_seal,),
    ) is None
    assert _scalar(
        db, "SELECT vector FROM graphiti_replay_vectors WHERE observation_sha256 = ?",
        (at_seal,),
    ) is None
    # gate_epoch == SEALED_EPOCH + 1 is strictly greater -> survives untouched.
    assert _scalar(
        db, "SELECT payload FROM graphiti_observations WHERE observation_sha256 = ?",
        (after_seal,),
    ) == b"secret-after-seal"
    assert _scalar(
        db, "SELECT vector FROM graphiti_replay_vectors WHERE observation_sha256 = ?",
        (after_seal,),
    ) == b"vec-after-seal"
# ------------------------------------------------------------------ uuid-keyed stays unbounded


def test_uuid_keyed_row_after_boundary_is_still_blanked(tmp_path):
    """A node_uuid-keyed match is not a namespace bucket, so the freeze does not spare it."""
    db = _db(tmp_path)
    node = _hash()
    with connect_telemetry_db(db) as conn:
        bounds = _bounds(conn)
        # Written AFTER the freeze, but matched by node_uuid, not namespace.
        conn.execute(
            "INSERT INTO memory_revisions (recorded_at, node_uuid, field, old_value, "
            "changed_by) VALUES ('t', ?, 'f', 'secret-late', 'me')",
            (node,),
        )
        conn.commit()
    subjects = ErasureSubjects(node_uuids=frozenset({node}))
    with connect_telemetry_db(db) as conn:
        purge_content(conn, subjects, bounds=bounds)
        conn.commit()
    with connect_telemetry_db(db) as conn:
        residual = count_residual_content(conn, subjects, bounds=bounds)
    assert residual.get("memory_revisions.old_value") is None
    assert _scalar(
        db, "SELECT old_value FROM memory_revisions WHERE node_uuid = ?", (node,)
    ) is None


def test_any_subject_namespace_clause_is_bounded_uuid_clause_is_not(tmp_path):
    """recall_query_log is ANY_SUBJECT over (namespace, session_id): the namespace branch is
    frozen, the session branch is not."""
    db = _db(tmp_path)
    session = _hash()
    with connect_telemetry_db(db) as conn:
        bounds = _bounds(conn)
        # Post-freeze row reachable only by the namespace branch -- must survive.
        conn.execute(
            "INSERT INTO recall_query_log (operation, query, namespace) VALUES ('op', ?, ?)",
            ("secret-late-ns", NS),
        )
        # Post-freeze row reachable by session_id -- the uuid/session branch stays UNBOUNDED.
        conn.execute(
            "INSERT INTO recall_query_log (operation, query, session_id) VALUES ('op', ?, ?)",
            ("secret-late-session", session),
        )
        conn.commit()
    subjects = ErasureSubjects(namespaces=frozenset({NS}), session_ids=frozenset({session}))
    with connect_telemetry_db(db) as conn:
        purge_content(conn, subjects, bounds=bounds)
        conn.commit()
    with connect_telemetry_db(db) as conn:
        residual = count_residual_content(conn, subjects, bounds=bounds)
    # The namespace-only row survives (not counted, not purged); the session row is gone.
    assert _scalar(
        db, "SELECT query FROM recall_query_log WHERE namespace = ?", (NS,)
    ) == "secret-late-ns"
    assert _scalar(
        db, "SELECT query FROM recall_query_log WHERE session_id = ?", (session,)
    ) is None
    assert "recall_query_log.query" not in residual


# ------------------------------------------------------------------ bounds=None unchanged


def test_bounds_none_is_unbounded(tmp_path):
    db = _db(tmp_path)
    pre = _seed_before_and_after(db)
    residual = _purge_and_count(db, None)
    # Every row, before AND after the (absent) boundary, is purged and not counted.
    assert residual == {}
    assert _scalar(
        db, "SELECT payload_preview FROM mcp_events WHERE id = ?", (pre["mcp_events_after"],)
    ) is None


# ------------------------------------------------------------------ registry / fail-closed


def test_registry_declares_a_rule_for_every_namespace_keyed_table():
    """Fails when a namespace-keyed content column's table has no NAMESPACE_BOUND_RULES entry."""
    missing = {
        entry.table
        for entry in CONTENT_COLUMNS
        if entry.shape is not ErasureShape.UNADDRESSABLE
        and any(
            _bucket_for(col) == "namespace"
            for col in (*entry.key_columns, *entry.extra_key_columns)
        )
        and entry.table not in NAMESPACE_BOUND_RULES
    }
    assert not missing, f"namespace-keyed tables without a bound rule: {sorted(missing)}"


def test_namespace_keyed_table_without_rule_fails_closed(tmp_path):
    db = _db(tmp_path)
    with connect_telemetry_db(db) as conn:
        bounds = capture_namespace_bounds(conn, sealed_epoch=SEALED_EPOCH)
    # Pretend the rule table forgot mcp_events.
    import menhir.infrastructure.telemetry.erasure_purge as purge_mod

    saved = purge_mod.NAMESPACE_BOUND_RULES.pop("mcp_events")
    try:
        subjects = ErasureSubjects(namespaces=frozenset({NS}))
        with connect_telemetry_db(db) as conn:
            with pytest.raises(ValueError, match="NAMESPACE_BOUND_RULES"):
                purge_content(conn, subjects, bounds=bounds)
    finally:
        purge_mod.NAMESPACE_BOUND_RULES["mcp_events"] = saved


def test_namespace_bound_rules_values_are_known_kinds():
    assert set(NAMESPACE_BOUND_RULES.values()) <= {"id", "gate_epoch", "via_observation_gate_epoch"}
