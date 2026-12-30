"""Contract tests for the operator review_merge MCP tool and its backend op."""

from __future__ import annotations

import asyncio
import inspect
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.core.backend_client import BackendClient
from menhir.core.request_context import bind_request_tier, reset_request_tier
from menhir.mcp.contracts import assert_tool_scopes_declared, validate_tool_metadata
from menhir.mcp.tools import registered_tools
from menhir.mcp.tools.ingest.review_merge import ReviewMergeTool, review_merge
from tests.mcp.error_contract import error_of, text_of


def _tool(backend: MagicMock) -> ReviewMergeTool:
    tool = ReviewMergeTool()
    tool.get_backend = MagicMock(return_value=backend)
    return tool


def _backend(**result) -> MagicMock:
    backend = MagicMock()
    backend.decide_merge_proposal = AsyncMock(return_value=result or {"status": "not_found"})
    return backend


def test_metadata_declares_operator_namespaced_destructive() -> None:
    assert ReviewMergeTool.name == "review_merge"
    assert ReviewMergeTool.required_tier == "operator"
    assert ReviewMergeTool.oauth_scopes == ("menhir:admin",)
    assert ReviewMergeTool.destructive_hint is True
    assert ReviewMergeTool.read_only_hint is False
    assert_tool_scopes_declared([ReviewMergeTool])
    validate_tool_metadata([ReviewMergeTool])


def test_tool_is_registered() -> None:
    assert ReviewMergeTool in registered_tools()


@pytest.mark.asyncio
async def test_invalid_decision_is_refused_before_any_backend_call() -> None:
    backend = _backend()
    result = await _tool(backend).execute(
        keep_uuid="a", merge_uuid="b", decision="merge"
    )
    error_of(result, code="invalid_argument")
    assert "Invalid decision 'merge'" in text_of(result)
    backend.decide_merge_proposal.assert_not_called()


@pytest.mark.asyncio
async def test_blank_uuid_is_refused() -> None:
    result = await _tool(_backend()).execute(keep_uuid=" ", merge_uuid="b", decision="approve")
    error_of(result, code="invalid_argument")
    assert "Both keep_uuid and merge_uuid are required." in text_of(result)


@pytest.mark.asyncio
async def test_same_uuid_is_refused() -> None:
    result = await _tool(_backend()).execute(keep_uuid="a", merge_uuid="a", decision="approve")
    error_of(result, code="invalid_argument")
    assert "must be different people" in text_of(result)


@pytest.mark.asyncio
async def test_approve_reports_the_op_id_and_the_unmerge_script() -> None:
    backend = _backend(status="merged", op_id="op-123", pair_key="a::b")
    out = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="approve")
    assert isinstance(out, str)
    assert "keep=a merge=b" in out
    assert "op-123" in out
    assert "scripts/unmerge.py" in out


@pytest.mark.asyncio
async def test_approve_without_an_op_id_still_names_the_unmerge_script() -> None:
    backend = _backend(status="merged", op_id="")
    out = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="approve")
    assert "scripts/unmerge.py" in out
    assert "Operation id:" not in out


@pytest.mark.asyncio
async def test_keep_separate_notes_an_already_merged_pair() -> None:
    backend = _backend(status="kept_separate", already_merged_op_id="op-9")
    out = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="keep_separate")
    assert "Recorded keep_separate" in out
    assert "already merged (op op-9)" in out
    assert "scripts/unmerge.py" in out


@pytest.mark.asyncio
async def test_keep_separate_notes_an_in_flight_merge() -> None:
    backend = _backend(status="kept_separate", in_flight_op_id="op-7")
    out = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="keep_separate")
    assert "in flight (op op-7)" in out
    assert "may still complete" in out
    assert "scripts/unmerge.py" in out
    assert "will apply once it settles" not in out


@pytest.mark.asyncio
async def test_clear_reports_the_decision_was_removed() -> None:
    backend = _backend(status="cleared", pair_key="a::b")
    out = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="clear")
    assert "Cleared the stored decision" in out
    assert "proposed again" in out


