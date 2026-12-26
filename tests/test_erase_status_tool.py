"""erase_status: read-only backend method and MCP tool over a real journal."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from menhir.api.routes_handlers import backend_invoke_impl
from menhir.api.routes_support import (
    _BACKEND_METHODS,
    _OP_TIER_OPERATOR,
    _require_tier,
    _required_tier_for_operation,
)
from menhir.config import MemorySettings
from menhir.core.backend_client import BackendClient
from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin
from menhir.core.request_context import (
    bind_request_session,
    bind_request_tier,
    reset_request_session,
    reset_request_tier,
)
from menhir.domain.session import new_session
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_result import ErasureResult
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.graph_operations_namespace_block import NAMESPACE_KEY_PREFIX
from menhir.mcp.contracts import (
    ToolScope,
    assert_tool_scopes_declared,
    validate_tool_metadata,
)
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tool_profiles import (
    CURATE,
    TOOL_PROFILE,
    production_tool_tiers,
    resolve,
)
from menhir.mcp.tools import ALL_TOOLS
from menhir.mcp.tools.ops import OPS_TOOLS
from menhir.mcp.tools.ops.erase_status import EraseStatusTool
from menhir.services import saga_operator
from menhir.tiers import tier_allows
from tests.mcp.error_contract import error_of, text_of

pytestmark = pytest.mark.unit

CLIENT = "pinned-client"
OWNER = "owner-token"
CANARY = "CANARY-SECRET-9a3f"


class _Runtime(RuntimeProviderDataOpsMixin):
    """The real runtime mixin reading through a cached erasure coordinator's journal."""

    def __init__(self, journal: Any) -> None:
        self.built = SimpleNamespace(graph_adapter=object())
        self._erasure_coordinator = SimpleNamespace(journal=journal)

    async def _off_loop(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

@pytest.fixture
def journal(tmp_path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


def _runtime(journal: Any) -> _Runtime:
    return _Runtime(journal)


def _prepare_memory_erase(
    journal: GraphOperationsJournal,
    op_id: str,
    *,
    caller_namespace: str | None = "team-a",
    target: str | None = None,
    owner_token: str = OWNER,
    extra: dict[str, Any] | None = None,
) -> str:
    target_uuid = target or f"{op_id}-target"
    request: dict[str, Any] = {"targets": [target_uuid]}
    if caller_namespace is not None:
        request["caller_namespace"] = caller_namespace
    if extra:
        request.update(extra)
    return journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps(request),
        target_uuid=target_uuid,
        op_id=op_id,
        owner_token=owner_token,
    )


def _prepare_namespace_erase(
    journal: GraphOperationsJournal,
    op_id: str,
    namespace: str,
    *,
    target_uuid: str | None = None,
    owner_token: str = OWNER,
) -> str:
    return journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"namespace": namespace}),
        target_key=f"{NAMESPACE_KEY_PREFIX}{namespace}",
        target_uuid=target_uuid,
        op_id=op_id,
        owner_token=owner_token,
    )


def _prepare_merge(
    journal: GraphOperationsJournal,
    op_id: str,
    pair: tuple[str, str] = ("survivor", "absorbed"),
) -> str:
    survivor, absorbed = pair
    return journal.prepare(
        operation_kind="ENTITY_MERGE",
        request_json=json.dumps({"survivor_uuid": survivor, "absorbed_uuid": absorbed}),
        target_key=f"pair|{survivor}|{absorbed}",
        op_id=op_id,
        owner_token=OWNER,
        erasure_watermark=journal.read_erasure_watermark(),
    )


def _damage_bytes(journal: GraphOperationsJournal, op_id: str, column: str) -> None:
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            f"UPDATE graph_operations SET {column} = CAST(X'FF41' AS TEXT) WHERE op_id = ?",
            (op_id,),
        )
        conn.commit()


