"""An unreadable subject inventory must not copy exception text onto the row.

``classify_prepared_row`` turns a ``fetch_subjects`` failure into a NEEDS_REVIEW row whose
``last_error`` is durable. Exception text can quote the content being erased, so only the
exception type name may be recorded; the type is logged with the op id instead.
"""

from __future__ import annotations

import sqlite3

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ErasureCoordinator

pytestmark = [pytest.mark.unit]

_SECRET = "SECRET-ERASED-CONTENT-9f3a"


class _FakeAdapter:
    """Minimal graph stand-in; the inventory failure happens before any graph work."""

    def node_exists(self, node_uuid: str) -> bool:
        return True

    def delete_memory(self, node_uuid: str) -> bool:
        return True


class _UnreadableSubjects(ErasureSubjectStore):
    """A subject store whose inventory read fails with text quoting erased content."""

    def fetch_subjects(self, op_id: str, **kwargs):
        raise RuntimeError(f"disk I/O error while reading inventory for {_SECRET}")


def _coordinator(tmp_path) -> ErasureCoordinator:
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    return ErasureCoordinator(
        graph_adapter=_FakeAdapter(),
        journal=GraphOperationsJournal(db_path=db),
        subjects=_UnreadableSubjects(db_path=db),
    )


def _row_values(db, op_id: str) -> list[str]:
    """Every column of the op's row, stringified, for a whole-row leak check."""
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()
    assert row is not None
    return [str(value) for value in tuple(row)]


def test_unreadable_inventory_records_only_the_exception_type(tmp_path):
    coord = _coordinator(tmp_path)
    db = tmp_path / "t.db"
    op_id = "unreadable-inventory"
    coord.journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json='{"targets":["n-1"]}',
        target_uuid="n-1",
        op_id=op_id,
    )

    outcome, diagnostics = coord.replay_prepared_row(
        {"op_id": op_id}, owner_token=oo.process_owner_token()
    )

    assert outcome == "DRIFTED"
    assert diagnostics["observed_error"] == "subject inventory unreadable: RuntimeError"
    with sqlite3.connect(db) as conn:
        state, last_error = conn.execute(
            "SELECT state, last_error FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()
    assert state == "NEEDS_REVIEW"
    assert last_error == "subject inventory unreadable: RuntimeError"
    assert "RuntimeError" in last_error
    assert _SECRET not in last_error
    assert all(_SECRET not in value for value in _row_values(db, op_id))
