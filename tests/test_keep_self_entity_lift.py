"""Local tests for GitHub #883 step E: lift the self-id block when an erase finishes."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from unittest.mock import Mock

import pytest

from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence import SealResult
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import erasure_coordinator, erasure_self_release
from menhir.services.erasure_coordinator import ERASED, RESIDUAL_CONTENT
from tests.test_erasure_coordinator import FakeAdapter, _coordinator
from tests.test_keep_self_entity import SEAL_EPOCH
from tests.test_keep_self_entity import FakeAdapter as NamespaceFakeAdapter

pytestmark = [pytest.mark.unit]

DEFAULT = "default"
SELF_ID = self_uuid_for_namespace(DEFAULT)


def _fenced_adapter() -> FakeAdapter:
    adapter = FakeAdapter()
    adapter.backend = Mock()
    fence = adapter.backend.erasure_fence.return_value
    fence.sealed_closure_uuids.return_value = set()
    fence.rederive_flagged_uuids.return_value = set()
    fence.seal_memory.return_value = SealResult(sealed_epoch=SEAL_EPOCH)
    return adapter


def _denylisted(db, subject_value: str) -> bool:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT 1 FROM erased_subject_denylist WHERE subject_value = ?",
            (subject_value,),
        ).fetchone() is not None


def _release_epoch(db, subject_value: str) -> int | None:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT epoch FROM erased_subject_release WHERE subject_value = ?",
            (subject_value,),
        ).fetchone()
    return None if row is None else int(row[0])


def test_replayed_legacy_prepared_erase_lifts_the_self_block(tmp_path):
    """Counterexample 3: an old row recorded the self id as DERIVED_UUID and fenced it."""
    adapter = _fenced_adapter()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    op_id = "legacy-self"
    request = json.dumps(
        {"targets": ["n-1"], "fence_uuids": [SELF_ID], "namespace": ""}
    )
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=request,
            target_uuid="n-1",
            op_id=op_id,
            conn=conn,
        )
        coord.subjects.record_subjects(
            op_id,
            [("NODE_UUID", "n-1"), ("DERIVED_UUID", SELF_ID)],
            conn=conn,
        )
    assert _denylisted(db, SELF_ID)

    outcome, _ = coord.replay_prepared_row(
        {"op_id": op_id}, owner_token=oo.process_owner_token()
    )

    assert outcome == "REPLAYED"
    assert adapter.deleted_nodes == ["n-1"]
    assert not _denylisted(db, SELF_ID)
    assert _release_epoch(db, SELF_ID) == SEAL_EPOCH


def test_non_self_deleted_entity_stays_in_the_denylist(tmp_path):
    """Counterexample 6: releasing self ids never releases another erased entity."""
    adapter = NamespaceFakeAdapter(
        members=[SELF_ID, "ordinary-entity"], namespace=DEFAULT
    )
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"

    out = coord.erase_namespace(DEFAULT)

    assert out["reason"] == ERASED
    assert _denylisted(db, "ordinary-entity")
    assert not _denylisted(db, SELF_ID)


def test_flagged_self_id_is_released_at_the_seal_epoch(tmp_path):
    adapter = _fenced_adapter()
    adapter.delete_memory_detailed = Mock(
        return_value={
            "touched": True,
            "derived_entities_flagged_uuids": [SELF_ID],
        }
    )
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"

    out = coord.erase_memory("n-flag", caller_namespace=DEFAULT)

    assert out["reason"] == ERASED
    recorded = {
        (row["subject_type"], row["subject_value"])
        for row in coord.subjects.fetch_subjects(out["op_id"])
        if row["subject_value"] == SELF_ID
    }
    assert recorded == {("FLAGGED_UUID", SELF_ID)}
    assert _release_epoch(db, SELF_ID) == SEAL_EPOCH
    store = McpTelemetryStore(db_path=db)
    assert not store.record_memory_revision_unless_erased(
        node_uuid=SELF_ID,
        field="content",
        old_value="early",
        new_value="early",
        changed_by="ingest",
        read_epoch=SEAL_EPOCH - 1,
    )
    assert store.record_memory_revision_unless_erased(
        node_uuid=SELF_ID,
        field="content",
        old_value="a",
        new_value="b",
        changed_by="ingest",
        read_epoch=SEAL_EPOCH,
    ) is True
    with contextlib.closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
            (SELF_ID,),
        ).fetchall()
    assert rows == [("a", "b")]


def test_leftover_content_does_not_mark_purged_or_lift_the_block(tmp_path, monkeypatch):
    """Counterexample 7(a): residual content keeps both the subject and its denylist row."""
    adapter = _fenced_adapter()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    monkeypatch.setattr(
        erasure_coordinator,
        "count_residual_content",
        lambda *a, **k: {"mcp_events.error": 1},
    )

    out = coord.erase_memory(SELF_ID, caller_namespace=DEFAULT)

    assert out["reason"] == RESIDUAL_CONTENT
    assert _denylisted(db, SELF_ID)
    assert _release_epoch(db, SELF_ID) is None
    assert coord.subjects.count_unpurged(out["op_id"]) > 0


def test_failure_after_release_before_commit_rolls_back_both(tmp_path, monkeypatch):
    """Counterexample 7(b): a rollback restores the denylist row and unpurged subjects."""
    adapter = _fenced_adapter()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    real_release = erasure_self_release.release_self_subjects_for_op
    seen: list[str] = []

    def release_then_fail(conn, *, op_id, **kwargs):
        seen.append(op_id)
        real_release(conn, op_id=op_id, **kwargs)
        raise RuntimeError("commit lost")

    monkeypatch.setattr(
        erasure_coordinator, "release_self_subjects_for_op", release_then_fail
    )

    with pytest.raises(RuntimeError, match="commit lost"):
        coord.erase_memory(SELF_ID, caller_namespace=DEFAULT)

    assert seen
    op_id = seen[0]
    assert _denylisted(db, SELF_ID)
    assert _release_epoch(db, SELF_ID) is None
    assert ErasureSubjectStore(db_path=db).count_unpurged(op_id) > 0