@pytest.mark.asyncio
async def test_clear_with_removed_false_says_no_stored_decision() -> None:
    backend = _backend(status="cleared", pair_key="a::b", removed=False)
    out = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="clear")
    assert "No stored decision" in out
    assert "Cleared the stored decision" not in out
    assert "proposed again" in out


@pytest.mark.asyncio
async def test_clear_with_removed_true_keeps_the_cleared_wording() -> None:
    backend = _backend(status="cleared", pair_key="a::b", removed=True)
    out = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="clear")
    assert "Cleared the stored decision" in out
    assert "No stored decision" not in out


@pytest.mark.asyncio
async def test_no_proposal_refusal_has_a_stable_code() -> None:
    backend = _backend(status="refused", reason="no_proposal", keep_uuid="a", merge_uuid="b")
    result = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="approve")
    error_of(result, code="no_proposal")
    assert "No open merge proposal" in text_of(result)


@pytest.mark.asyncio
async def test_not_found_refusal_has_a_stable_code() -> None:
    backend = _backend(status="refused", reason="not_found", keep_uuid="a", merge_uuid="b")
    result = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="approve")
    error_of(result, code="not_found")
    assert "No mergeable person pair" in text_of(result)


@pytest.mark.asyncio
async def test_readonly_caller_is_refused(monkeypatch) -> None:
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_request_tier", lambda: "readonly")
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_request_tier", lambda: "readonly")
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_request_tier", lambda: "readonly")
    backend = _backend(status="merged", op_id="op-1")
    result = await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="approve")
    error_of(result, code="access_denied")
    assert "cannot invoke" in text_of(result)
    backend.decide_merge_proposal.assert_not_called()


@pytest.mark.asyncio
async def test_module_wrapper_delegates(monkeypatch) -> None:
    backend = _backend(status="cleared")
    monkeypatch.setattr(ReviewMergeTool, "get_backend", lambda self: backend)
    out = await review_merge("a", "b", "clear")
    assert "Cleared the stored decision" in out


# ---------------------------------------------------------------------------
# Namespace: the client pin reaches the op, and the client sends it only when set
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_namespace_is_passed_only_when_scoped() -> None:
    backend = _backend(status="cleared")
    await _tool(backend).execute(keep_uuid="a", merge_uuid="b", decision="clear")
    await _tool(backend).execute(
        keep_uuid="a", merge_uuid="b", decision="clear", namespace="tenant-a"
    )
    calls = backend.decide_merge_proposal.await_args_list
    assert calls[0].args == ("a", "b") and calls[0].kwargs == {"decision": "clear"}
    assert calls[1].args == ("a", "b")
    assert calls[1].kwargs == {"decision": "clear", "namespace": "tenant-a"}


@pytest.mark.asyncio
async def test_pinned_caller_pins_the_op_namespace(monkeypatch) -> None:
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_pinned_namespace", lambda: "tenant-a")
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_pinned_namespace", lambda: "tenant-a")
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_pinned_namespace", lambda: "tenant-a")
    assert ReviewMergeTool()._apply_pinned_namespace({"namespace": "tenant-b"})["namespace"] == "tenant-a"
    assert ReviewMergeTool()._apply_pinned_namespace({})["namespace"] == "tenant-a"

    backend = _backend(status="cleared")
    monkeypatch.setattr(ReviewMergeTool, "get_backend", lambda self: backend)
    # Operator tier so the pin, not the tier gate, is what is exercised.
    token = bind_request_tier("operator")
    try:
        await ReviewMergeTool().execute(keep_uuid="a", merge_uuid="b", decision="clear",
                                        namespace="tenant-b")
    finally:
        reset_request_tier(token)
    assert backend.decide_merge_proposal.await_args.kwargs["namespace"] == "tenant-a"


