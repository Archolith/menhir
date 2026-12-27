"""A reset remembers that it is a reset (ADR 0028 decision 5).

The mode of a namespace operation is fixed when its row is prepared, is read from the row afterwards,
and an operation of one mode never continues an unfinished one of the other. Rows of the rig of
``test_erasure_resend``: a real SQLite journal and an in-memory fence.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from menhir.core.backend_impl import RuntimeProvider
from menhir.core.backend_runtime_data_ops_delete import NamespaceDeleteMixin
from menhir.mcp.tools.ops.delete_namespace import DeleteNamespaceTool
from menhir.services.erasure_ended_mark import EraseRefusedError
from menhir.services.erasure_resend import (
    ERASE_NEEDS_OPERATOR,
    OTHER_ERASE_UNFINISHED,
)
from tests.test_backend_roundtrip import _build_fake_runtime_ctx, router
from tests.test_erasure_attempt_wiring import KEY, _fail
from tests.test_erasure_namespace_block import _Backend
from tests.test_erasure_resend import PURGE, _Rig as _ResendRig

# The rig's autouse reset of the pending ended marks.
from tests.test_erasure_resend import _no_pending_marks  # noqa: F401

pytestmark = [pytest.mark.unit]

MISSING = object()
UNREADABLE = [None, "", "RESET", 3, True, [], {}]


class _Rig(_ResendRig):
    def __init__(self, tmp_path) -> None:
        super().__init__(tmp_path)
        self.graph.count_namespace = lambda group_id, *, namespace=None: 1

    def modes(self) -> list[Any]:
        rows = self.sql("SELECT request_json FROM graph_operations ORDER BY rowid")
        return [json.loads(text).get("mode", MISSING) for (text,) in rows]

    def store_mode(self, value: Any) -> None:
        [(text,)] = self.sql("SELECT request_json FROM graph_operations")
        request = json.loads(text)
        request.pop("mode", None)
        if value is not MISSING:
            request["mode"] = value
        self.sql("UPDATE graph_operations SET request_json = ?", json.dumps(request))

    def crashed(self, stored: Any, *, state: str = "PREPARED", scope: str | None = None) -> str:
        """An unfinished row holding ``stored`` as its mode; returns its op id."""
        self.graph.hooks["before_delete"] = _fail
        with pytest.raises(RuntimeError, match="injected"):
            self.send(scope, reset=stored == "reset")
        self.graph.hooks.clear()
        self.graph.events.clear()
        self.store_mode(stored)
        self.sql("UPDATE graph_operations SET state = ?", state)
        return self.rows()[0][0]

    def assert_untouched(
        self, reason: str, *, reset: bool, scope: str | None = None
    ) -> None:
        before = (self.mark(), self.rows(), self.modes())
        out = self.send(scope, reset=reset)
        self.assert_refused(out, reason, self.rows()[0][0])
        assert (self.mark(), self.rows(), self.modes()) == before


@pytest.mark.parametrize("reset,mode", [(False, "erase"), (True, "reset")])
def test_a_new_operation_stores_its_mode(tmp_path, reset, mode):
    rig = _Rig(tmp_path)

    assert rig.send(reset=reset)["reason"] == "erased"

    assert rig.modes() == [mode]


@pytest.mark.parametrize(
    "stored,reset", [("erase", False), (MISSING, False), ("reset", True)],
    ids=["erase-erase", "missing-erase", "reset-reset"],
)
def test_the_same_mode_continues_the_unfinished_row(tmp_path, stored, reset):
    rig = _Rig(tmp_path)
    op_id = rig.crashed(stored)

    out = rig.send(reset=reset)

    assert (out["reason"], out["op_id"]) == ("erased", op_id)
    assert rig.rows() == [(op_id, "COMMITTED")]
    assert rig.modes() == [stored]  # the replay rewrites nothing
    assert "delete" in rig.graph.events


@pytest.mark.parametrize(
    "stored,reset", [("erase", True), (MISSING, True), ("reset", False)],
    ids=["erase-reset", "missing-reset", "reset-erase"],
)
def test_the_other_mode_is_refused_and_deletes_nothing(tmp_path, stored, reset):
    rig = _Rig(tmp_path)
    op_id = rig.crashed(stored)

    rig.assert_untouched(OTHER_ERASE_UNFINISHED, reset=reset)

    message = rig.send(reset=reset)["diagnostics"]["message"]
    assert op_id in message and "only one of the two is a reset" in message
    assert "This request deleted nothing." in message


@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("stored", [MISSING, "erase", "reset", "RESET"])
def test_a_row_under_review_needs_an_operator_whatever_the_mode(tmp_path, stored, reset):
    rig = _Rig(tmp_path)
    rig.crashed(stored, state="NEEDS_REVIEW")

    rig.assert_untouched(ERASE_NEEDS_OPERATOR, reset=reset)


@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("stored", UNREADABLE, ids=repr)
def test_an_unreadable_mode_needs_an_operator(tmp_path, stored, reset):
    rig = _Rig(tmp_path)
    rig.crashed(stored)

    rig.assert_untouched(ERASE_NEEDS_OPERATOR, reset=reset)


@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("state", ["PREPARED", "NEEDS_REVIEW"])
@pytest.mark.parametrize("stored", ["erase", "reset", "RESET"])
def test_another_scope_keeps_its_answer_and_precedence(tmp_path, stored, state, reset):
    rig = _Rig(tmp_path)
    rig.crashed(stored, state=state, scope="sub")

    rig.assert_untouched(OTHER_ERASE_UNFINISHED, reset=reset)


@pytest.mark.parametrize("stored", [MISSING, "erase", "reset"])
def test_the_retry_path_keeps_the_mode_of_the_row(tmp_path, stored):
    rig = _Rig(tmp_path)
    rig.crashed(stored)

    assert rig.outcome() == "REPLAYED"

    assert rig.row()["state"] == "COMMITTED"
    assert rig.modes() == [stored]
    assert "delete" in rig.graph.events


@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("stored", ["erase", "reset"])
def test_a_row_finished_by_now_gets_one_new_operation_in_the_requests_mode(
    tmp_path, monkeypatch, stored, reset
):
    rig = _Rig(tmp_path)
    op_id = rig.crashed(stored)
    finished_by_the_retry: list[str] = []
    # The retry job finishes the row between the conflict and the re-send's read of it.
    monkeypatch.setattr(
        "menhir.services.erasure_resend.flush_pending_ended_marks",
        lambda journal: finished_by_the_retry.append(rig.outcome()),
    )

    out = rig.send(reset=reset)
    assert finished_by_the_retry == ["REPLAYED"]

    assert out["reason"] == "erased" and out["op_id"] != op_id
    assert [state for _, state in rig.rows()] == ["COMMITTED", "COMMITTED"]
    assert rig.modes() == [stored, "reset" if reset else "erase"]


@pytest.mark.parametrize("reset,mode", [(False, "erase"), (True, "reset")])
def test_the_new_operation_after_a_recorded_step_keeps_the_mode(
    tmp_path, monkeypatch, reset, mode
):
    rig = _Rig(tmp_path)
    with monkeypatch.context() as patched:
        patched.setattr(PURGE, lambda *a, **k: _fail())
        with pytest.raises(RuntimeError, match="injected"):
            rig.send(reset=reset)

    assert rig.send(reset=reset)["reason"] == "erased"

    assert [state for _, state in rig.rows()] == ["COMMITTED", "COMMITTED"]
    assert rig.modes() == [mode, mode]


# ---------------------------------------------------------------- the callers


def test_reset_namespace_journals_a_reset(tmp_path):
    rig = _Rig(tmp_path)

    out = asyncio.run(_Backend(rig).reset_namespace(KEY))

    assert out["namespace"] == KEY
    assert rig.modes() == ["reset"]


def test_delete_namespace_journals_an_erase(tmp_path):
    rig = _Rig(tmp_path)

    asyncio.run(_Backend(rig).delete_namespace(KEY))

    assert rig.modes() == ["erase"]


def test_the_delete_namespace_tool_journals_an_erase(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    monkeypatch.setattr(DeleteNamespaceTool, "get_backend", lambda self: _Backend(rig))

    asyncio.run(DeleteNamespaceTool().execute(namespace=KEY))

    assert rig.modes() == ["erase"]


def test_reset_namespace_over_an_unfinished_erase_purges_no_turns(tmp_path):
    rig = _Rig(tmp_path)
    rig.crashed("erase")

    with pytest.raises(EraseRefusedError) as caught:
        asyncio.run(_Backend(rig).reset_namespace(KEY))

    assert caught.value.reason == OTHER_ERASE_UNFINISHED
    assert rig.graph.events == []


def _server(rig: _Rig, monkeypatch) -> httpx.AsyncClient:
    """The real routes and ``RuntimeProvider``, erasing through the rig."""
    app = FastAPI()
    app.include_router(router)
    app.state.runtime_ctx = _build_fake_runtime_ctx()
    app.state.runtime_ctx.built.graph_adapter = rig.graph
    monkeypatch.setattr(RuntimeProvider, "_erasure", lambda self: rig.coord)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


INVOKE = "/api/internal/backend/"


@pytest.mark.asyncio
async def test_the_delete_route_journals_an_erase(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)

    async with _server(rig, monkeypatch) as client:
        response = await client.delete(f"/api/namespace/{KEY}")

    assert response.status_code == 200, response.text
    assert rig.modes() == ["erase"]


@pytest.mark.asyncio
async def test_the_phase3_reset_route_journals_a_reset(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)

    async with _server(rig, monkeypatch) as client:
        response = await client.post("/api/phase3/reset", params={"namespace": KEY})

    assert response.status_code == 200, response.text
    assert rig.modes() == ["reset"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,mode", [("delete_namespace", "erase"), ("reset_namespace", "reset")]
)
async def test_dispatch_journals_the_mode_of_the_operation(
    tmp_path, monkeypatch, operation, mode
):
    rig = _Rig(tmp_path)

    async with _server(rig, monkeypatch) as client:
        response = await client.post(INVOKE + operation, json={"namespace": KEY})

    assert response.status_code == 200, response.text
    assert rig.modes() == [mode]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,extra",
    [
        ("_delete_namespace", {"reset": True}),
        ("delete_namespace", {"reset": True}),
        ("delete_namespace", {"mode": "reset"}),
    ],
)
async def test_dispatch_cannot_reach_the_reset_mode_of_a_delete(
    tmp_path, monkeypatch, operation, extra
):
    rig = _Rig(tmp_path)

    async with _server(rig, monkeypatch) as client:
        response = await client.post(INVOKE + operation, json={"namespace": KEY, **extra})

    assert response.status_code == 500
    assert rig.rows() == []
    assert rig.graph.events == []


def test_the_public_delete_takes_no_mode_argument():
    parameters = inspect.signature(NamespaceDeleteMixin.delete_namespace).parameters

    assert list(parameters) == ["self", "namespace", "max_nodes", "force", "dry_run"]
