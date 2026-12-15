"""Read suppression before and after a durable erasure."""
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from menhir.infrastructure import erasure_fence as fence
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore, suppressed_node_uuids
from menhir.infrastructure.telemetry import connect_telemetry_db


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("caller", ["", "tenant"])
def test_foreign_seal_stops_before_lock_or_write(monkeypatch, native, caller):
    repo = MagicMock()
    monkeypatch.setattr(fence, "_is_falkor", lambda _: native)
    repo.execute_write.side_effect = lambda work: work(repo)
    repo.execute.return_value = [{"uuid": "n", "key": "foreign"}]
    with pytest.raises(PermissionError, match="outside"):
        fence.seal_memory(repo, "op", ["n"], caller_namespace=caller)
    repo.execute.assert_called_once_with(fence._TARGET_KEYS_CYPHER, {"targets": ["n"]})
    repo.fence_locks.hold.assert_not_called()


def test_only_explicit_closure_remains_denied_after_purge(tmp_path: Path):
    db = tmp_path / "store.db"
    store = ErasureSubjectStore(db)
    assert suppressed_node_uuids(db, ["n"]) == frozenset()
    with connect_telemetry_db(db) as conn:
        conn.execute("CREATE TABLE graph_operations(op_id TEXT, operation_kind TEXT)")
        conn.execute("INSERT INTO graph_operations VALUES ('erase','EXPLICIT_ERASURE'), ('other','REPAIR')")
        conn.commit()
    rows = [
        ("NODE_UUID", "n"), ("EPISODE_UUID", "e"), ("DERIVED_UUID", "d"),
        ("FLAGGED_UUID", "f"), ("CONTEXT_HOLDER_UUID", "h"),
        ("SESSION_ID", "s"), ("NAMESPACE", "ns"),
    ]
    assert store.record_subjects("erase", rows) == len(rows)
    assert store.record_subjects("erase", rows) == 0
    store.record_subjects("other", [("NODE_UUID", "temporary")])
    candidates = ["n", *map(str, range(1100)), "e", "d", "f", "h", "s", "ns", "temporary"]
    assert suppressed_node_uuids(db, candidates) == {"n", "e", "d", "f", "temporary"}
    store.mark_purged("erase")
    store.mark_purged("other")
    assert suppressed_node_uuids(db, candidates) == {"n", "e", "d"}
    with connect_telemetry_db(db) as conn:
        denied = conn.execute("SELECT subject_value, op_id FROM erased_subject_denylist")
        assert {tuple(row) for row in denied} == {(value, "erase") for value in ("n", "e", "d")}


def test_broken_inventory_suppresses_every_candidate(tmp_path: Path):
    db = tmp_path / "broken.db"
    with connect_telemetry_db(db) as conn:
        conn.execute("CREATE TABLE erasure_subjects(wrong_column TEXT)")
    assert suppressed_node_uuids(db, ["a", "b", "a", None, ""]) == {"a", "b"}