def _row_snapshot(journal: GraphOperationsJournal, op_id: str) -> list[tuple[Any, ...]]:
    with sqlite3.connect(journal.db_path) as conn:
        conn.text_factory = bytes
        return conn.execute(
            "SELECT * FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchall()


def _run_tool(runtime: Any, **kwargs: Any) -> Any:
    tool = EraseStatusTool()
    tool.get_backend = lambda: runtime  # type: ignore[method-assign]
    return asyncio.run(tool.execute(**kwargs))


def _tool_endpoint_refusal(runtime: Any, **kwargs: Any) -> McpToolRefusal:
    tool = EraseStatusTool()
    tool.get_backend = lambda: runtime  # type: ignore[method-assign]
    with pytest.raises(McpToolRefusal) as caught:
        asyncio.run(tool.endpoint(**kwargs))
    return caught.value


async def _dispatch(
    backend: Any,
    operation: str,
    body: dict[str, Any],
    *,
    recorded: list[str] | None = None,
) -> Any:
    return await backend_invoke_impl(
        object(),
        operation,
        body,
        backend_methods=_BACKEND_METHODS,
        required_tier_for_operation=_required_tier_for_operation,
        require_tier=_require_tier,
        try_record_destructive_op_rest=(recorded if recorded is not None else []).append,
        resolve_caller_session=lambda _req: SimpleNamespace(session_id="s"),
        get_backend=lambda _req: backend,
        drain_background_errors=lambda _sid: [],
        logger=logging.getLogger("menhir.test.erase_status"),
    )


@contextmanager
def _pin(monkeypatch, namespace: str):
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", f"{CLIENT}={namespace}")
    monkeypatch.setenv("MENHIR_CLIENT_TOOLS", "")
    session = new_session(
        user_id="u", session_id="s", client_id=CLIENT, client_name=CLIENT
    )
    token = bind_request_session(session)
    try:
        yield
    finally:
        reset_request_session(token)


@pytest.fixture
def pin(monkeypatch):
    def _bind(namespace: str):
        return _pin(monkeypatch, namespace)

    return _bind


@pytest.mark.asyncio
async def test_under_a_pin_every_invisible_id_gives_the_same_refusal(journal, pin) -> None:
    with pin("team-a"):
        _prepare_memory_erase(journal, "op-mine", caller_namespace="team-a", target="m-mine")
        _prepare_memory_erase(journal, "op-theirs", caller_namespace="team-b", target="m-theirs")
        _prepare_merge(journal, "op-merge")
        _prepare_memory_erase(
            journal, "op-damaged", caller_namespace="team-a", target="m-damaged"
        )
        with sqlite3.connect(journal.db_path) as conn:
            conn.execute(
                "UPDATE graph_operations SET request_json = '{not json' WHERE op_id = ?",
                ("op-damaged",),
            )
            conn.commit()
        _prepare_merge(journal, "op-merge-bytes", pair=("s2", "a2"))
        _damage_bytes(journal, "op-merge-bytes", "request_json")
        _prepare_memory_erase(
            journal, "op-theirs-bytes", caller_namespace="team-b", target="m-theirs-bytes"
        )
        _damage_bytes(journal, "op-theirs-bytes", "last_error")
        runtime = _runtime(journal)
        tool = EraseStatusTool()
        tool.get_backend = lambda: runtime  # type: ignore[method-assign]

        replies = []
        for op_id in [
            "op-missing",
            "op-merge",
            "op-theirs",
            "op-damaged",
            "op-merge-bytes",
            "op-theirs-bytes",
            "x" * 201,
        ]:
            result = await tool.execute(op_id=op_id)
            error_of(result, code="not_found", tool="erase_status")
            replies.append((result.structuredContent, text_of(result)))
        assert all(reply == replies[0] for reply in replies)

        found = await tool.execute(op_id="op-mine")
        payload = json.loads(text_of(found))
        assert payload["found"] is True
        assert payload["erase"]["op_id"] == "op-mine"


@pytest.mark.asyncio
async def test_pin_beats_a_different_namespace_argument(journal, pin) -> None:
    _prepare_memory_erase(journal, "op-mine", caller_namespace="team-a", target="m-mine")
    _prepare_memory_erase(journal, "op-theirs", caller_namespace="team-b", target="m-theirs")
    runtime = _runtime(journal)

    with pin("team-a"):
        assert (await runtime.erase_status("op-mine", namespace="team-b"))["found"] is True
        assert await runtime.erase_status("op-theirs", namespace="team-b") == {"found": False}
        via_rpc = await _dispatch(
            runtime, "erase_status", {"op_id": "op-mine", "namespace": "team-b"}
        )
        assert via_rpc["found"] is True
        via_rpc = await _dispatch(
            runtime, "erase_status", {"op_id": "op-theirs", "namespace": "team-b"}
        )
        assert via_rpc == {"found": False}


def test_unpinned_empty_or_blank_namespace_means_any_namespace(journal) -> None:
    _prepare_memory_erase(journal, "op-a", caller_namespace="team-a", target="m-a")
    runtime = _runtime(journal)

    for namespace in ("", "  "):
        assert asyncio.run(runtime.erase_status("op-a", namespace=namespace))["found"] is True
        out = _run_tool(runtime, op_id="op-a", namespace=namespace)
        assert json.loads(out)["found"] is True

    assert asyncio.run(runtime.erase_status("op-a", namespace="team-b")) == {"found": False}
    out = _run_tool(runtime, op_id="op-a", namespace="team-b")
    error_of(out, code="not_found", tool="erase_status")

    tool = EraseStatusTool()
    tool.get_backend = lambda: runtime  # type: ignore[method-assign]
    payload = json.loads(asyncio.run(tool.endpoint(op_id="op-a", namespace="")))
    assert payload["found"] is True
    with pytest.raises(McpToolRefusal) as caught:
        asyncio.run(tool.endpoint(op_id="op-a", namespace="team-b"))
    assert caught.value.code == "not_found"


def test_no_stored_value_leaks_with_or_without_a_limit(journal, pin) -> None:
    _prepare_namespace_erase(
        journal, "op-safe", CANARY, target_uuid=CANARY, owner_token=CANARY
    )
    journal.mark_needs_review("op-safe", owner_token=CANARY, observed_error=CANARY)
    runtime = _runtime(journal)

    unlimited = asyncio.run(runtime.erase_status("op-safe"))
    limited = asyncio.run(runtime.erase_status("op-safe", namespace=CANARY))
    for result in (unlimited, limited):
        assert result["found"] is True
        assert CANARY not in json.dumps(result)

    out = _run_tool(runtime, op_id="op-safe")
    assert json.loads(out)["found"] is True
    assert CANARY not in out

    with pin(CANARY):
        out_limited = _run_tool(runtime, op_id="op-safe")
        assert json.loads(out_limited)["found"] is True
        assert CANARY not in out_limited


def test_reads_leave_the_row_byte_for_byte_unchanged(journal) -> None:
    _prepare_memory_erase(journal, "op-prepared", caller_namespace="team-a", target="m-p")
    _prepare_memory_erase(journal, "op-committed", caller_namespace="team-a", target="m-c")
    journal.mark_committed(
        "op-committed", owner_token=OWNER, erasure_result=ErasureResult(base="erased")
    )
    _prepare_memory_erase(journal, "op-review", caller_namespace="team-a", target="m-r")
    journal.mark_needs_review("op-review", owner_token=OWNER, observed_error="needs operator")
    _prepare_memory_erase(journal, "op-failed", caller_namespace="team-a", target="m-f")
    journal.mark_failed("op-failed", owner_token=OWNER, reason="failed")
    op_ids = ["op-prepared", "op-committed", "op-review", "op-failed"]
    before = {op_id: _row_snapshot(journal, op_id) for op_id in op_ids}
    runtime = _runtime(journal)

    for op_id in op_ids:
        assert asyncio.run(runtime.erase_status(op_id))["found"] is True
        out = _run_tool(runtime, op_id=op_id)
        assert json.loads(out)["found"] is True

    for op_id in op_ids:
        assert _row_snapshot(journal, op_id) == before[op_id]


@pytest.mark.parametrize("damaged", ["last_error", "request_json"])
def test_undecodable_row_is_an_error_only_without_a_limit(journal, damaged) -> None:
    if damaged == "request_json":
        _prepare_merge(journal, "op-bytes")
    else:
        _prepare_memory_erase(journal, "op-bytes", caller_namespace="team-a")
    _damage_bytes(journal, "op-bytes", damaged)
    runtime = _runtime(journal)

    with pytest.raises(GraphOperationError, match=damaged):
        asyncio.run(runtime.erase_status("op-bytes"))
    limited = asyncio.run(runtime.erase_status("op-bytes", namespace="team-a"))
    assert limited == {"found": False}


def test_an_erase_an_operator_closed_is_not_reported_as_finished(journal, pin) -> None:
    _prepare_memory_erase(journal, "op-closed", caller_namespace="team-a")
    journal.record_graph_step_finished(
        "op-closed", owner_token=OWNER, graph_deleted=1, bounds={"ids": {}, "sealed_epoch": 0}
    )
    journal.mark_needs_review("op-closed", owner_token=OWNER, observed_error=CANARY)
    closed = saga_operator.clear_review(journal, "op-closed", to_state="COMMITTED", by=CANARY)
    assert closed["ok"] and "text may remain" in closed["warning"]

    with pin("team-a"):
        out = _run_tool(_runtime(journal), op_id="op-closed")

    text = text_of(out)
    erase = json.loads(text)["erase"]
    assert erase["status"] == "closed_unfinished"
    assert erase["finished_at"] is None
    assert erase["result"] is None and erase["result_recorded"] is False
    assert "text may remain" in erase["next_step"]
    assert CANARY not in text


class _RaisingJournal:
    def get(self, op_id: str) -> dict[str, Any] | None:
        raise RuntimeError("journal unreadable")


def test_journal_read_failure_raises_in_runtime_and_errors_in_tool() -> None:
    runtime = _runtime(_RaisingJournal())

    with pytest.raises(RuntimeError, match="journal unreadable"):
        asyncio.run(runtime.erase_status("op-1"))

    out = _run_tool(runtime, op_id="op-1")
    error = error_of(out)
    assert error["code"] != "not_found"
    assert "No erase with that op_id" not in text_of(out)


def test_corrupt_database_file_raises_in_runtime_and_errors_in_tool(tmp_path) -> None:
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"this is not a sqlite database")
    runtime = _runtime(GraphOperationsJournal(db_path=db))

    with pytest.raises(sqlite3.DatabaseError):
        asyncio.run(runtime.erase_status("op-1"))

    out = _run_tool(runtime, op_id="op-1")
    error = error_of(out)
    assert error["code"] != "not_found"
    assert "No erase with that op_id" not in text_of(out)


