"""#896: a NEEDS_REVIEW EXPLICIT_ERASURE row's last_error is not residue.

The erasure quarantine path stores only the residual-content census in ``last_error`` of a
NEEDS_REVIEW EXPLICIT_ERASURE row -- table.column keys and counts, never memory text. Counting
that row as residue would quarantine every later erase that shares one of its subjects, so
``graph_operations.last_error`` carries a ``residual_exempt`` predicate that
``count_residual_content`` applies and the purge does not.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import pytest

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.telemetry.erasure_inventory import CONTENT_COLUMNS
from menhir.infrastructure.telemetry.erasure_purge import (
    ErasureSubjects,
    count_residual_content,
)
from menhir.infrastructure.telemetry.helpers import connect_telemetry_db
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import RESIDUAL_CONTENT, ErasureCoordinator

pytestmark = [pytest.mark.unit]

_QUARANTINE_ERROR = "RESIDUAL_CONTENT: ['failure_events.error']"


def _id() -> str:
    return str(uuid.uuid4())


class _Adapter:
    """Minimal graph adapter: no twins, no evidence, no derived preview, one namespace member."""

    def __init__(self, members: list[str] | None = None) -> None:
        self._members = list(members or [])

    def episodic_twin_uuids(self, node_uuid):
        return []

    def delete_memory_detailed(self, node_uuid, **_kw):
        return {"touched": True}

    def delete_memory(self, node_uuid):
        return True

    def capture_namespace_uuids(self, group_id, namespace=None):
        return list(self._members)

    def live_node_uuids(self, uuids):
        return set()

    def namespace_reserved_episode_uuids(self, group_id, namespace=None):
        return []

    def delete_namespace(self, group_id, namespace=None):
        return 1


def _db(tmp_path) -> Path:
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    GraphOperationsJournal(db_path=db)._ensure_ready()
    ErasureSubjectStore(db_path=db)._ensure_ready()
    return db


def _quarantined_erasure_op(db: Path, node_uuid: str, error: str = _QUARANTINE_ERROR) -> str:
    """An EXPLICIT_ERASURE op for ``node_uuid`` left in NEEDS_REVIEW with ``error``."""
    op_id = uuid.uuid4().hex
    journal = GraphOperationsJournal(db_path=db)
    with connect_telemetry_db(db) as conn:
        journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps({"targets": [node_uuid]}),
            target_uuid=node_uuid,
            op_id=op_id,
            conn=conn,
        )
        ErasureSubjectStore(db_path=db).record_subjects(
            op_id, [("NODE_UUID", node_uuid)], conn=conn
        )
        conn.execute(
            "UPDATE graph_operations SET state = 'NEEDS_REVIEW', last_error = ? WHERE op_id = ?",
            (error, op_id),
        )
        conn.commit()
    return op_id


def _journal_row(db: Path, op_id: str) -> tuple[str, str | None]:
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT state, last_error FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()
    return str(row[0]), row[1]


def _count(db: Path, subjects: ErasureSubjects) -> dict[str, int]:
    with connect_telemetry_db(db) as conn:
        return count_residual_content(conn, subjects)


# ------------------------------------------------------------------ 1. the exemption


def test_needs_review_erasure_last_error_is_not_residue_for_a_later_erase(tmp_path):
    db = _db(tmp_path)
    node = _id()
    op_id = _quarantined_erasure_op(db, node)
    assert _journal_row(db, op_id) == ("NEEDS_REVIEW", _QUARANTINE_ERROR)

    # A later erase whose subjects include the quarantined op's node.
    later = _id()
    with connect_telemetry_db(db) as conn:
        ErasureSubjectStore(db_path=db).record_subjects(
            later, [("NODE_UUID", node)], conn=conn
        )
        conn.commit()
    residual = _count(db, ErasureSubjects(op_id=later))
    assert "graph_operations.last_error" not in residual, residual


def test_namespace_erase_containing_a_quarantined_node_finishes(tmp_path):
    db = _db(tmp_path)
    node = _id()
    op_id = _quarantined_erasure_op(db, node)
    coord = ErasureCoordinator(
        graph_adapter=_Adapter(members=[node]),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    reply = coord.erase_namespace("ns-1")
    assert reply.get("reason") != RESIDUAL_CONTENT, reply
    # The quarantined row is untouched: the exemption relaxes only the census.
    assert _journal_row(db, op_id) == ("NEEDS_REVIEW", _QUARANTINE_ERROR)


def test_the_exemption_is_declared_only_on_graph_operations_last_error():
    exempt = [(e.table, e.column) for e in CONTENT_COLUMNS if e.residual_exempt]
    assert exempt == [("graph_operations", "last_error")]


# ------------------------------------------------------------------ 2. PREPARED still counts


def test_prepared_erasure_row_with_last_error_still_counts(tmp_path):
    db = _db(tmp_path)
    node = _id()
    op_id = uuid.uuid4().hex
    journal = GraphOperationsJournal(db_path=db)
    with connect_telemetry_db(db) as conn:
        journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=json.dumps({"targets": [node]}),
            target_uuid=node,
            op_id=op_id,
            conn=conn,
        )
        ErasureSubjectStore(db_path=db).record_subjects(
            op_id, [("NODE_UUID", node)], conn=conn
        )
        conn.execute(
            "UPDATE graph_operations SET last_error = ? WHERE op_id = ?",
            ("RuntimeError: boom", op_id),
        )
        conn.commit()
    assert _journal_row(db, op_id)[0] == "PREPARED"
    residual = _count(db, ErasureSubjects(op_id=op_id))
    assert residual.get("graph_operations.last_error") == 1, residual


@pytest.mark.parametrize(
    ("error", "residue"),
    [("RuntimeError", False), ("My_Error2", False), ("a memory", True), ("KeyError: 'x'", True)],
)
def test_a_waiting_erase_is_exempt_only_with_a_bare_type_name(tmp_path, error, residue):
    """A failed memory erase must not quarantine a namespace erase that covers the same node."""
    db = _db(tmp_path)
    node = _id()
    waiting = _quarantined_erasure_op(db, node, error)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE graph_operations SET state = 'PREPARED' WHERE op_id = ?", (waiting,)
        )
    coord = ErasureCoordinator(
        graph_adapter=_Adapter(members=[node]),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )

    reply = coord.erase_namespace("ns-1")

    assert (reply.get("reason") == RESIDUAL_CONTENT) is residue, reply
    assert _journal_row(db, waiting) == ("PREPARED", error)


# ------------------------------------------------------------------ 3. other kinds still count


def test_needs_review_entity_delete_row_still_counts(tmp_path):
    db = _db(tmp_path)
    node = _id()
    op_id = uuid.uuid4().hex
    journal = GraphOperationsJournal(db_path=db)
    erasure_watermark = journal.read_erasure_watermark()
    with connect_telemetry_db(db) as conn:
        journal.prepare(
            operation_kind="ENTITY_DELETE",
            request_json=json.dumps({"targets": [node]}),
            target_uuid=node,
            before_snapshot_json=json.dumps({"nodes": {node: {"name": "secret"}}}),
            op_id=op_id,
            conn=conn,
            erasure_watermark=erasure_watermark,
        )
        ErasureSubjectStore(db_path=db).record_subjects(
            op_id, [("NODE_UUID", node)], conn=conn
        )
        conn.execute(
            "UPDATE graph_operations SET state = 'NEEDS_REVIEW', last_error = ? WHERE op_id = ?",
            ("RuntimeError: secret text", op_id),
        )
        conn.commit()
    residual = _count(db, ErasureSubjects(op_id=op_id))
    assert residual.get("graph_operations.last_error") == 1, residual
    assert residual.get("graph_operations.before_snapshot_json") == 1, residual
