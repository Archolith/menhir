"""CF-238: the two-step bootstrap handshake could never complete for a namespace-pinned client.

The flow is: record a receipt on `read_flagged_memories` / `GET /bootstrap/flagged`, then present
it on `recall_context_memories` / `POST /bootstrap/context`. Both halves of the comparison
diverged between the two sides, on BOTH transports:

  * the RECORD sides keyed the receipt on the raw `workspace` and computed the version WITH the
    namespace;
  * the CHECK sides folded the namespace into the workspace (`body.workspace or
    resolved_namespace`, `(workspace or namespace or "")`) and computed the version with NO
    namespace argument at all.

For a pinned client that omits `workspace` -- the documented shape of the flow -- the two sides
therefore looked up different slots holding different version strings. No retry, re-bootstrap or
ordering change could produce a hit, because the mismatch is by construction.

WHY THE SUITE DID NOT CATCH IT. The existing route tests pass `workspace="alpha"` on both calls,
so the folding is a no-op for them, AND their fake `fetch_flagged_memory_bootstrap_version` is an
`AsyncMock` with a constant return value -- so the version compares equal no matter which
arguments the two sides pass. A namespace-blind version mock hides exactly this defect. Every
version stub below is therefore a FUNCTION OF ITS ARGUMENTS; that is the load-bearing part of
these fixtures, not an incidental detail.

The receipt key now carries the namespace as its own component rather than relying on the version
string to carry tenancy. Both failure directions are tested below: the false refusal that this
finding is about, and the false acceptance that putting the namespace in the version was meant to
prevent.

SAME EFFECTIVE SCOPE: both REST calls use the existing server pin or header.
The POST namespace field may confirm that scope; it cannot select a scope the
GET receipt did not cover. Valid clients with a server pin or a matching
namespace header need no new capability or endpoint.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from menhir.api.routes import router
from menhir.core.runtime_support import (
    _bootstrap_receipt_key,
    _has_recent_flagged_bootstrap_read,
    _remember_flagged_bootstrap_read,
)

pytestmark = pytest.mark.unit


def _version(workspace: str | None = None, *, namespace: str | None = None) -> str:
    """A version that actually depends on the tenant, as the real implementation does.

    `memory_queries.fetch_flagged_memory_bootstrap_version` fingerprints the flagged set, and the
    flagged set differs per namespace. A constant stub cannot distinguish a fixed handshake from
    a broken one.
    """
    return f"v|ws={workspace or ''}|ns={namespace or ''}"


@pytest.fixture(autouse=True)
def _clean_receipts():
    from menhir.core.runtime_support import _state

    with _state._flagged_lock:
        _state.flagged_bootstrap_reads.clear()
    yield
    with _state._flagged_lock:
        _state.flagged_bootstrap_reads.clear()


# ---------------------------------------------------------------------------
# the receipt key itself
# ---------------------------------------------------------------------------


def test_the_receipt_key_separates_tenants() -> None:
    """THE structural fix. Two clients sharing a reader id and workspace but pinned to different
    silos must not share one receipt slot -- with a shared slot the second client's record
    overwrites the first's, and the first is told to bootstrap again forever."""
    a = _bootstrap_receipt_key("reader-1", None, "tenant-a")
    b = _bootstrap_receipt_key("reader-1", None, "tenant-b")

    assert a != b


def test_two_pinned_clients_do_not_evict_each_other() -> None:
    """The behavioural form of the test above, through the public helpers."""
    _remember_flagged_bootstrap_read("reader-1", "va", workspace=None, namespace="tenant-a")
    _remember_flagged_bootstrap_read("reader-1", "vb", workspace=None, namespace="tenant-b")

    assert _has_recent_flagged_bootstrap_read("reader-1", "va", workspace=None, namespace="tenant-a")
    assert _has_recent_flagged_bootstrap_read("reader-1", "vb", workspace=None, namespace="tenant-b")


def test_a_receipt_for_one_tenant_does_not_satisfy_another() -> None:
    """POSITIVE CONTROL against over-correcting: separating the slots must not make every
    lookup succeed. A tenant that never bootstrapped is still refused."""
    _remember_flagged_bootstrap_read("reader-1", "va", workspace=None, namespace="tenant-a")

    assert not _has_recent_flagged_bootstrap_read(
        "reader-1", "va", workspace=None, namespace="tenant-b"
    )