class _SpyJournal:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, op_id: str) -> dict[str, Any] | None:
        self.calls.append(op_id)
        raise AssertionError("journal.get must not be called")


@pytest.mark.parametrize(
    ("bad_id", "code"),
    [
        ("", "invalid_argument"),
        ("   ", "invalid_argument"),
        ("x" * 201, "not_found"),
        (chr(0xD800), "not_found"),
    ],
    ids=["empty", "blank", "overlong", "lone_surrogate"],
)
def test_invalid_ids_never_reach_journal_get(bad_id: str, code: str) -> None:
    spy = _SpyJournal()
    runtime = _runtime(spy)

    assert asyncio.run(runtime.erase_status(bad_id)) == {"found": False}
    assert _tool_endpoint_refusal(runtime, op_id=bad_id).code == code
    assert spy.calls == []


@pytest.mark.parametrize(
    ("tier", "allowed"), [("readonly", False), ("agent", False), ("operator", True)]
)
def test_backend_dispatch_enforces_operator_tier(journal, tier, allowed) -> None:
    _prepare_memory_erase(journal, "op-tier", caller_namespace="team-a", target="m-tier")
    runtime = _runtime(journal)
    token = bind_request_tier(tier)
    try:
        if allowed:
            result = asyncio.run(_dispatch(runtime, "erase_status", {"op_id": "op-tier"}))
            assert result["found"] is True
        else:
            with pytest.raises(HTTPException) as caught:
                asyncio.run(_dispatch(runtime, "erase_status", {"op_id": "op-tier"}))
            assert caught.value.status_code == 403
    finally:
        reset_request_tier(token)


