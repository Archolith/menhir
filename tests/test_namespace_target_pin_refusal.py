"""A pinned client naming another namespace as a mutation TARGET is refused, not retargeted.

#1380 and #1642. The MCP tool contract and the internal backend dispatch both force a pinned
client's namespace onto the call. That is right for a filter and wrong for a target: forcing
`delete_namespace(namespace="theirs")` or `reset_namespace(namespace="theirs")` deleted the
caller's own silo, and the backend's own refusal never fired because it only saw the rewritten
value. The earlier pin-refusal test patched the backend pin directly and so bypassed both rewrites.

These tests bind a real request session for a client pinned by `MENHIR_CLIENT_NAMESPACES`, so
every surface resolves the pin the way production does.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from menhir.api.routes_handlers import backend_invoke_impl
from menhir.api.routes_support_admin import _BACKEND_METHODS
from menhir.core.backend_impl import BackendClient, RuntimeProvider
from menhir.core.request_context import bind_request_session, reset_request_session
from menhir.core.tenancy import NAMESPACE_TARGET_OPERATIONS
from menhir.domain.session import new_session
from menhir.mcp.tools.ops.delete_namespace import DeleteNamespaceTool
from tests.mcp.error_contract import error_of, text_of

pytestmark = pytest.mark.unit

CLIENT = "pinned-client"
MINE = "mine"
THEIRS = "theirs"


@pytest.fixture
def pinned(monkeypatch):
    """Bind a request session for a client that the server pins to MINE."""
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", f"{CLIENT}={MINE}")
    monkeypatch.setenv("MENHIR_CLIENT_TOOLS", "")
    session = new_session(user_id="u", session_id="s", client_id=CLIENT, client_name=CLIENT)
    token = bind_request_session(session)
    try:
        yield
    finally:
        reset_request_session(token)


class _TargetBackend:
    """Records the kwargs the dispatch hands each namespace-target operation.

    The signatures match RuntimeProvider's (checked below), because the dispatch decides whether
    the pin applies by inspecting the method's signature.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def delete_namespace(
        self, namespace: str, max_nodes: int = 200, force: bool = False, dry_run: bool = False
    ) -> dict[str, Any]:
        self.calls.append(("delete_namespace", {"namespace": namespace}))
        return {"deleted": 0}

    async def reset_namespace(self, namespace: str, *, force: bool = False) -> dict[str, Any]:
        self.calls.append(("reset_namespace", {"namespace": namespace}))
        return {"namespace": namespace}

    async def promote_namespace_scope(self, namespace: str) -> dict[str, Any]:
        self.calls.append(("promote_namespace_scope", {"namespace": namespace}))
        return {"namespace": namespace}


class _Session:
    session_id = "sess-1642"


def _invoke(
    backend: _TargetBackend,
    operation: str,
    body: dict[str, Any],
    recorded: list[str] | None = None,
):
    return backend_invoke_impl(
        object(),
        operation,
        body,
        backend_methods={operation},
        required_tier_for_operation=lambda _op: "operator",
        require_tier=lambda _tier: None,
        try_record_destructive_op_rest=(recorded if recorded is not None else []).append,
        resolve_caller_session=lambda _req: _Session(),
        get_backend=lambda _req: backend,
        drain_background_errors=lambda _sid: [],
        logger=logging.getLogger("menhir.test.1642"),
    )


_OPERATIONS = sorted(NAMESPACE_TARGET_OPERATIONS)


# ---------------------------------------------------------------------------
# The list itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", _OPERATIONS)
def test_every_target_operation_is_dispatched_and_takes_a_namespace(operation: str) -> None:
    """A name that the dispatch does not serve, or a method without `namespace`, would make the
    entry dead and the refusal silently absent."""
    assert operation in _BACKEND_METHODS
    for surface in (RuntimeProvider, BackendClient):
        assert "namespace" in inspect.signature(getattr(surface, operation)).parameters


@pytest.mark.parametrize("operation", _OPERATIONS)
def test_the_fake_matches_the_real_signature(operation: str) -> None:
    real = inspect.signature(getattr(RuntimeProvider, operation))
    fake = inspect.signature(getattr(_TargetBackend, operation))
    assert list(real.parameters) == list(fake.parameters)


# ---------------------------------------------------------------------------
# Generic backend dispatch (#1642)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", _OPERATIONS)
async def test_dispatch_refuses_a_foreign_target(pinned, operation: str) -> None:
    """THE FINDING. The dispatch used to rewrite `theirs` to `mine` and run the mutation."""
    backend = _TargetBackend()

    with pytest.raises(HTTPException) as caught:
        await _invoke(backend, operation, {"namespace": THEIRS})

    assert caught.value.status_code == 403
    assert f"pinned to namespace {MINE!r}" in str(caught.value.detail)
    assert f"namespace {THEIRS!r}" in str(caught.value.detail)
    assert backend.calls == [], "the backend ran a mutation the caller did not aim at it"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", _OPERATIONS)