def test_the_workspace_component_still_separates_slots() -> None:
    """POSITIVE CONTROL: the pre-existing workspace scoping must survive the change. This is what
    `tests/test_thread_safety.py` pins, exercised here against the namespace-aware key."""
    _remember_flagged_bootstrap_read("reader-1", "a-v1", workspace="archolith")
    _remember_flagged_bootstrap_read("reader-1", "y-v1", workspace="yawn")

    assert _has_recent_flagged_bootstrap_read("reader-1", "a-v1", workspace="archolith")
    assert not _has_recent_flagged_bootstrap_read("reader-1", "y-v1", workspace="archolith")


def test_omitting_the_namespace_is_still_a_valid_slot() -> None:
    """POSITIVE CONTROL: the unpinned caller, which is every existing caller, is unaffected."""
    _remember_flagged_bootstrap_read("reader-1", "v1")

    assert _has_recent_flagged_bootstrap_read("reader-1", "v1")
    assert not _has_recent_flagged_bootstrap_read("reader-1", "v2")


# ---------------------------------------------------------------------------
# REST: GET /bootstrap/flagged -> POST /bootstrap/context
# ---------------------------------------------------------------------------


@pytest.fixture
def pinned_to():
    """Bind the request to a server-side namespace pin, the way MENHIR_CLIENT_NAMESPACES does.

    This is what "pinned client" means and it is why the defect was invisible: the pin is
    resolved server-side on BOTH routes, so neither the header nor the request body has to carry
    it. Simulating a pin with a header on one call and a body field on the other tests a
    different (and genuinely unsupported) thing -- `/bootstrap/flagged` takes no namespace
    argument at all, so a body namespace on the context call alone can never be matched.
    """
    from contextlib import contextmanager

    from menhir.api import routes_support_core as routes_support

    @contextmanager
    def _pin(namespace: str | None):
        with patch.object(routes_support, "get_pinned_namespace", return_value=namespace or ""):
            yield

    return _pin


@pytest.fixture
def rest_client():
    backend = SimpleNamespace()
    backend.fetch_flagged_memories = AsyncMock(
        return_value=[{"uuid": "pin-1", "content": "pin", "bootstrap_scope": "general"}]
    )
    backend.fetch_flagged_memory_bootstrap_version = AsyncMock(side_effect=_version)
    backend.fetch_recent_memories = AsyncMock(
        return_value=[{"uuid": "recent-1", "content": "recent", "user_flagged": False}]
    )
    backend.recall = AsyncMock(return_value={"results": []})

    app = FastAPI()
    app.include_router(router)
    app.state.runtime_ctx = SimpleNamespace(
        capabilities=SimpleNamespace(reads_ready=True), failures=[]
    )
    with patch("menhir.api.routes_bootstrap._get_backend", return_value=backend):
        yield TestClient(app), backend


def test_rest_pinned_client_omitting_workspace_can_complete_the_handshake(
    rest_client, pinned_to
) -> None:
    """THE FINDING, on the REST transport. A client pinned to `tenant-a` bootstraps and then asks
    for context, naming its namespace and no workspace. Before the fix this returned 409 forever:
    the record side stored under (reader, general, tenant-a) with a tenant-a version, and the
    check side looked up (reader, workspace:tenant-a, -) with a namespace-less version."""
    client, _backend = rest_client

    with pinned_to("tenant-a"):
        flagged = client.get("/api/bootstrap/flagged", params={"reader_id": "pinned-reader"})
        context = client.post(
            "/api/bootstrap/context", json={"reader_id": "pinned-reader"}
        )

    assert flagged.status_code == 200
    assert context.status_code == 200, context.json()
    assert context.json()["bootstrap_verified"] is True


def test_rest_both_routes_agree_on_the_version_they_computed(rest_client, pinned_to) -> None:
    """The version is echoed by both routes. They must report the same string for one handshake --
    if they do not, the receipt comparison is being made against two different values and any
    success is accidental."""
    client, _backend = rest_client

    with pinned_to("tenant-a"):
        flagged = client.get("/api/bootstrap/flagged", params={"reader_id": "pinned-reader"})
        context = client.post("/api/bootstrap/context", json={"reader_id": "pinned-reader"})

    assert flagged.json()["flagged_version"] == context.json()["flagged_version"]
    assert "ns=tenant-a" in flagged.json()["flagged_version"]


def test_rest_both_routes_agree_on_the_bootstrap_selection(rest_client, pinned_to) -> None:
    """Same handshake, same reported scope. The check side used to derive its selection from
    `body.workspace or resolved_namespace`, so a pinned client saw `workspace:tenant-a` from one
    route and `general` from the other."""
    client, _backend = rest_client

    with pinned_to("tenant-a"):
        flagged = client.get("/api/bootstrap/flagged", params={"reader_id": "pinned-reader"})
        context = client.post("/api/bootstrap/context", json={"reader_id": "pinned-reader"})

    assert flagged.json()["bootstrap_selection"] == context.json()["bootstrap_selection"]