def test_tool_and_backend_declarations() -> None:
    assert EraseStatusTool.name == "erase_status"
    assert EraseStatusTool.required_tier == "operator"
    assert EraseStatusTool.scope == ToolScope.NAMESPACED
    assert EraseStatusTool.oauth_scopes == ("menhir:admin",)
    assert EraseStatusTool.read_only_hint is True
    assert EraseStatusTool.destructive_hint is False
    assert EraseStatusTool.open_world_hint is False
    assert EraseStatusTool.description == (
        "Check what happened to an erase, using the op_id its reply gave."
    )
    assert _required_tier_for_operation("erase_status") == "operator"
    assert "erase_status" in _BACKEND_METHODS
    assert "erase_status" in _OP_TIER_OPERATOR


def test_client_twin_sends_op_id_and_namespace() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"found": False})

    http = httpx.AsyncClient(base_url="http://backend", transport=httpx.MockTransport(record))
    client = BackendClient("http://backend", client=http, settings=MemorySettings())

    asyncio.run(client.erase_status("op-1", namespace="team-a"))
    asyncio.run(client.erase_status("op-2"))

    base = "/api/internal/backend/erase_status"
    assert seen == [
        (base, {"op_id": "op-1", "namespace": "team-a"}),
        (base, {"op_id": "op-2", "namespace": ""}),
    ]


