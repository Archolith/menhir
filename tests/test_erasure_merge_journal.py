"""Merge and undo journal rows against the erase inventory (ADR 0028 step 3), offline."""

from __future__ import annotations

import json
import sqlite3

import pytest

from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_watermark import (
    ErasedSubjectPrepareError,
    ErasureWatermark,
    snapshot_subject_uuids,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore

pytestmark = [pytest.mark.unit]

KINDS = ("ENTITY_MERGE", "ENTITY_UNMERGE", "LEGACY_ENTITY_UNMERGE")
SECRET = "the erased sentence"


@pytest.fixture
def journal(tmp_path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "journal.db")


@pytest.fixture
def subjects(journal) -> ErasureSubjectStore:
    return ErasureSubjectStore(journal.db_path)


def _prepare(journal, watermark, kind="ENTITY_MERGE", survivor="s", absorbed="a", snapshot=SECRET):
    return journal.prepare(
        operation_kind=kind,
        request_json=json.dumps({"survivor_uuid": survivor, "absorbed_uuid": absorbed}),
        target_key=f"{survivor}|{absorbed}",
        before_snapshot_json=snapshot,
        erasure_watermark=watermark,
    )


def _stored(journal) -> int:
    with sqlite3.connect(journal.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM graph_operations").fetchone()[0]


@pytest.mark.parametrize("kind", KINDS)
def test_merge_and_undo_prepare_require_a_watermark(journal, kind) -> None:
    with pytest.raises(ValueError, match="erasure_watermark"):
        _prepare(journal, None, kind=kind)


def test_the_watermark_is_empty_without_the_subject_table(journal) -> None:
    assert journal.read_erasure_watermark() == ErasureWatermark(0, frozenset())
    _prepare(journal, journal.read_erasure_watermark())
    assert _stored(journal) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_an_unfinished_erase_refuses_the_row(journal, subjects, kind) -> None:
    subjects.record_subjects("erase", [("NODE_UUID", "a")])
    with pytest.raises(ErasedSubjectPrepareError) as refused:
        _prepare(journal, journal.read_erasure_watermark(), kind=kind)
    assert str(refused.value) == "an erase covers this operation's items; PREPARE refused"
    assert _stored(journal) == 0


@pytest.mark.parametrize("record_before_watermark", [True, False])
def test_an_erase_that_finished_after_the_watermark_refuses_the_row(
    journal, subjects, record_before_watermark
) -> None:
    if record_before_watermark:
        subjects.record_subjects("erase", [("NODE_UUID", "a")])
    watermark = journal.read_erasure_watermark()
    subjects.record_subjects("erase", [("NODE_UUID", "a")])
    subjects.mark_purged("erase")
    with pytest.raises(ErasedSubjectPrepareError):
        _prepare(journal, watermark)
    assert _stored(journal) == 0


def test_an_old_finished_erase_and_an_unrelated_unfinished_one_do_not_refuse(
    journal, subjects
) -> None:
    subjects.record_subjects("old", [("NODE_UUID", "a"), ("DERIVED_UUID", "s")])
    subjects.mark_purged("old")
    subjects.record_subjects("running", [("NODE_UUID", "other")])
    watermark = journal.read_erasure_watermark()
    _prepare(journal, watermark)
    assert _stored(journal) == 1


@pytest.mark.parametrize(
    "subject_type", ["NODE_UUID", "DERIVED_UUID", "EPISODE_UUID", "FLAGGED_UUID"]
)
def test_every_node_subject_type_refuses(journal, subjects, subject_type) -> None:
    subjects.record_subjects("erase", [(subject_type, "a")])
    with pytest.raises(ErasedSubjectPrepareError):
        _prepare(journal, journal.read_erasure_watermark())


def test_a_caller_owned_connection_is_checked_too(journal, subjects) -> None:
    subjects.record_subjects("erase", [("NODE_UUID", "a")])
    watermark = journal.read_erasure_watermark()
    conn = sqlite3.connect(journal.db_path)
    try:
        with pytest.raises(ErasedSubjectPrepareError):
            journal.prepare(
                operation_kind="ENTITY_MERGE",
                request_json=json.dumps({"survivor_uuid": "s", "absorbed_uuid": "a"}),
                erasure_watermark=watermark,
                conn=conn,
            )
        conn.rollback()
    finally:
        conn.close()
    assert _stored(journal) == 0


def test_the_snapshot_check_covers_more_than_one_lookup_chunk(journal, subjects) -> None:
    subjects.record_subjects("erase", [("EPISODE_UUID", "ep-zzz")])
    episodes = [f"ep-{i:04d}" for i in range(1200)] + ["ep-zzz"]
    with pytest.raises(ErasedSubjectPrepareError):
        _prepare(
            journal,
            journal.read_erasure_watermark(),
            kind="LEGACY_ENTITY_UNMERGE",
            snapshot=json.dumps({"mentioned_by_episodes": episodes}),
        )


def test_relationship_facts_and_episodes_are_subjects_of_a_real_merge_snapshot() -> None:
    node = ms.encode_node(
        uuid="s",
        labels=["Entity"],
        properties={},
        relationships=[
            {
                "type": "RELATES_TO",
                "direction": "out",
                "properties": {"uuid": "fact-1", "episodes": ["ep-1"], "fact": SECRET},
                "peer_uuid": "peer-1",
                "peer_labels": ["Entity"],
            }
        ],
    )
    absorbed = ms.encode_node(uuid="a", labels=["Entity"], properties={}, relationships=[])
    snapshot = ms.dumps(ms.build_snapshot(survivor=node, absorbed=absorbed))
    assert snapshot_subject_uuids({}, snapshot) == {"s", "a", "peer-1", "fact-1", "ep-1"}


def test_the_legacy_audit_entry_names_its_subjects() -> None:
    entry = {
        "survivor_uuid": "s",
        "absorbed_uuid": "a",
        "relationships": [{"peer_uuid": "peer-1"}],
        "mentioned_by_episodes": ["ep-1"],
        "survivor_episodes_before": ["ep-2"],
        "retention_sources": ["r-1"],
        "survivor_retention_sources_before": ["r-2"],
    }
    assert snapshot_subject_uuids({}, json.dumps(entry)) == {
        "s", "a", "peer-1", "ep-1", "ep-2", "r-1", "r-2",
    }


def test_rows_indexed_before_the_wide_set_are_indexed_once_more(tmp_path) -> None:
    db = tmp_path / "old.db"
    GraphOperationsJournal(db_path=db)._ensure_ready()
    entry = json.dumps({"mentioned_by_episodes": ["ep-1"]})
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO graph_operations (op_id, operation_kind, request_json, "
            "before_snapshot_json, state, created_at, updated_at) VALUES "
            "('old', 'LEGACY_ENTITY_UNMERGE', '{}', ?, 'COMMITTED', 't', 't')",
            (entry,),
        )
        conn.execute("DROP TABLE graph_operation_subjects_backfill_wide")

    GraphOperationsJournal(db_path=db)._ensure_ready()

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT subject_uuid FROM graph_operation_subjects").fetchall() == [
            ("ep-1",)
        ]
        assert conn.execute(
            "SELECT COUNT(*) FROM graph_operation_subjects_backfill_wide"
        ).fetchone()[0] == 1


def _audit(store: McpTelemetryStore, watermark: ErasureWatermark | None) -> int:
    """Store one audit entry naming survivor, absorbed and episode; return the stored rows."""
    store.record_merge(
        survivor_uuid="s",
        absorbed_uuid="a",
        similarity=0.9,
        snapshot_json=json.dumps(
            {"properties": {"summary": SECRET}, "mentioned_by_episodes": ["episode"]}
        ),
        survivor_namespace="ns",
        absorbed_namespace="ns",
        erasure_watermark=watermark,
    )
    with sqlite3.connect(store.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM merge_audit").fetchone()[0]


@pytest.mark.parametrize("finished", [True, False])
@pytest.mark.parametrize("erased", ["a", "episode"])
def test_an_erase_during_the_merge_keeps_its_audit_entry_out(tmp_path, erased, finished) -> None:
    store = McpTelemetryStore(db_path=tmp_path / "telemetry.db")
    subjects = ErasureSubjectStore(store.db_path)
    watermark = store.read_erasure_watermark()
    subjects.record_subjects("erase", [("NODE_UUID", erased)])
    if finished:
        subjects.mark_purged("erase")

    assert _audit(store, watermark) == 0


def test_an_audit_entry_ignores_an_older_erase_only_with_a_watermark(tmp_path) -> None:
    store = McpTelemetryStore(db_path=tmp_path / "telemetry.db")
    subjects = ErasureSubjectStore(store.db_path)
    subjects.record_subjects("old", [("FLAGGED_UUID", "s")])
    subjects.mark_purged("old")

    assert _audit(store, None) == 0
    assert _audit(store, store.read_erasure_watermark()) == 1