def test_rest_context_without_any_receipt_is_still_refused(rest_client) -> None:
    """POSITIVE CONTROL, and the one that matters most: the gate must still close. A fix that
    made the key comparison always succeed would satisfy every test above."""
    client, _backend = rest_client

    # The header matches the body, so this reaches the receipt gate rather than the scope check.
    context = client.post(
        "/api/bootstrap/context",
        headers={"X-Menhir-Namespace": "tenant-a"},
        json={"reader_id": "never-bootstrapped", "namespace": "tenant-a"},
    )

    assert context.status_code == 409
    assert "bootstrap receipt required" in context.json()["detail"]


def test_rest_a_receipt_from_another_tenant_does_not_open_the_gate(
    rest_client, pinned_to
) -> None:
    """POSITIVE CONTROL for the tenancy half. Bootstrapping as tenant-a must not admit a context
    read for tenant-b under the same reader id."""
    client, _backend = rest_client

    with pinned_to("tenant-a"):
        client.get("/api/bootstrap/flagged", params={"reader_id": "crossing-reader"})
    with pinned_to("tenant-b"):
        context = client.post("/api/bootstrap/context", json={"reader_id": "crossing-reader"})

    assert context.status_code == 409


def test_rest_the_unpinned_workspace_flow_is_unchanged(rest_client) -> None:
    """POSITIVE CONTROL: the flow the existing suite covers -- explicit workspace on both calls,
    no namespace -- must behave exactly as before."""
    client, _backend = rest_client

    flagged = client.get(
        "/api/bootstrap/flagged", params={"reader_id": "ws-reader", "workspace": "alpha"}
    )
    context = client.post(
        "/api/bootstrap/context", json={"reader_id": "ws-reader", "workspace": "alpha"}
    )

    assert flagged.status_code == 200
    assert flagged.json()["bootstrap_selection"] == "workspace:alpha"
    assert context.status_code == 200
    assert context.json()["bootstrap_verified"] is True


# ---------------------------------------------------------------------------
# MCP: read_flagged_memories -> recall_context_memories
# ---------------------------------------------------------------------------
#
# The same defect, the same shape, on the other transport. It is tested separately rather than
# assumed to follow from the REST fix: the two pairs are four independent call sites, and three
# of the four had to change.


def _mcp_backend():
    backend = SimpleNamespace()
    backend.fetch_flagged_memories = AsyncMock(return_value=[])
    backend.fetch_flagged_memory_bootstrap_version = AsyncMock(side_effect=_version)
    backend.fetch_recent_memories = AsyncMock(return_value=[])
    backend.recall = AsyncMock(return_value={"results": []})
    backend.fetch_memory_by_uuid = AsyncMock(return_value=None)
    return backend


async def _run_mcp_handshake(*, record_ns: str, check_ns: str) -> dict[str, object]:
    import json

    from menhir.mcp.telemetry.tracker import McpToolRefusal
    from menhir.mcp.tools.recall.read_flagged_memories import ReadFlaggedMemoriesTool
    from menhir.mcp.tools.recall.recall_context_memories import RecallContextMemoriesTool

    backend = _mcp_backend()

    record = ReadFlaggedMemoriesTool()
    check = RecallContextMemoriesTool()
    with patch.object(type(record), "get_backend", return_value=backend), patch.object(
        type(check), "get_backend", return_value=backend
    ):
        await record.endpoint(reader_id="mcp-reader", namespace=record_ns)
        try:
            raw = await check.endpoint(reader_id="mcp-reader", namespace=check_ns)
        except McpToolRefusal as refusal:  # #669: a refusal is raised, not returned
            return {"ok": False, "error": {"code": refusal.code, "message": str(refusal)}}
    return json.loads(raw)


@pytest.mark.asyncio
async def test_mcp_pinned_client_can_complete_the_handshake() -> None:
    """THE FINDING, on the MCP transport. `recall_context_memories` folded `namespace` into the
    workspace and computed a namespace-less version, so a client passing only `namespace` was
    told to call `read_flagged_memories` it had just called."""
    payload = await _run_mcp_handshake(record_ns="tenant-a", check_ns="tenant-a")

    assert payload.get("ok") is not False, payload


@pytest.mark.asyncio
async def test_mcp_a_receipt_from_another_tenant_does_not_open_the_gate() -> None:
    """POSITIVE CONTROL: the gate still closes across tenants."""
    payload = await _run_mcp_handshake(record_ns="tenant-a", check_ns="tenant-b")

    assert payload.get("ok") is False
    assert "bootstrap" in str(payload.get("error", {}).get("message", "")).lower()