async def test_dispatch_refusal_leaves_no_destructive_audit_record(pinned, operation: str) -> None:
    """A refused request changed nothing, so the audit must not show a delete or reset."""
    recorded: list[str] = []

    with pytest.raises(HTTPException):
        await _invoke(_TargetBackend(), operation, {"namespace": THEIRS}, recorded)

    assert recorded == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", _OPERATIONS)
async def test_dispatch_runs_the_callers_own_target(pinned, operation: str) -> None:
    backend = _TargetBackend()
    recorded: list[str] = []

    await _invoke(backend, operation, {"namespace": MINE}, recorded)

    assert backend.calls == [(operation, {"namespace": MINE})]
    assert recorded == [operation]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", _OPERATIONS)
async def test_dispatch_gives_an_omitted_target_the_pin(pinned, operation: str) -> None:
    """Same as `require_namespace_target`: naming nothing means the caller's own silo."""
    backend = _TargetBackend()

    await _invoke(backend, operation, {})

    assert backend.calls == [(operation, {"namespace": MINE})]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", _OPERATIONS)
async def test_dispatch_leaves_an_unpinned_caller_alone(monkeypatch, operation: str) -> None:
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "")
    backend = _TargetBackend()

    await _invoke(backend, operation, {"namespace": THEIRS})

    assert backend.calls == [(operation, {"namespace": THEIRS})]


@pytest.mark.asyncio
async def test_dispatch_still_forces_the_pin_onto_a_filter(pinned) -> None:
    """Filters force, targets refuse. A read naming another silo is narrowed, not refused."""

    class _Reader:
        def __init__(self) -> None:
            self.namespaces: list[str | None] = []

        async def list_namespace_records(self, namespace: str, *, kind: str = "memory") -> Any:
            self.namespaces.append(namespace)
            return {}

    reader = _Reader()
    await backend_invoke_impl(
        object(),
        "list_namespace_records",
        {"namespace": THEIRS},
        backend_methods={"list_namespace_records"},
        required_tier_for_operation=lambda _op: "operator",
        require_tier=lambda _tier: None,
        try_record_destructive_op_rest=lambda _op: None,
        resolve_caller_session=lambda _req: _Session(),
        get_backend=lambda _req: reader,
        drain_background_errors=lambda _sid: [],
        logger=logging.getLogger("menhir.test.1642"),
    )

    assert reader.namespaces == [MINE]


# ---------------------------------------------------------------------------
# MCP tool contract (#1380)
# ---------------------------------------------------------------------------


def _delete_backend() -> MagicMock:
    backend = MagicMock()
    backend.delete_namespace = AsyncMock(return_value={"deleted": 0, "namespace": MINE})
    return backend


async def _run_delete(backend: MagicMock, **kwargs: Any) -> str:
    tool = DeleteNamespaceTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return await tool.execute(**kwargs)


@pytest.mark.asyncio
async def test_delete_namespace_tool_refuses_a_foreign_target(pinned) -> None:
    backend = _delete_backend()

    out = await _run_delete(backend, namespace=THEIRS, max_nodes=200, force=False, dry_run=False)

    error_of(out, code="outside_namespace", tool="delete_namespace")
    assert f"cannot delete namespace {THEIRS!r}" in text_of(out)
    backend.delete_namespace.assert_not_called()


@pytest.mark.asyncio
async def test_delete_namespace_tool_refusal_leaves_no_audit_record(pinned, monkeypatch) -> None:
    recorded: list[str] = []
    monkeypatch.setattr(
        "menhir.mcp.contracts_tool._try_record_destructive_op_mcp",
        lambda name, _tier: recorded.append(name),
    )

    await _run_delete(_delete_backend(), namespace=THEIRS, max_nodes=200, force=False, dry_run=False)

    assert recorded == []


@pytest.mark.asyncio
async def test_delete_namespace_tool_runs_the_callers_own_target(pinned) -> None:
    backend = _delete_backend()

    await _run_delete(backend, namespace=MINE, max_nodes=200, force=False, dry_run=True)

    backend.delete_namespace.assert_awaited_once()
    assert backend.delete_namespace.await_args.args[0] == MINE


def test_contract_still_forces_the_pin_onto_a_filter_tool(pinned) -> None:
    """Only the target tools changed: a namespaced read tool keeps the forcing behaviour."""
    from menhir.mcp.tools.ops.list_namespace_memories import ListNamespaceMemoriesTool

    forced = ListNamespaceMemoriesTool()._apply_pinned_namespace({"namespace": THEIRS})

    assert forced["namespace"] == MINE
