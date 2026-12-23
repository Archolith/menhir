"""A single-memory erase waits for an unfinished namespace erase; a refused erase is an error.

S10 and S11 of the plan (ADR 0028), on the rig of ``test_erasure_attempt_replay``: a real SQLite
journal, the real checked-delete guard and an in-memory fence.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

from menhir.api.routes_handlers import phase3_reset_impl
from menhir.api.server_support import register_exception_handlers
from menhir.core.backend_client import BackendClient
from menhir.core.backend_runtime_data_ops_admin import NamespaceMemoryAdminMixin
from menhir.core.backend_runtime_data_ops_delete import NamespaceDeleteMixin
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations_namespace_block import NamespaceEraseUnfinishedError
from menhir.mcp.tools.ingest.delete_memory import DeleteMemoryTool, erase_failure_code
from menhir.mcp.tools.ops.delete_namespace import DeleteNamespaceTool
from menhir.services import erasure_ended_mark
from menhir.services.erasure_coordinator import (
    DELETION_SUCCEEDED_REASONS,
    ERASURE_KIND,
    ErasureCoordinator,
)
from menhir.services.erasure_ended_mark import EraseRefusedError
from menhir.services.erasure_resend import (
    ERASE_IN_PROGRESS,
    ERASE_NEEDS_OPERATOR,
    NAMESPACE_ERASE_UNFINISHED,
    OTHER_ERASE_UNFINISHED,
)
from menhir.services.saga_reconcile_dispatcher import SagaReconcileDispatcher
from menhir.services.saga_reconcile_gate import ReconciliationGate
from menhir.services.saga_reconcile_outcomes import REPLAYED, WAITING
from menhir.services.scheduler_lease import SchedulerLeaseStore
from tests.mcp.error_contract import text_of
from tests.test_backend_roundtrip import _build_fake_runtime_ctx, router
from tests.test_erasure_attempt_replay import _ReplayRig
from tests.test_erasure_attempt_wiring import KEY

pytestmark = [pytest.mark.unit]

REMOTE = "instance-unset:otherhost:4242:0123456789abcdef0123456789abcdef"
NODE = "0b8f6a2e-4c1d-4e7a-9f3b-2d5c8e1a7b40"
REFUSAL_REASONS = [
    "prepare_failed", ERASE_IN_PROGRESS, ERASE_NEEDS_OPERATOR, OTHER_ERASE_UNFINISHED,
]


@pytest.fixture(autouse=True)
def _no_pending_marks():
    erasure_ended_mark._PENDING.clear()
    erasure_ended_mark._UNCOUNTED.clear()
    yield
    erasure_ended_mark._PENDING.clear()
    erasure_ended_mark._UNCOUNTED.clear()


class _Rig(_ReplayRig):
    """Several rows: the namespace erase and the memory erases around it."""

    def __init__(self, tmp_path) -> None:
        super().__init__(tmp_path)
        self.graph.erase_target_namespace_keys = lambda uuid: [KEY]
        self.graph.count_namespace = lambda group_id, *, namespace=None: 1
        real = self.graph.delete_memory_detailed
        # A scoped erase also passes its scope to the graph delete.
        self.graph.delete_memory_detailed = lambda *a, scope_namespace=None, **k: real(*a, **k)
        scrub = self.graph.scrub_merge_audit_for_episodes
        self.graph.scrub_merge_audit_for_episodes = (
            lambda *a, namespace=None, **k: scrub(*a, **k)
        )

    def state(self, op_id: str) -> str:
        [(state,)] = self.sql("SELECT state FROM graph_operations WHERE op_id = ?", op_id)
        return state

    def retries(self, op_id: str) -> int | None:
        [(count,)] = self.sql(
            "SELECT erasure_retry_count FROM graph_operations WHERE op_id = ?", op_id
        )
        return count

    def crashed(self, shape: str) -> str:
        """A first erase that fails before its delete; returns the new row's op id."""
        before = {op for (op,) in self.sql("SELECT op_id FROM graph_operations")}
        self.graph.hooks["before_delete"] = _fail
        with pytest.raises(RuntimeError, match="injected"):
            self.erase(shape)
        self.graph.hooks.clear()
        self.graph.events.clear()
        [op_id] = {op for (op,) in self.sql("SELECT op_id FROM graph_operations")} - before
        return op_id

    def abandon_all(self) -> None:
        self.sql(
            "UPDATE graph_operations SET owner_token = ?, "
            "owner_lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE state = 'PREPARED'",
            REMOTE,
        )
        for (op_id,) in self.sql("SELECT op_id FROM graph_operations WHERE state = 'PREPARED'"):
            assert self.coord.journal.attest_owner_death(
                op_id, attested_by="test", expected_owner_token=REMOTE
            )

    def recover(self):
        """One live startup pass."""
        gate = ReconciliationGate(lease_store=SchedulerLeaseStore(db_path=self.db))
        assert gate.acquire()
        dispatcher = SagaReconcileDispatcher(
            journal=self.coord.journal, handlers={ERASURE_KIND: self.coord}
        )
        try:
            return dispatcher.replay(gate=gate)
        finally:
            gate.release()