@pytest.mark.asyncio
async def test_mcp_context_without_any_receipt_is_refused() -> None:
    """POSITIVE CONTROL: no receipt at all is still a refusal."""
    from menhir.mcp.telemetry.tracker import McpToolRefusal
    from menhir.mcp.tools.recall.recall_context_memories import RecallContextMemoriesTool

    check = RecallContextMemoriesTool()
    with patch.object(type(check), "get_backend", return_value=_mcp_backend()):
        with pytest.raises(McpToolRefusal) as refusal:
            await check.endpoint(reader_id="fresh-mcp-reader", namespace="tenant-a")

    assert refusal.value.code == "bootstrap_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requested,pin,effective,relevant_count,stale_count",
    [
        ("tenant-a", "", "tenant-a", 1, 0),
        ("tenant-b", "", "tenant-b", 0, 2),
        ("default", "", "default", 1, 0),
        ("", "", None, 0, 2),
        ("tenant-b", "tenant-a", "tenant-a", 1, 0),
        ("", "tenant-a", "tenant-a", 1, 0),
    ],
)
async def test_context_supporting_reads_keep_effective_namespace(
    monkeypatch, requested, pin, effective, relevant_count, stale_count
) -> None:
    """Exercise the MCP pin and real local-provider forwarding at the graph boundary.

    Unscoped inspection deliberately sees a conflicting flag and foreign stale TODOs.
    The primary recall is fixed so an omitted supporting-read scope changes the response.
    """
    import json

    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.mcp.tools.recall.recall_context_memories import RecallContextMemoriesTool

    node_uuid = "shared-source-id"

    def inspect_flag(uuid, *, namespace=None):
        assert uuid == node_uuid
        return {"user_flagged": namespace in (None, "tenant-b")}

    def read_todos(*, status, limit, namespace=None):
        assert (status, limit) == ("open", 200)
        return [{"stale": True}, {"stale": True}] if namespace in (None, "tenant-b") else []

    graph = SimpleNamespace(
        fetch_memory_by_uuid=Mock(side_effect=inspect_flag),
        list_todos=Mock(side_effect=read_todos),
    )
    backend = RuntimeProvider(SimpleNamespace(graph_adapter=graph), SimpleNamespace(session_id="session"))
    backend.fetch_flagged_memory_bootstrap_version = AsyncMock(side_effect=_version)
    backend.fetch_recent_memories = AsyncMock(return_value=[])
    backend.recall = AsyncMock(return_value={"results": [{"uuid": node_uuid, "name": "Scoped fact"}]})
    _remember_flagged_bootstrap_read("scope-reader", _version(namespace=effective), namespace=effective)

    monkeypatch.setattr("menhir.mcp.contracts_tool.get_pinned_namespace", lambda: pin)
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_pinned_namespace", lambda: pin)
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_pinned_namespace", lambda: pin)
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_request_tier", lambda: "readonly")
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_request_tier", lambda: "readonly")
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_request_tier", lambda: "readonly")
    monkeypatch.setattr("menhir.mcp.contracts_tool.require_trusted_client_identity", lambda: None)
    monkeypatch.setattr("menhir.mcp.contracts_resource.require_trusted_client_identity", lambda: None)
    monkeypatch.setattr("menhir.mcp.contracts_tool.request_uses_query_auth", lambda: False)
    monkeypatch.setattr("menhir.mcp.contracts_resource.request_uses_query_auth", lambda: False)
    monkeypatch.setattr("menhir.mcp.contracts_scope.request_uses_query_auth", lambda: False)
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_client_tool_allowlist", lambda: set())
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_client_tool_allowlist", lambda: set())
    tool = RecallContextMemoriesTool()
    with patch.object(type(tool), "get_backend", return_value=backend):
        payload = json.loads(await tool.execute(reader_id="scope-reader", query="fact", namespace=requested))

    assert payload.get("ok") is not False, payload
    assert payload["relevant_count"] == relevant_count
    assert payload["stale_todo_warning"] == (
        "\n⚠️ 2 open todo(s) are >30 days old. Run list_todos to review." if stale_count else None
    )
    assert backend.recall.await_args.kwargs["namespace"] == effective
    assert backend.fetch_recent_memories.await_args.kwargs["namespace"] == effective
    graph.fetch_memory_by_uuid.assert_called_once_with(
        node_uuid, **({"namespace": effective} if effective is not None else {})
    )
    graph.list_todos.assert_called_once_with(status="open", limit=200, namespace=effective)