@pytest.mark.asyncio
async def test_client_sends_namespace_only_when_set() -> None:
    client = BackendClient.__new__(BackendClient)
    client._request = AsyncMock(return_value={"status": "cleared"})  # type: ignore[method-assign]
    await client.decide_merge_proposal("a", "b", decision="approve")
    await client.decide_merge_proposal("a", "b", decision="approve", namespace="tenant-a")
    assert [c.args for c in client._request.await_args_list] == [
        ("decide_merge_proposal", {"keep_uuid": "a", "merge_uuid": "b", "decision": "approve"}),
        (
            "decide_merge_proposal",
            {"keep_uuid": "a", "merge_uuid": "b", "decision": "approve", "namespace": "tenant-a"},
        ),
    ]


@pytest.mark.unit
@pytest.mark.parametrize("surface", ["protocol", "runtime", "client"])
def test_every_backend_surface_declares_namespace(surface: str) -> None:
    if surface == "protocol":
        from menhir.core.backend_protocol_temporal import TemporalBackend
        method = TemporalBackend.decide_merge_proposal
    elif surface == "runtime":
        from menhir.core.backend_runtime import RuntimeProvider

        method = RuntimeProvider.decide_merge_proposal
    else:
        method = BackendClient.decide_merge_proposal
    params = inspect.signature(method).parameters
    assert "namespace" in params and params["namespace"].default is None


@pytest.mark.unit
def test_list_op_is_declared_on_every_surface() -> None:
    from menhir.core.backend_protocol_recall import RecallBackend
    from menhir.core.backend_runtime import RuntimeProvider

    for method in (
        RecallBackend.list_merge_proposals,
        RuntimeProvider.list_merge_proposals,
        BackendClient.list_merge_proposals,
    ):
        params = inspect.signature(method).parameters
        assert "namespace" in params and params["namespace"].default is None


@pytest.mark.unit
def test_backend_ops_are_registered_with_the_right_tier() -> None:
    from menhir.api.routes_support_admin import _BACKEND_METHODS, _OP_TIER_OPERATOR

    assert "list_merge_proposals" in _BACKEND_METHODS
    assert "decide_merge_proposal" in _BACKEND_METHODS
    # Listing is read-only; only the decision needs operator.
    assert "decide_merge_proposal" in _OP_TIER_OPERATOR
    assert "list_merge_proposals" not in _OP_TIER_OPERATOR


def test_client_op_without_namespace_omits_the_key() -> None:
    client = BackendClient.__new__(BackendClient)
    client._request = AsyncMock(return_value={})  # type: ignore[method-assign]
    asyncio.run(client.decide_merge_proposal("a", "b", decision="keep_separate"))
    payload = client._request.await_args.args[1]
    assert "namespace" not in payload


# ---------------------------------------------------------------------------
# The internal REST dispatch forces a pinned client's silo onto both ops
# ---------------------------------------------------------------------------