def _fail() -> None:
    raise RuntimeError("injected")


def _outcomes(run) -> dict[str, str]:
    return {entry["op_id"]: entry["outcome"] for entry in run.rows}


# ---------------------------------------------------------------- S10: the namespace erase first


@pytest.mark.parametrize("scope", [None, KEY])
def test_s10_a_memory_erase_during_an_unfinished_namespace_erase_is_refused(tmp_path, scope):
    rig = _Rig(tmp_path)
    op_id = rig.crashed("namespace")

    out = rig.coord.erase_memory("root", caller_namespace=scope)

    assert (out["reason"], out["op_id"]) == (NAMESPACE_ERASE_UNFINISHED, op_id)
    assert NAMESPACE_ERASE_UNFINISHED not in DELETION_SUCCEEDED_REASONS
    assert "injected" not in str(out)
    assert rig.graph.events == []
    assert rig.sql("SELECT op_id FROM graph_operations") == [(op_id,)]

    assert rig.coord.erase_namespace(KEY)["reason"] == "erased"
    assert rig.coord.erase_memory("root", caller_namespace=scope)["reason"] == "erased"


def test_a_recorded_namespace_step_no_longer_refuses(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    with monkeypatch.context() as patched:
        patched.setattr(
            "menhir.services.erasure_coordinator.purge_content", lambda *a, **k: _fail()
        )
        with pytest.raises(RuntimeError, match="injected"):
            rig.erase("namespace")

    rig.graph.events.clear()

    assert rig.coord.erase_memory("root")["reason"] != NAMESPACE_ERASE_UNFINISHED
    assert "delete" in rig.graph.events


@pytest.mark.parametrize(
    "change", ["erasure_graph_step = 'not json'", "state = 'NEEDS_REVIEW'"]
)
def test_a_damaged_record_or_a_row_under_review_still_refuses(tmp_path, change):
    rig = _Rig(tmp_path)
    rig.crashed("namespace")
    rig.sql(f"UPDATE graph_operations SET {change}")

    assert rig.coord.erase_memory("root")["reason"] == NAMESPACE_ERASE_UNFINISHED


def test_another_namespace_is_not_refused(tmp_path):
    rig = _Rig(tmp_path)
    rig.crashed("namespace")
    rig.graph.erase_target_namespace_keys = lambda uuid: ["elsewhere"]

    assert rig.coord.erase_memory("other")["reason"] != NAMESPACE_ERASE_UNFINISHED


def test_the_namespace_of_a_derived_deletion_counts(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crashed("namespace")
    rig.graph.erasure_derived_preview = lambda targets, twin_found: {
        "entities_delete": ["derived-1"]
    }
    rig.graph.erase_target_namespace_keys = (
        lambda uuid: [KEY] if uuid == "derived-1" else ["elsewhere"]
    )

    out = rig.coord.erase_memory("root")

    assert (out["reason"], out["op_id"]) == (NAMESPACE_ERASE_UNFINISHED, op_id)


def test_the_scope_of_the_unfinished_erase_counts_beside_its_group(tmp_path):
    rig = _Rig(tmp_path)
    rig.crashed("namespace")
    rig.sql(
        "UPDATE graph_operations SET "
        "request_json = json_set(request_json, '$.scoped_namespace', 'narrow')"
    )
    rig.graph.erase_target_namespace_keys = lambda uuid: ["narrow"]

    assert rig.coord.erase_memory("root")["reason"] == NAMESPACE_ERASE_UNFINISHED


def _in_thread_while_the_row_turns_unfinished(rig: _Rig, op_id: str, call) -> list[Any]:
    """Run ``call`` while another writer holds the lock and has not yet committed the erase."""
    rig.sql("UPDATE graph_operations SET state = 'COMMITTED' WHERE op_id = ?", op_id)
    result: list[Any] = []

    def run() -> None:
        try:
            result.append(call())
        except Exception as exc:  # noqa: BLE001
            result.append(exc)

    with closing(sqlite3.connect(rig.db)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE graph_operations SET state = 'PREPARED' WHERE op_id = ?", (op_id,))
        thread = threading.Thread(target=run)
        thread.start()
        thread.join(1.0)
        assert thread.is_alive()  # it waits for the lock
        writer.commit()
    thread.join(20)
    assert not thread.is_alive()
    return result


def test_the_check_runs_inside_the_prepare_transaction(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crashed("namespace")

    [out] = _in_thread_while_the_row_turns_unfinished(
        rig, op_id, lambda: rig.coord.erase_memory("root")
    )

    assert (out["reason"], out["op_id"]) == (NAMESPACE_ERASE_UNFINISHED, op_id)
    assert rig.graph.events == []


# ---------------------------------------------------------------- the memory erase first


def test_s10_a_memory_erase_waits_at_startup_for_a_later_namespace_erase(tmp_path):
    rig = _Rig(tmp_path)
    memory = rig.crashed("memory")
    namespace = rig.crashed("namespace")
    rig.abandon_all()
    before = rig.retries(memory)
    rig.graph.hooks["during_delete"] = _fail  # the namespace erase stays unfinished
    first = rig.recover()
    rig.graph.hooks.clear()

    assert _outcomes(first)[memory] == WAITING
    assert rig.state(memory) == "PREPARED"
    assert rig.retries(memory) == before

    rig.abandon_all()
    second = rig.recover()  # oldest first: the memory row waits once more
    assert _outcomes(second) == {memory: WAITING, namespace: REPLAYED}
    assert second.write_ready and not second.blocking_reasons

    third = rig.recover()
    assert _outcomes(third) == {memory: REPLAYED}
    assert rig.state(memory) == "COMMITTED"


@pytest.mark.parametrize("claim", ["ended", "abandoned"])
def test_both_claims_refuse_the_memory_row_and_change_nothing(tmp_path, claim):
    rig = _Rig(tmp_path)
    memory = rig.crashed("memory")
    namespace = rig.crashed("namespace")
    if claim == "abandoned":
        rig.abandon_all()
    owner = rig.coord.journal.get(memory)["owner_token"]
    journal, token = rig.coord.journal, oo.new_claim_token()

    with pytest.raises(NamespaceEraseUnfinishedError) as caught:
        if claim == "ended":
            journal.claim_ended_erasure(memory, owner_token=token, ignore_delay=True)
        else:
            journal.claim_abandoned_operation(memory, owner_token=token)

    assert caught.value.op_id == namespace
    assert journal.get(memory)["owner_token"] == owner
    assert rig.sql("SELECT 1 FROM graph_operation_claims WHERE claim_token = ?", token) == []


@pytest.mark.parametrize("claim", ["ended", "abandoned"])
def test_the_claim_check_runs_inside_the_claim_transaction(tmp_path, claim):
    rig = _Rig(tmp_path)
    memory = rig.crashed("memory")
    namespace = rig.crashed("namespace")
    if claim == "abandoned":
        rig.abandon_all()
    journal, token = rig.coord.journal, oo.new_claim_token()
    journal._ensure_ready()

    def take() -> bool:
        if claim == "ended":
            return journal.claim_ended_erasure(memory, owner_token=token, ignore_delay=True)
        return journal.claim_abandoned_operation(memory, owner_token=token)

    [out] = _in_thread_while_the_row_turns_unfinished(rig, namespace, take)

    assert isinstance(out, NamespaceEraseUnfinishedError)


@pytest.mark.parametrize(
    "keys,caller_namespace,waits",
    [([KEY], None, True), (["elsewhere"], None, False), ([], None, True),
     ([], "elsewhere", False), ([], KEY, True)],
)
def test_a_row_stored_without_keys_has_them_looked_up(tmp_path, keys, caller_namespace, waits):
    rig = _Rig(tmp_path)
    memory = rig.crashed("memory")
    rig.crashed("namespace")
    rig.sql(
        "UPDATE graph_operations SET request_json = json_set("
        "json_remove(request_json, '$.namespace_keys'), '$.caller_namespace', ?) WHERE op_id = ?",
        caller_namespace, memory,
    )
    rig.graph.erase_target_namespace_keys = lambda uuid: keys
    rig.abandon_all()
    rig.graph.hooks["during_delete"] = _fail

    outcome = _outcomes(rig.recover())[memory]

    assert (outcome == WAITING) is waits


def test_a_stored_empty_key_list_waits_for_nothing(tmp_path):
    rig = _Rig(tmp_path)
    rig.graph.erase_target_namespace_keys = lambda uuid: []
    memory = rig.crashed("memory")
    rig.crashed("namespace")

    assert rig.coord.journal.claim_ended_erasure(
        memory, owner_token=oo.new_claim_token(), ignore_delay=True
    )


# ---------------------------------------------------------------- the callers of a memory erase


class _Backend(NamespaceMemoryAdminMixin, NamespaceDeleteMixin):
    def __init__(self, rig: _Rig, adapter: Any = None) -> None:
        self.built = SimpleNamespace(graph_adapter=adapter or rig.graph)
        self.rig = rig

    def _erasure(self):
        return self.rig.coord

    async def _off_loop(self, call, *args: Any, **kwargs: Any):
        return await asyncio.to_thread(call, *args, **kwargs)

    async def _require_own_memory(self, node_uuid: str) -> None:
        return None


def test_delete_memory_raises_instead_of_answering_not_found(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crashed("namespace")

    with pytest.raises(EraseRefusedError) as caught:
        asyncio.run(_Backend(rig).delete_memory(NODE))

    assert (caught.value.reason, caught.value.op_id) == (NAMESPACE_ERASE_UNFINISHED, op_id)


def test_the_delete_memory_tool_says_it_did_not_run(monkeypatch):
    message = "Erase op-1 of this memory's namespace is unfinished. Try again later."
    outcome = {
        "reason": NAMESPACE_ERASE_UNFINISHED, "op_id": "op-1",
        "diagnostics": {"message": message},
    }

    class _Canned:
        async def erase_memory(self, node_uuid: str, namespace: str | None = None):
            return outcome

        async def fetch_memory_by_uuid(self, node_uuid: str, namespace: str | None = None):
            return None

    monkeypatch.setattr(DeleteMemoryTool, "get_backend", lambda self: _Canned())

    text = text_of(asyncio.run(DeleteMemoryTool().execute(node_uuid=NODE)))

    assert "did NOT run" in text and message in text
    assert erase_failure_code(outcome) == "erase_refused"


@pytest.mark.parametrize(
    "follow,cleared",
    [("erased", True), ("nothing_to_erase", False), ("erased_incomplete", False),
     ("prepare_failed", False), (NAMESPACE_ERASE_UNFINISHED, False)],
)
def test_the_late_twin_flag_is_cleared_only_after_a_successful_follow_up(
    tmp_path, monkeypatch, follow, cleared
):
    rig = _Rig(tmp_path)
    flags: list[str] = []
    rig.graph.erasure_compensation_pending = lambda uuid: True
    rig.graph.clear_erasure_compensation = flags.append
    monkeypatch.setattr(rig.coord, "erase_memory", lambda *a, **k: {"reason": follow})

    ErasureCoordinator.erase_memory(rig.coord, "root")

    assert (flags == ["root"]) is cleared


def test_a_refusal_leaves_a_pending_twin_flag_and_keeps_its_reason(tmp_path):
    rig = _Rig(tmp_path)
    rig.crashed("namespace")
    flags: list[str] = []
    rig.graph.erasure_compensation_pending = lambda uuid: True
    rig.graph.clear_erasure_compensation = flags.append

    out = rig.coord.erase_memory("root")

    assert out["reason"] == NAMESPACE_ERASE_UNFINISHED
    assert "late_twin_erased" not in out and flags == []


# ---------------------------------------------------------------- S11: no turn purge on a refusal


def _refused(rig: _Rig, reason: str, monkeypatch) -> str | None:
    """Arrange for a namespace erase of KEY to be refused with ``reason``; returns the op id."""
    if reason == "prepare_failed":
        def boom(*args: Any, **kwargs: Any) -> None:
            raise sqlite3.OperationalError("disk full SECRET-DETAIL")

        monkeypatch.setattr(ErasureSubjectStore, "record_subjects", boom)
        return None
    op_id = rig.crashed("namespace")
    if reason == ERASE_IN_PROGRESS:
        rig.sql(
            "UPDATE graph_operations SET erasure_attempt_ended_token = NULL, owner_token = ?",
            oo.new_claim_token(),
        )
    elif reason == ERASE_NEEDS_OPERATOR:
        rig.sql("UPDATE graph_operations SET state = 'NEEDS_REVIEW'")
    else:
        rig.sql(
            "UPDATE graph_operations SET "
            "request_json = json_set(request_json, '$.scoped_namespace', 'another')"
        )
    return op_id


def _refused_reset(rig: _Rig, reason: str, monkeypatch) -> str | None:
    """``_refused`` with a reset as the unfinished row: a reset continues only a reset."""
    op_id = _refused(rig, reason, monkeypatch)
    if op_id:
        rig.sql(
            "UPDATE graph_operations SET "
            "request_json = json_set(request_json, '$.mode', 'reset')"
        )
    return op_id


def _assert_refusal(error: EraseRefusedError, reason: str, op_id: str | None) -> None:
    assert (error.reason, error.op_id) == (reason, op_id)
    assert "SECRET-DETAIL" not in str(error) and "injected" not in str(error)
    assert op_id is None or op_id in str(error)


@pytest.mark.parametrize("reason", REFUSAL_REASONS)
def test_s11_reset_namespace_purges_no_turns_on_a_refusal(tmp_path, monkeypatch, reason):
    rig = _Rig(tmp_path)
    op_id = _refused_reset(rig, reason, monkeypatch)

    with pytest.raises(EraseRefusedError) as caught:
        asyncio.run(_Backend(rig).reset_namespace(KEY, force=True))

    _assert_refusal(caught.value, reason, op_id)
    assert "turns" not in rig.graph.events
    if reason == ERASE_NEEDS_OPERATOR:
        assert f"menhir saga complete-erasure {op_id}" in str(caught.value)


@pytest.mark.parametrize("reason", REFUSAL_REASONS)
def test_s11_phase3_reset_purges_no_turns_on_a_refusal(tmp_path, monkeypatch, reason):
    rig = _Rig(tmp_path)
    op_id = _refused_reset(rig, reason, monkeypatch)

    with pytest.raises(EraseRefusedError) as caught:
        asyncio.run(phase3_reset_impl(
            MagicMock(), KEY,
            require_tier=lambda tier: None,
            try_record_destructive_op_rest=lambda op: None,
            require_phase3_adapter=lambda request: (None, rig.graph),
            get_backend=lambda request: _Backend(rig),
        ))

    _assert_refusal(caught.value, reason, op_id)
    assert "turns" not in rig.graph.events


def test_the_delete_namespace_tool_reports_reason_and_op(monkeypatch):
    class _Refusing:
        async def delete_namespace(self, *args: Any, **kwargs: Any):
            raise EraseRefusedError("Send it again.", reason=ERASE_IN_PROGRESS, op_id="op-7")

    monkeypatch.setattr(DeleteNamespaceTool, "get_backend", lambda self: _Refusing())

    text = text_of(asyncio.run(DeleteNamespaceTool().execute(namespace="scratch")))

    assert "Send it again." in text
    assert ERASE_IN_PROGRESS in text and "op-7" in text


def _server() -> tuple[FastAPI, httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    app.state.runtime_ctx = _build_fake_runtime_ctx()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return app, httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.mark.asyncio
@pytest.mark.parametrize("op_id", ["op-7", None])
async def test_a_refusal_crosses_http_with_its_reason_and_op(monkeypatch, op_id):
    error = EraseRefusedError("Send it again.", reason=ERASE_IN_PROGRESS, op_id=op_id)
    monkeypatch.setattr(NamespaceDeleteMixin, "delete_namespace", AsyncMock(side_effect=error))
    _, client = _server()
    backend = BackendClient("http://testserver", client=client)

    with pytest.raises(EraseRefusedError) as caught:
        await backend.delete_namespace("scratch")

    assert (str(caught.value), caught.value.reason, caught.value.op_id) == (
        "Send it again.", ERASE_IN_PROGRESS, op_id,
    )
    named = await client.delete("/api/namespace/scratch")
    assert named.status_code == 409
    body = named.json()
    assert (body["code"], body["reason"], body["op_id"]) == (
        "erase_refused", ERASE_IN_PROGRESS, op_id,
    )