@pytest.mark.asyncio
@pytest.mark.parametrize("ns,expected_count", [("tenant-a", 1), ("", 2)])
async def test_relevant_bootstrap_requires_uuid_readback_when_scoped(
    ns: str, expected_count: int,
) -> None:
    import json

    from menhir.mcp.tools.recall.read_flagged_memories import ReadFlaggedMemoriesTool
    from menhir.mcp.tools.recall.recall_context_memories import RecallContextMemoriesTool

    backend = _mcp_backend()
    backend.recall.return_value = {
        "results": [
            {"uuid": "unavailable", "name": "draft", "content": "unavailable synthetic row"},
            {"uuid": "verified", "name": "verified", "content": "verified synthetic row"},
            {"uuid": "already-pinned", "name": "pin", "content": "already-shown synthetic row"},
        ],
    }
    backend.fetch_memory_by_uuid.side_effect = [
        None, {"user_flagged": False}, {"user_flagged": True}
    ]
    with (
        patch.object(ReadFlaggedMemoriesTool, "get_backend", return_value=backend),
        patch.object(RecallContextMemoriesTool, "get_backend", return_value=backend),
    ):
        await ReadFlaggedMemoriesTool().endpoint(reader_id="r4", namespace=ns)
        raw = await RecallContextMemoriesTool().endpoint(
            reader_id="r4", namespace=ns, query="synthetic", recent_limit=0,
        )
    payload = json.loads(raw)
    assert payload["relevant_count"] == expected_count
    assert payload["relevant"][-1]["uuid"] == "verified"
    assert "already-shown synthetic row" not in raw
    if ns:
        assert "unavailable synthetic row" not in raw


def test_bootstrap_key_keeps_omitted_scope_distinct_from_explicit_empty_scope() -> None:
    assert _bootstrap_receipt_key("reader", "", None) != _bootstrap_receipt_key("reader", "", "")


def test_bootstrap_key_uses_the_normalized_reader_and_workspace_as_separate_fields() -> None:
    assert _bootstrap_receipt_key(" reader ", " Team ", "Pine") == (
        "reader", "workspace:team", "Pine"
    )
    assert _bootstrap_receipt_key("reader", "team", "Pine") != _bootstrap_receipt_key(
        "reader", "team", "pine"
    )


def test_a_missing_receipt_does_not_match_an_empty_version() -> None:
    assert not _has_recent_flagged_bootstrap_read("unused-reader", "")


def test_rest_rejects_invalid_workspace_before_flagged_or_context_reads(rest_client) -> None:
    client, backend = rest_client
    workspace = "team" + chr(7) + "tools"
    flagged = client.get("/api/bootstrap/flagged", params={"workspace": workspace})
    context = client.post("/api/bootstrap/context", json={"workspace": workspace})
    for response in (flagged, context):
        assert response.status_code == 422
        assert "workspace key" in response.json()["detail"]
    backend.fetch_flagged_memories.assert_not_awaited()
    backend.fetch_flagged_memory_bootstrap_version.assert_not_awaited()
    backend.recall.assert_not_awaited()
    backend.fetch_recent_memories.assert_not_awaited()


def test_rest_bootstrap_header_scopes_every_step(rest_client, pinned_to) -> None:
    client, backend = rest_client
    headers = {"X-Menhir-Namespace": "pine"}
    with pinned_to(None):
        flagged = client.get("/api/bootstrap/flagged", headers=headers)
        context = client.post(
            "/api/bootstrap/context", headers=headers, json={"namespace": "pine", "query": "fact"}
        )

    assert flagged.status_code == context.status_code == 200
    assert flagged.json()["flagged_version"] == context.json()["flagged_version"]
    backend.fetch_flagged_memories.assert_awaited_once_with(limit=10, workspace=None, namespace="pine")
    backend.recall.assert_awaited_once_with("fact", limit=5, include_session=True, namespace="pine")
    backend.fetch_recent_memories.assert_awaited_once_with(limit=15, namespace="pine")


def test_rest_bootstrap_requires_scope_to_match_before_any_backend_read(rest_client, pinned_to) -> None:
    client, backend = rest_client
    with pinned_to(None):
        response = client.post(
            "/api/bootstrap/context",
            headers={"X-Menhir-Namespace": "pine"},
            json={"namespace": "oak", "query": "fact"},
        )
    assert response.status_code == 409
    assert "same X-Menhir-Namespace" in response.json()["detail"]
    backend.fetch_flagged_memory_bootstrap_version.assert_not_awaited()
    backend.recall.assert_not_awaited()
    backend.fetch_recent_memories.assert_not_awaited()
