"""Erasure gaps that must survive a crash: twin_missing, unfenced in-flight work and a receipt's
unknown-provenance count.

Real journal and subject store under ``tmp_path``, driven through the in-memory fence and guard
fakes of ``tests.test_erasure_attempt_wiring``.
"""

from __future__ import annotations

import pytest

from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_graph_step import parse_graph_step_record
from tests.erasure_retry_claim import claim_for_retry
from tests.test_erasure_attempt_wiring import _Rig

pytestmark = [pytest.mark.unit]


def _crash_before_record(monkeypatch, rig: _Rig) -> str:
    """Run a memory erase that dies after the delete, before its graph-step record lands."""

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected: before record")

    with monkeypatch.context() as patched:
        patched.setattr(GraphOperationsJournal, "record_graph_step_finished", fail)
        with pytest.raises(RuntimeError, match="before record"):
            rig.erase("memory")
    return str(rig.row()["op_id"])


def _replay(rig: _Rig, report: dict | None = None):
    claim_for_retry(rig.coord.journal)
    row = rig.row()
    return rig.coord.replay_prepared_row(
        row, owner_token=row["owner_token"], report=report
    )


def _recorded_reasons(rig: _Rig, op_id: str) -> list[str]:
    return list(parse_graph_step_record(rig.row()["erasure_graph_step"])["incomplete_reasons"])


def test_twin_missing_survives_a_crash_after_the_delete(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    rig.graph.erasure_derived_preview = lambda targets, twin_found=False: {"twin_missing": True}
    op_id = _crash_before_record(monkeypatch, rig)

    outcome, diag = _replay(rig)

    assert outcome == "REPLAYED"
    assert "twin_missing" in diag["incomplete_reasons"]
    assert "twin_missing" in _recorded_reasons(rig, op_id)


def test_unfenced_inflight_seen_at_seal_survives_a_crash_after_the_delete(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    rig.fences.sealed_unfenced_inflight = lambda op_id: True
    op_id = _crash_before_record(monkeypatch, rig)

    outcome, diag = _replay(rig)

    assert outcome == "REPLAYED"
    assert "unfenced_inflight" in diag["incomplete_reasons"]
    assert diag["incomplete_reasons"].count("unfenced_inflight") == 1
    assert "unfenced_inflight" in _recorded_reasons(rig, op_id)


def test_unknown_receipt_count_is_recorded_once_and_cleared_after_the_record(
    tmp_path, monkeypatch
):
    rig = _Rig(tmp_path)
    rig.fences.receipts = [("root", [], [], 2)]
    op_id = _crash_before_record(monkeypatch, rig)

    # The seal-time checkpoint kept the unknown-only node for the read after the delete, and the
    # crash came before that count was durable: nothing was cleared yet.
    assert rig.fences.work_statements() == []

    report: dict = {}
    outcome, diag = _replay(rig, report)

    assert outcome == "REPLAYED"
    assert report["derived"]["unknown_provenance"] == 2
    assert "unknown_provenance" in diag["incomplete_reasons"]
    assert "unknown_provenance" in _recorded_reasons(rig, op_id)
    # Cleared once, after the replay's record was durable.
    [statement] = [s for s in rig.fences.work_statements() if "ErasurePurgeReceipt" in s]
    assert statement.endswith("DELETE r")
