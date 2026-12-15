"""Erasure inventory and read veto integration checks."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from menhir.infrastructure import erasure_subjects as subjects
from menhir.services.erasure_veto import ErasureVeto

pytestmark = pytest.mark.unit


def test_explicit_closure_survives_purge_but_flagged_and_namespace_do_not(tmp_path):
    store = subjects.ErasureSubjectStore(tmp_path / "db")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("CREATE TABLE graph_operations (op_id TEXT, operation_kind TEXT)")
        conn.execute("INSERT INTO graph_operations VALUES ('op', 'EXPLICIT_ERASURE')")
    store.record_subjects("op", [
        ("EPISODE_UUID", " e "), ("DERIVED_UUID", "d"), ("FLAGGED_UUID", "f"),
        ("NAMESPACE", "default"), ("CONTEXT_HOLDER_UUID", "c"),
    ])
    veto = ErasureVeto(store, cache_enabled=False)
    assert veto.is_suppressed(namespace="")
    assert not veto.is_suppressed(namespace=None)
    assert subjects.suppressed_node_uuids(store.db_path, "edfc") == {"e", "d", "f"}
    rows = [{"uuid": value} for value in "edfc"]
    assert veto.filter_rows(rows) == rows[3:]
    store.mark_purged("op")
    assert veto.filter_rows(rows) == rows[2:]
    assert store.has_live_erasure(subject_type="EPISODE_UUID", subject_value="e")
    assert not veto.is_suppressed(namespace="e")
    assert not veto.is_suppressed(namespace="")


def test_page_uses_one_connection_and_reads_create_no_tables(tmp_path):
    store = subjects.ErasureSubjectStore(tmp_path / "db")
    assert store.fetch_subjects("op") == []
    assert store.count_unpurged("op") == 0
    rows = [{"uuid": str(i)} for i in range(505)]
    with patch.object(subjects, "connect_telemetry_db", wraps=subjects.connect_telemetry_db) as db:
        assert ErasureVeto(store).filter_rows(rows) == rows
        assert db.call_count == 1
    with sqlite3.connect(store.db_path) as conn:
        assert not conn.execute("SELECT name FROM sqlite_master").fetchall()


def test_broken_journal_does_not_silently_omit_denylist(tmp_path):
    store = subjects.ErasureSubjectStore(tmp_path / "db")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("CREATE TABLE graph_operations (op_id TEXT)")
    with pytest.raises(sqlite3.OperationalError):
        store.record_subjects("op", [("NODE_UUID", "n")])
    assert store.fetch_subjects("op") == []


def test_concurrent_cache_misses_share_one_lookup(tmp_path):
    store = subjects.ErasureSubjectStore(tmp_path / "db")
    store.record_subjects("op", [("NODE_UUID", "n")])
    veto = ErasureVeto(store)
    with patch.object(subjects, "connect_telemetry_db", wraps=subjects.connect_telemetry_db) as db:
        with ThreadPoolExecutor(max_workers=6) as pool:
            assert all(pool.map(lambda _: veto.is_suppressed(node_uuid="n"), range(20)))
        assert db.call_count == 1