def test_tool_is_registered_in_the_ops_group() -> None:
    assert EraseStatusTool in OPS_TOOLS
    assert EraseStatusTool in ALL_TOOLS
    assert production_tool_tiers()["erase_status"] == "operator"
    assert_tool_scopes_declared([EraseStatusTool])
    validate_tool_metadata([EraseStatusTool])


@pytest.mark.parametrize(
    ("tier", "offered"), [("readonly", False), ("agent", False), ("operator", True)]
)
def test_tier_gate_refuses_below_operator_and_offers_it_to_operator(
    journal, tier, offered
) -> None:
    _prepare_memory_erase(journal, "op-gate", caller_namespace="team-a", target="m-gate")
    runtime = _runtime(journal)
    assert tier_allows(tier, production_tool_tiers()["erase_status"]) == offered
    token = bind_request_tier(tier)
    try:
        out = _run_tool(runtime, op_id="op-gate")
    finally:
        reset_request_tier(token)
    if offered:
        assert json.loads(out)["found"] is True
    else:
        error_of(out, code="access_denied", tool="erase_status")
        assert "cannot invoke" in text_of(out)


def test_profile_resolution_gives_it_to_curate_at_catalog_9_not_8() -> None:
    assert TOOL_PROFILE["erase_status"] == (CURATE, 9)
    tiers = production_tool_tiers()

    at_nine = resolve(
        profiles=[CURATE], maximum_tier="operator", tool_tiers=tiers, policy_catalog=9
    )
    assert "erase_status" in at_nine.allowed
    assert "erase_status" not in at_nine.withheld

    at_eight = resolve(
        profiles=[CURATE], maximum_tier="operator", tool_tiers=tiers, policy_catalog=8
    )
    assert "erase_status" not in at_eight.allowed
    assert "erase_status" in at_eight.withheld