class _PinBackend:
    """Signatures match RuntimeProvider's, which the dispatch inspects."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def list_merge_proposals(self, *, namespace=None, limit=10):
        self.calls.append(("list_merge_proposals", {"namespace": namespace, "limit": limit}))
        return {"proposals": [], "truncated": False, "sampled": False, "total": 0}

    async def decide_merge_proposal(self, keep_uuid, merge_uuid, *, decision, namespace=None):
        self.calls.append(
            ("decide_merge_proposal",
             {"keep_uuid": keep_uuid, "merge_uuid": merge_uuid, "decision": decision,
              "namespace": namespace})
        )
        return {"status": "cleared"}


class _Session:
    session_id = "sess-merge"


def _dispatch(backend, op: str, body: dict):
    from menhir.api.routes_handlers import backend_invoke_impl

    return backend_invoke_impl(
        object(),
        op,
        body,
        backend_methods={op},
        required_tier_for_operation=lambda _op: "operator",
        require_tier=lambda _tier: None,
        try_record_destructive_op_rest=lambda _op: None,
        resolve_caller_session=lambda _req: _Session(),
        get_backend=lambda _req: backend,
        drain_background_errors=lambda _sid: [],
        logger=logging.getLogger("menhir.test.review_merge"),
    )


@pytest.mark.unit
def test_fake_matches_the_real_merge_op_signatures() -> None:
    from menhir.core.backend_impl import RuntimeProvider

    for op in ("list_merge_proposals", "decide_merge_proposal"):
        assert (
            list(inspect.signature(getattr(RuntimeProvider, op)).parameters)
            == list(inspect.signature(getattr(_PinBackend, op)).parameters)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("list_merge_proposals", {"namespace": "tenant-b"}),
        ("list_merge_proposals", {}),
        ("decide_merge_proposal", {"keep_uuid": "a", "merge_uuid": "b",
                                   "decision": "approve", "namespace": "tenant-b"}),
        ("decide_merge_proposal", {"keep_uuid": "a", "merge_uuid": "b", "decision": "approve"}),
    ],
)
async def test_dispatch_forces_the_pinned_silo_onto_both_ops(monkeypatch, op, body) -> None:
    from menhir.api import routes_handlers

    monkeypatch.setattr(routes_handlers, "get_pinned_namespace", lambda: "tenant-a")
    backend = _PinBackend()
    await _dispatch(backend, op, body)
    assert backend.calls[0][1]["namespace"] == "tenant-a"


# ---------------------------------------------------------------------------
# The in-process runtime delegates to the proposal service with the correlation
# service's coordinator, and resolves the namespace as list_entities does
# ---------------------------------------------------------------------------


def _runtime(built) -> object:
    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.domain.session import new_session

    return RuntimeProvider(built, new_session("u"))


@pytest.mark.asyncio
async def test_runtime_decide_delegates_with_the_correlation_coordinator(monkeypatch) -> None:
    from types import SimpleNamespace

    from menhir.services import merge_proposal_service as svc
    from menhir.services.merge_coordinator import MergeCoordinator

    captured: dict = {}

    def fake_decide(adapter, coordinator, *, keep_uuid, merge_uuid, decision, namespace):
        captured.update(
            adapter=adapter, coordinator=coordinator, keep_uuid=keep_uuid,
            merge_uuid=merge_uuid, decision=decision, namespace=namespace,
        )
        return {"status": "cleared"}

    monkeypatch.setattr(svc, "decide_merge_proposal", fake_decide)
    adapter = object()
    runtime = _runtime(SimpleNamespace(graph_adapter=adapter))
    out = await runtime.decide_merge_proposal(
        "a", "b", decision="clear", namespace="tenant-a"
    )
    assert out == {"status": "cleared"}
    assert captured["adapter"] is adapter
    assert isinstance(captured["coordinator"], MergeCoordinator)
    assert captured["namespace"] == "tenant-a"
    assert captured["keep_uuid"] == "a" and captured["merge_uuid"] == "b"


@pytest.mark.asyncio
async def test_runtime_reuses_one_coordinator_across_calls(monkeypatch) -> None:
    from types import SimpleNamespace

    from menhir.services import merge_proposal_service as svc

    seen: list = []

    def fake_decide(adapter, coordinator, *, keep_uuid, merge_uuid, decision, namespace):
        seen.append(coordinator)
        return {"status": "cleared"}

    monkeypatch.setattr(svc, "decide_merge_proposal", fake_decide)
    runtime = _runtime(SimpleNamespace(graph_adapter=object()))
    await runtime.decide_merge_proposal("a", "b", decision="clear")
    await runtime.decide_merge_proposal("c", "d", decision="clear")
    assert seen[0] is seen[1]


@pytest.mark.asyncio
async def test_runtime_list_delegates_and_resolves_namespace(monkeypatch) -> None:
    from types import SimpleNamespace

    from menhir.services import merge_proposal_service as svc

    captured: dict = {}

    def fake_list(adapter, *, namespace, limit):
        captured.update(adapter=adapter, namespace=namespace, limit=limit)
        return {"proposals": [], "truncated": False, "sampled": False, "total": 0}

    monkeypatch.setattr(svc, "list_merge_proposals", fake_list)
    adapter = object()
    runtime = _runtime(SimpleNamespace(graph_adapter=adapter))
    out = await runtime.list_merge_proposals(namespace="tenant-a", limit=3)
    assert out["proposals"] == []
    assert captured["adapter"] is adapter
    assert captured["namespace"] == "tenant-a" and captured["limit"] == 3
