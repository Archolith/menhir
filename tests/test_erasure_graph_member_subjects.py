"""GRAPH_MEMBER subjects are stored already purged and never denylisted (ADR 0028 decision 6).

Always use pytest's ``tmp_path``; never touch the real telemetry database.
"""

from __future__ import annotations

import sqlite3

import pytest

from menhir.infrastructure.erasure_subjects import SUBJECT_TYPES, ErasureSubjectStore


def _store(tmp_path) -> ErasureSubjectStore:
    return ErasureSubjectStore(db_path=tmp_path / "telemetry.db")


def _hash(n: int) -> str:
    return f"TurnEvidence|{n:064x}"


def _explicit_erasure(store: ErasureSubjectStore, op_id: str) -> None:
    store._ensure_ready()
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS graph_operations (op_id TEXT, operation_kind TEXT)"
        )
        conn.execute(
            "INSERT INTO graph_operations (op_id, operation_kind) VALUES (?, 'EXPLICIT_ERASURE')",
            (op_id,),
        )


@pytest.mark.unit
def test_graph_member_is_a_known_subject_type():
    assert "GRAPH_MEMBER" in SUBJECT_TYPES


@pytest.mark.unit
def test_graph_member_is_stored_with_purged_at_set(tmp_path):
    store = _store(tmp_path)
    assert store.record_subjects("op-1", [("GRAPH_MEMBER", _hash(1))]) == 1
    (row,) = store.fetch_subjects("op-1", subject_type="GRAPH_MEMBER")
    assert row["subject_value"] == _hash(1)
    assert row["purged_at"] is not None
    assert row["purged_at"] == row["recorded_at"]


@pytest.mark.unit
def test_graph_member_recording_is_idempotent(tmp_path):
    store = _store(tmp_path)
    pairs = [("GRAPH_MEMBER", _hash(1)), ("GRAPH_MEMBER", _hash(2))]
    assert store.record_subjects("op-1", pairs) == 2
    assert store.record_subjects("op-1", pairs) == 0
    assert len(store.fetch_subjects("op-1", subject_type="GRAPH_MEMBER")) == 2


@pytest.mark.unit
def test_graph_member_is_ignored_by_unpurged_readers(tmp_path):
    store = _store(tmp_path)
    store.record_subjects("op-1", [("GRAPH_MEMBER", _hash(1))])
    assert store.count_unpurged("op-1") == 0
    assert store.fetch_subjects("op-1", unpurged_only=True) == []
    assert store.fetch_subjects("op-1", subject_type="GRAPH_MEMBER", unpurged_only=True) == []


@pytest.mark.unit
def test_graph_member_is_not_denylisted_for_an_explicit_erasure(tmp_path):
    store = _store(tmp_path)
    _explicit_erasure(store, "op-1")
    store.record_subjects("op-1", [("GRAPH_MEMBER", _hash(1)), ("NODE_UUID", "node-1")])
    with sqlite3.connect(store.db_path) as conn:
        denied = {r[0] for r in conn.execute("SELECT subject_value FROM erased_subject_denylist")}
    assert _hash(1) not in denied
    assert "node-1" in denied


@pytest.mark.unit
def test_graph_member_is_not_suppressed(tmp_path):
    store = _store(tmp_path)
    _explicit_erasure(store, "op-1")
    store.record_subjects("op-1", [("GRAPH_MEMBER", _hash(1))])
    assert store.suppressed_subjects([("GRAPH_MEMBER", _hash(1))]) == set()
    assert not store.has_live_erasure(subject_type="GRAPH_MEMBER", subject_value=_hash(1))


@pytest.mark.unit
def test_mixed_batch_still_records_node_uuid_as_before(tmp_path):
    store = _store(tmp_path)
    inserted = store.record_subjects(
        "op-1", [("NODE_UUID", "node-1"), ("GRAPH_MEMBER", _hash(1)), ("NAMESPACE", "ns-1")]
    )
    assert inserted == 3
    node = store.fetch_subjects("op-1", subject_type="NODE_UUID")
    assert [r["purged_at"] for r in node] == [None]
    assert store.count_unpurged("op-1") == 2
    assert store.suppressed_subjects([("NODE_UUID", "node-1")]) == {("NODE_UUID", "node-1")}
