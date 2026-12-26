"""The erase reply and saved result name the sources Menhir will never read claims from again."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from menhir.infrastructure.erasure_fence import ErasureFenceRepository, SealResult
from menhir.infrastructure.erasure_fence_attempts import ReleaseResult
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_result import (
    ErasureResult,
    decode_erasure_result,
    decode_stored_erasure_result,
    encode_erasure_result,
    read_erasure_result,
)


def test_saved_result_round_trips_blocked_sources_and_old_payload_loads():
    result = ErasureResult(
        base="erased", codes=(), reread_blocked_sources=("msg-a", "msg-b")
    )
    raw = encode_erasure_result(result, "tok")

    assert decode_erasure_result(raw) == result
    old = decode_stored_erasure_result(OLD_SAVED)
    assert old is not None and old.result.reread_blocked_sources == ()


def test_reading_and_amending_a_saved_result_keeps_blocked_sources(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": ["n"]}),
        target_uuid="n",
        op_id="op",
        owner_token="tok",
    )
    journal.mark_committed(
        "op",
        owner_token="tok",
        erasure_result=ErasureResult(base="erased", reread_blocked_sources=("msg-a",)),
    )

    row = journal.get("op")
    assert read_erasure_result(row)["reread_blocked_sources"] == ["msg-a"]
    assert journal.amend_erasure_result("op", add=["twin_missing"]) is True
    assert read_erasure_result(journal.get("op"))["reread_blocked_sources"] == ["msg-a"]
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.mcp.tools.ingest.delete_memories import DeleteMemoriesTool
from menhir.mcp.tools.ingest.delete_memory import DeleteMemoryTool, describe_erase
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.erasure_status import describe_erase_status
from menhir.services.saga_reconcile_outcomes import REPLAYED, SKIPPED
from menhir.services.saga_writer_outcomes import commit_or_settle
from tests.erasure_retry_claim import claim_for_retry
from tests.mcp.error_contract import text_of

pytestmark = [pytest.mark.unit]

NODE = "0b8f6a2e-4c1d-4e7a-9f3b-2d5c8e1a7b40"
IDS = [f"msg-{i:02d}" for i in range(1, 12)]
REASONS = ("erased", "graph_already_absent", "erased_incomplete")
#: A result stored before reread_blocked_sources existed: five keys only.
OLD_SAVED = '{"base":"erased","codes":[],"resumed":false,"token":"tok","v":1}'
_LEGACY_SEED_GUARDS = (
    "trg_cf165_mcp_missing_lineage",
    "trg_cf165_merge_infer_lineage",
    "trg_cf165_merge_drop_unowned",
    "trg_cf165_recall_reason_insert",
    "trg_cf165_recall_reason_update",
)


class _Backend:
    def __init__(self, outcome: dict) -> None:
        self.outcome = outcome
        self.erased: list[str] = []

    async def erase_memory(self, node_uuid: str, namespace: str | None = None) -> dict:
        self.erased.append(node_uuid)
        return self.outcome

    async def fetch_memory_by_uuid(self, node_uuid: str, namespace: str | None = None):
        return None


class _FoldAdapter:
    """A graph delete reporting blocked sources and erased sibling claim versions."""

    def __init__(self) -> None:
        self.siblings = ["sib-1", "sib-2"]

    def node_exists(self, node_uuid: str) -> bool:
        return True

    def delete_memory(self, node_uuid: str) -> bool:
        return True

    def delete_memory_detailed(self, node_uuid: str, **kwargs) -> dict:
        return {
            "touched": True,
            "reread_blocked_sources": ["msg-b", "msg-a", "msg-b"],
            "sibling_assertion_uuids": list(self.siblings),
        }


def _single(monkeypatch, outcome: dict) -> str:
    backend = _Backend(outcome)
    monkeypatch.setattr(DeleteMemoryTool, "get_backend", lambda self: backend)
    return text_of(asyncio.run(DeleteMemoryTool().execute(node_uuid=NODE)))


def _batch(monkeypatch, outcome: dict) -> str:
    backend = _Backend(outcome)
    monkeypatch.setattr(DeleteMemoriesTool, "get_backend", lambda self: backend)
    raw = asyncio.run(DeleteMemoriesTool().endpoint(node_uuids=[NODE], dry_run=False))
    return str(json.loads(raw)["results"][0]["message"])


def _expected(count: int) -> str:
    if count == 0:
        return ""
    listed = ", ".join(IDS[: min(count, 10)])
    more = count - 10
    suffix = f" and {more} more" if more > 0 else ""
    return (
        f" Menhir will not read claims from {count} source message(s) again. "
        "The message text is still stored; to remove it, erase the message as well: "
        f"{listed}{suffix}."
    )


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("count", [0, 1, 11], ids=["none", "one", "eleven"])
@pytest.mark.parametrize("run", [_single, _batch], ids=["single", "batch"])
def test_reply_names_blocked_sources(monkeypatch, run, count, reason):
    outcome = {"reason": reason, "derived": {"reread_blocked_sources": IDS[:count]}}

    reply = run(monkeypatch, outcome)

    expected = _expected(count)
    if expected:
        assert expected in reply
    else:
        assert "Menhir will not read claims" not in reply


def _coordinator(tmp_path, adapter) -> ErasureCoordinator:
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    coord = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    with sqlite3.connect(db) as conn:
        for trigger in _LEGACY_SEED_GUARDS:
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.commit()
    return coord


def _seed_revision(db, node_uuid: str, content: str) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO memory_revisions "
            "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES (?,?,?,?,?,?)",
            ("t", node_uuid, "content", content, content, "test"),
        )
        conn.commit()


def _stored_values(db, node_uuid: str) -> list[object]:
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?", (node_uuid,)
        ).fetchall()
    return [value for row in rows for value in row]


def test_fold_derived_dedups_blocked_sources_and_purges_sibling_rows(tmp_path):
    adapter = _FoldAdapter()
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    for sibling in adapter.siblings:
        _seed_revision(db, sibling, f"{sibling}-secret")
    _seed_revision(db, "unrelated", "kept")

    outcome = coord.erase_memory(NODE)

    assert outcome["derived"]["reread_blocked_sources"] == ["msg-b", "msg-a"]
    for sibling in adapter.siblings:
        assert "secret" not in "".join(str(v) for v in _stored_values(db, sibling))
    assert _stored_values(db, "unrelated") == ["kept", "kept"]


def test_saved_result_without_the_key_still_loads_and_replies(monkeypatch):
    stored = decode_stored_erasure_result(OLD_SAVED)

    assert stored is not None and stored.token == "tok"
    row = {
        "operation_kind": "EXPLICIT_ERASURE",
        "state": "COMMITTED",
        "resolved_by_token": "tok",
        "erasure_result": OLD_SAVED,
    }
    result = read_erasure_result(row)
    assert result == {"reason": "erased", "incomplete_reasons": [], "resumed": False}
    assert "reread_blocked_sources" not in result

    reply = _single(monkeypatch, {**result, "derived": {}})

    assert f"Memory {NODE} was already absent from the graph" in reply
    assert "Menhir will not read claims" not in reply
    assert "Menhir will not read claims" not in describe_erase(NODE, {"reason": "erased"})


class _ReplayFence(ErasureFenceRepository):
    """A released memory fence: the recorded graph step is not sealed or repeated."""

    __setattr__ = object.__setattr__

    def __init__(self) -> None:
        super().__init__(object())

    def seal_memory(self, op_id, targets, *, caller_namespace, attempt_id=None, owns=None):
        return SealResult(namespace_keys=[], sealed_epoch=1)

    def sealed_closure_uuids(self, op_id):
        return set()

    def sealed_namespace_keys(self, op_id):
        return set()

    def sealed_unfenced_inflight(self, op_id):
        return False

    def rederive_flagged_uuids(self, erased):
        return set()

    def lists_op(self, op_id):
        return False

    def read_purge_receipt_nodes(self, op_id):
        return []

    def record_memory_keys(self, attempt, uuids, caller_namespace):
        return 0

    def take_attempt_for_namespace_replay(self, op_id, attempt_id, owns):
        return 0

    def release_attempt(self, op_id, attempt_id):
        return ReleaseResult(released=["team"])


class _ReplayAdapter:
    """Only the cascade and the read-only blocked-source read, both recorded."""

    def __init__(self, fences: _ReplayFence) -> None:
        self.backend = SimpleNamespace(erasure_fence=lambda: fences)
        self.deleted: list[str] = []
        self.reads: list[tuple[str, str | None]] = []

    def delete_memory_detailed(self, node_uuid: str, **kwargs: object) -> dict[str, object]:
        self.deleted.append(node_uuid)
        return {"touched": True, "reread_blocked_sources": ["msg-a", "msg-b"]}

    def read_reread_blocked_sources(
        self, receipt_op: str, *, scope_namespace: str | None = None
    ) -> list[str]:
        self.reads.append((receipt_op, scope_namespace))
        return ["msg-a", "msg-b", "msg-a"]


def test_a_replayed_memory_erase_keeps_its_blocked_sources_without_repeating_delete(
    tmp_path, monkeypatch
):
    fences = _ReplayFence()
    adapter = _ReplayAdapter(fences)
    coord = _coordinator(tmp_path, adapter)

    def fail_purge(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected purge failure")

    with monkeypatch.context() as patched:
        patched.setattr(
            "menhir.services.erasure_coordinator.purge_content", fail_purge
        )
        with pytest.raises(RuntimeError, match="injected purge failure"):
            coord.erase_memory(NODE, caller_namespace="team")

    with sqlite3.connect(tmp_path / "t.db") as conn:
        [(op_id,)] = conn.execute("SELECT op_id FROM graph_operations").fetchall()
    claim_for_retry(coord.journal)
    row = coord.journal.get(op_id)
    assert row is not None

    outcome, _diag = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == REPLAYED
    assert adapter.deleted == [NODE]
    assert adapter.reads == [(op_id, "team")]
    saved = read_erasure_result(coord.journal.get(op_id))
    assert saved is not None
    assert saved["reread_blocked_sources"] == ["msg-a", "msg-b"]


def test_a_replay_after_the_purge_before_the_commit_keeps_its_blocked_sources(
    tmp_path, monkeypatch
):
    fences = _ReplayFence()
    adapter = _ReplayAdapter(fences)
    coord = _coordinator(tmp_path, adapter)

    def crash_before_commit(*args: object, after_graph_work: bool, **kwargs: object) -> str:
        if after_graph_work:
            raise RuntimeError("injected crash after the purge")
        return commit_or_settle(*args, after_graph_work=after_graph_work, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(
            "menhir.services.erasure_coordinator.commit_or_settle", crash_before_commit
        )
        with pytest.raises(RuntimeError, match="injected crash after the purge"):
            coord.erase_memory(NODE, caller_namespace="team")

    with sqlite3.connect(tmp_path / "t.db") as conn:
        [(op_id,)] = conn.execute("SELECT op_id FROM graph_operations").fetchall()
    claim_for_retry(coord.journal)
    row = coord.journal.get(op_id)
    assert row is not None
    assert not row["erasure_result"], "the crash left no committed result to preserve"

    outcome, _diag = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == SKIPPED
    assert adapter.deleted == [NODE]
    assert adapter.reads == [(op_id, "team")]
    saved = read_erasure_result(coord.journal.get(op_id))
    assert saved is not None
    assert saved["reread_blocked_sources"] == ["msg-a", "msg-b"]
    status = describe_erase_status(coord.journal.get(op_id), namespace="team")
    assert status is not None
    assert status["result"]["reread_blocked_sources"] == ["msg-a", "msg-b"]
