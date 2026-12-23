"""#941: an artifact or todo WRITE must be the caller's own exactly, not a shared one it can read.

`get_artifact(uuid, namespace=ns)` widens to `ns` plus the shared default silo, which is right for
a read. The ownership guards on `supersede_artifact`, `link_artifacts` and
`relocate_artifact_source` used that read as their check, so a client pinned to `mine` could
supersede two shared artifacts and move the old one to SUPERSEDED for every client. The rule the
artifact repository already states for `transition_status` -- scoped exactly, not
requested-plus-default -- now holds for these writes too, and for the todo writes (close,
delete, supersede, resolve, reopen, link), as `close_stale_todos` already applied it.

Three layers are covered: the MCP tools; the generic dispatch at `/api/internal/backend`, which
refuses a pinned client these namespace-less writes outright; and the backend methods, which
check again with a direct lookup so neither of the others is load-bearing alone. The dispatch and
backend tests bind a real request session pinned by `MENHIR_CLIENT_NAMESPACES`, as
tests/test_namespace_target_pin_refusal.py does.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest
from fastapi import HTTPException

from menhir.api.routes_handlers import backend_invoke_impl
from menhir.core.backend_runtime_admin_ops import RuntimeProviderAdminOpsMixin
from menhir.core.request_context import bind_request_session, reset_request_session
from menhir.core.tenancy import foreign_object_write_refusal
from menhir.domain.session import new_session
from tests.mcp.error_contract import error_of, text_of

pytestmark = pytest.mark.unit

CLIENT = "pinned-client"
MINE = "mine"
THEIRS = "theirs"
DEFAULT = "default"

#: uuid -> owning namespace, shared by every fake below.
OWNERS = {
    "mine-1": MINE,
    "mine-2": MINE,
    "shared-1": DEFAULT,
    "shared-2": DEFAULT,
    "theirs-1": THEIRS,
}


def _widened_get_artifact(uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
    """The production read rule: a scoped read matches the silo OR the shared default."""
    owner = OWNERS.get(uuid)
    if owner is None:
        return None
    if namespace and owner not in (namespace, DEFAULT):
        return None
    return {"artifact_uuid": uuid, "namespace": owner}


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------


def _write_refusal(uuid: str, namespace: str = MINE) -> str | None:
    async def lookup(u: str, **kw: Any) -> dict[str, Any] | None:
        return _widened_get_artifact(u, **kw)

    return asyncio.run(
        foreign_object_write_refusal(
            uuid=uuid, namespace=namespace, lookup=lookup, label="artifact"
        )
    )


def test_own_artifact_is_admitted() -> None:
    assert _write_refusal("mine-1") is None


def test_shared_artifact_is_refused_for_a_write() -> None:
    """THE FINDING. The read guard admits it, because the scoped read widens to default."""
    refusal = _write_refusal("shared-1")
    assert refusal is not None
    assert "shared default namespace" in refusal
    assert "Nothing was changed" in refusal
    assert "ask an operator" in refusal


def test_another_silos_artifact_is_refused_with_the_existing_wording() -> None:
    refusal = _write_refusal("theirs-1")
    assert refusal is not None
    assert refusal.startswith(
        f"Refused: artifact theirs-1 exists but is outside namespace {MINE}. Nothing was changed."
    )
    # The uuid contains "theirs"; the owner's NAME must not appear as a namespace.
    assert f"namespace {THEIRS}" not in refusal, "the refusal named another client's namespace"


def test_absent_everywhere_proceeds() -> None:
    assert _write_refusal("nowhere") is None


def test_a_client_pinned_to_default_owns_default() -> None:
    assert _write_refusal("shared-1", namespace=DEFAULT) is None


@pytest.mark.parametrize("stored", ["absent", None, "", "  "])
def test_a_missing_or_blank_namespace_reads_as_default(stored) -> None:
    """`normalize_namespace`'s reading, and todo readers': blank and absent mean the default silo.
    So a caller scoped elsewhere is refused, and a caller scoped to default owns it."""

    async def lookup(u: str, **kw: Any) -> dict[str, Any]:
        return {"artifact_uuid": u} if stored == "absent" else {"artifact_uuid": u,
                                                                  "namespace": stored}

    def refusal(scope: str) -> str | None:
        return asyncio.run(
            foreign_object_write_refusal(uuid="x", namespace=scope, lookup=lookup, label="artifact")
        )

    assert "shared default namespace" in (refusal(MINE) or "")
    assert refusal(DEFAULT) is None


def test_unscoped_never_looks_up() -> None:
    lookup = AsyncMock(return_value=None)
    assert asyncio.run(
        foreign_object_write_refusal(uuid="x", namespace="  ", lookup=lookup, label="artifact")
    ) is None
    lookup.assert_not_awaited()


def test_the_lookup_is_unscoped() -> None:
    """A scoped lookup would hide the widening this guard exists to see past."""
    lookup = AsyncMock(return_value={"namespace": MINE})
    asyncio.run(
        foreign_object_write_refusal(uuid="x", namespace=MINE, lookup=lookup, label="artifact")
    )
    lookup.assert_awaited_once_with("x")


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.get_artifact = AsyncMock(side_effect=_widened_get_artifact)
    backend.supersede_artifact = AsyncMock(return_value={"applied": True})
    backend.link_artifacts = AsyncMock(return_value={"linked": True, "edge_type": "INFORMS"})
    backend.relocate_artifact_source = AsyncMock(return_value={"applied": True})
    return backend


def _tool(tool_cls, backend):
    tool = tool_cls()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return tool


def _supersede(backend, new_uuid: str, old_uuid: str):
    from menhir.mcp.tools.ops.supersede_artifact import SupersedeArtifactTool

    return asyncio.run(
        _tool(SupersedeArtifactTool, backend).execute(
            new_uuid=new_uuid, old_uuid=old_uuid, namespace=MINE
        )
    )


def _link(backend, source_uuid: str, target_uuid: str):
    from menhir.mcp.tools.ops.link_artifacts import LinkArtifactsTool

    return asyncio.run(
        _tool(LinkArtifactsTool, backend).execute(
            source_uuid=source_uuid, target_uuid=target_uuid, relation="informs",
            namespace=MINE,
        )
    )


def _relocate(backend, artifact_uuid: str):
    from menhir.mcp.tools.ops.relocate_artifact_source import RelocateArtifactSourceTool

    return asyncio.run(
        _tool(RelocateArtifactSourceTool, backend).execute(
            artifact_uuid=artifact_uuid, old_path="a.md", new_path="b.md",
            namespace=MINE, repository="repo",
        )
    )


def test_tool_supersede_refuses_two_shared_artifacts() -> None:
    """The issue's repro: both read checks passed, and the old one became SUPERSEDED."""
    backend = _backend()
    result = _supersede(backend, "shared-1", "shared-2")
    error_of(result, code="outside_namespace")
    assert "shared default namespace" in text_of(result)
    backend.supersede_artifact.assert_not_awaited()


@pytest.mark.parametrize(("new_uuid", "old_uuid"), [("mine-1", "shared-1"), ("shared-1", "mine-1")])
def test_tool_supersede_refuses_a_shared_artifact_on_either_side(new_uuid, old_uuid) -> None:
    backend = _backend()
    error_of(_supersede(backend, new_uuid, old_uuid), code="outside_namespace")
    backend.supersede_artifact.assert_not_awaited()


def test_tool_supersede_still_works_on_own_artifacts() -> None:
    backend = _backend()
    assert "SUPERSEDED" in _supersede(backend, "mine-1", "mine-2")
    backend.supersede_artifact.assert_awaited_once_with("mine-1", "mine-2")


def test_tool_link_refuses_a_shared_source() -> None:
    backend = _backend()
    result = _link(backend, "shared-1", "shared-2")
    error_of(result, code="outside_namespace")
    assert "shared-1" in text_of(result)
    backend.link_artifacts.assert_not_awaited()


def test_tool_link_lets_own_artifact_reach_a_shared_one() -> None:
    """The domain lets an artifact reach the shared silo (CF-48); only the source is written."""
    backend = _backend()
    assert "Declared" in _link(backend, "mine-1", "shared-1")
    backend.link_artifacts.assert_awaited_once()


def test_tool_link_still_refuses_another_silos_target() -> None:
    backend = _backend()
    error_of(_link(backend, "mine-1", "theirs-1"), code="outside_namespace")
    backend.link_artifacts.assert_not_awaited()


def test_tool_relocate_refuses_a_shared_artifact() -> None:
    backend = _backend()
    error_of(_relocate(backend, "shared-1"), code="outside_namespace")
    backend.relocate_artifact_source.assert_not_awaited()


def test_tool_relocate_still_works_on_own_artifact() -> None:
    backend = _backend()
    assert "b.md" in _relocate(backend, "mine-1")
    backend.relocate_artifact_source.assert_awaited_once()


# ---------------------------------------------------------------------------
# The generic dispatch: already closed to a pinned client, recorded so it stays closed
# ---------------------------------------------------------------------------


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


class _Session:
    session_id = "sess-941"


#: Every write the exact guard protects. In remote mode the tools' lookup goes through the route
#: and is re-pinned to the widened read, so these must stay namespace-less for the route to keep
#: refusing them to a pinned client (`foreign_object_write_refusal`'s docstring).
GUARDED_WRITES = [
    "supersede_artifact", "link_artifacts", "relocate_artifact_source",
    "close_todo", "delete_todo", "supersede_todo", "resolve_todo", "reopen_todo",
    "link_memory_to_todo",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", GUARDED_WRITES)
async def test_dispatch_refuses_a_pinned_client_these_writes(pinned, operation: str) -> None:
    """`_refuse_restricted_client` refuses a pinned client every operation without a `namespace`
    parameter, which covers every write in GUARDED_WRITES. If that rule is relaxed, the backend
    methods' own check (below) is what remains."""
    from menhir.core.backend_impl import RuntimeProvider

    # Autospec, not `MagicMock(spec=...)`: the route decides by reading the method's signature,
    # and a plain spec'd child reports `(*args, **kwargs)` whatever the real method declares, so
    # this would pass even after someone gave the method a `namespace` parameter.
    backend = create_autospec(RuntimeProvider, instance=True)
    assert "namespace" not in inspect.signature(getattr(backend, operation)).parameters
    with pytest.raises(HTTPException) as caught:
        await backend_invoke_impl(
            object(),
            operation,
            {},
            backend_methods={operation},
            required_tier_for_operation=lambda _op: "agent",
            require_tier=lambda _tier: None,
            try_record_destructive_op_rest=lambda _op: None,
            resolve_caller_session=lambda _req: _Session(),
            get_backend=lambda _req: backend,
            drain_background_errors=lambda _sid: [],
            logger=logging.getLogger("menhir.test.941"),
        )
    assert caught.value.status_code == 403
    assert "pinned" in str(caught.value.detail)
    assert backend.method_calls == []


# ---------------------------------------------------------------------------
# The backend methods: checked again, with a lookup no route can re-pin
# ---------------------------------------------------------------------------


@pytest.fixture
def unpinned(monkeypatch):
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "")
    session = new_session(user_id="u", session_id="s", client_id=CLIENT, client_name=CLIENT)
    token = bind_request_session(session)
    try:
        yield
    finally:
        reset_request_session(token)


class _Adapter:
    def __init__(self) -> None:
        self.lookups: list[tuple[str, str | None]] = []
        self.writes: list[str] = []

    def get_artifact(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        self.lookups.append((uuid, namespace))
        return _widened_get_artifact(uuid, namespace=namespace)

    def supersede_artifact(self, new_uuid: str, old_uuid: str) -> dict[str, Any]:
        self.writes.append("supersede_artifact")
        return {"applied": True}

    def link_artifacts(self, source_uuid: str, target_uuid: str, relation: str) -> dict[str, Any]:
        self.writes.append("link_artifacts")
        return {"linked": True}

    def relocate_artifact_source(self, **_kwargs: Any) -> dict[str, Any]:
        self.writes.append("relocate_artifact_source")
        return {"applied": True}


class _Runtime(RuntimeProviderAdminOpsMixin):
    def __init__(self, adapter: _Adapter) -> None:
        self.built = SimpleNamespace(graph_adapter=adapter)

    async def _off_loop(self, fn, *args: object, **kwargs: object) -> object:
        return fn(*args, **kwargs)


_RELOCATE = {"old_path": "a.md", "new_path": "b.md"}

_REFUSED = [
    ("supersede_artifact", {"new_uuid": "shared-1", "old_uuid": "shared-2"}),
    ("supersede_artifact", {"new_uuid": "mine-1", "old_uuid": "shared-1"}),
    ("supersede_artifact", {"new_uuid": "mine-1", "old_uuid": "theirs-1"}),
    ("link_artifacts", {"source_uuid": "shared-1", "target_uuid": "mine-1",
                        "relation": "informs"}),
    ("link_artifacts", {"source_uuid": "mine-1", "target_uuid": "theirs-1",
                        "relation": "informs"}),
    ("relocate_artifact_source", {"artifact_uuid": "shared-1", **_RELOCATE}),
    ("relocate_artifact_source", {"artifact_uuid": "theirs-1", **_RELOCATE}),
]

_ALLOWED = [
    ("supersede_artifact", {"new_uuid": "mine-1", "old_uuid": "mine-2"}),
    ("link_artifacts", {"source_uuid": "mine-1", "target_uuid": "shared-1",
                        "relation": "informs"}),
    ("relocate_artifact_source", {"artifact_uuid": "mine-1", **_RELOCATE}),
]


def _case_ids(cases):
    return [f"{op}-{'-'.join(v for k, v in body.items() if k.endswith('uuid'))}"
            for op, body in cases]


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "body"), _REFUSED, ids=_case_ids(_REFUSED))
async def test_backend_refuses_a_pinned_write_it_does_not_own(pinned, operation, body) -> None:
    adapter = _Adapter()
    with pytest.raises(PermissionError, match="Refused: artifact"):
        await getattr(_Runtime(adapter), operation)(**body)
    assert adapter.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "body"), _ALLOWED, ids=_case_ids(_ALLOWED))
async def test_backend_runs_a_pinned_callers_own_write(pinned, operation, body) -> None:
    adapter = _Adapter()
    await getattr(_Runtime(adapter), operation)(**body)
    assert adapter.writes == [operation]


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "body"), _REFUSED, ids=_case_ids(_REFUSED))
async def test_backend_leaves_an_unpinned_caller_alone(unpinned, operation, body) -> None:
    adapter = _Adapter()
    await getattr(_Runtime(adapter), operation)(**body)
    assert adapter.writes == [operation]
    assert adapter.lookups == [], "an unpinned call performed a lookup it never used to perform"


# ---------------------------------------------------------------------------
# Todos: the same rule (#941, chosen for both families)
# ---------------------------------------------------------------------------

TODO_OWNERS = {"todo-mine": MINE, "todo-mine-2": MINE, "todo-shared": DEFAULT,
               "todo-theirs": THEIRS}


def _widened_get_todo(uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
    owner = TODO_OWNERS.get(uuid)
    if owner is None:
        return None
    if namespace and owner not in (namespace, DEFAULT):
        return None
    return {"uuid": uuid, "namespace": owner}


def _own_memory(uuid: str, *, namespace: str | None = None) -> dict[str, Any]:
    return {"uuid": uuid, "namespace": MINE}


def _todo_backend() -> MagicMock:
    backend = MagicMock()
    backend.get_todo = AsyncMock(side_effect=_widened_get_todo)
    backend.fetch_memory_by_uuid = AsyncMock(side_effect=_own_memory)
    backend.close_todo = AsyncMock(return_value=True)
    backend.supersede_todo = AsyncMock(return_value={"applied": True})
    backend.resolve_todo = AsyncMock(return_value={"applied": True})
    backend.reopen_todo = AsyncMock(return_value={"applied": True})
    backend.link_memory_to_todo = AsyncMock(return_value={"linked": True})
    return backend


def _todo_call(name: str, todo_uuid: str):
    """(tool class, kwargs, backend write method) for each todo write tool."""
    from menhir.mcp.tools.ops.close_todo import CloseTodoTool
    from menhir.mcp.tools.ops.link_memory_to_todo import LinkMemoryToTodoTool
    from menhir.mcp.tools.ops.reopen_todo import ReopenTodoTool
    from menhir.mcp.tools.ops.resolve_todo import ResolveTodoTool
    from menhir.mcp.tools.ops.supersede_todo import SupersedeTodoTool

    return {
        "close_todo": (CloseTodoTool, {"uuid": todo_uuid}),
        "supersede_todo": (SupersedeTodoTool, {"old_uuid": todo_uuid, "new_uuid": "todo-mine-2"}),
        "resolve_todo": (ResolveTodoTool, {"todo_uuid": todo_uuid, "memory_uuid": "m"}),
        "reopen_todo": (ReopenTodoTool, {"todo_uuid": todo_uuid, "memory_uuid": "m"}),
        "link_memory_to_todo": (
            LinkMemoryToTodoTool,
            {"todo_uuid": todo_uuid, "memory_uuid": "m", "relation": "mentions"},
        ),
    }[name]


TODO_TOOLS = ["close_todo", "supersede_todo", "resolve_todo", "reopen_todo"]
ALL_TODO_TOOLS = [*TODO_TOOLS, "link_memory_to_todo"]


@pytest.mark.parametrize("name", TODO_TOOLS)
def test_tool_refuses_to_change_a_shared_todo(name: str) -> None:
    backend = _todo_backend()
    tool_cls, kwargs = _todo_call(name, "todo-shared")
    result = asyncio.run(_tool(tool_cls, backend).execute(**kwargs, namespace=MINE))
    error_of(result, code="outside_namespace")
    assert "todo todo-shared is in the shared default namespace" in text_of(result)
    getattr(backend, name).assert_not_awaited()


@pytest.mark.parametrize("name", ALL_TODO_TOOLS)
def test_tool_still_refuses_another_silos_todo(name: str) -> None:
    backend = _todo_backend()
    tool_cls, kwargs = _todo_call(name, "todo-theirs")
    error_of(
        asyncio.run(_tool(tool_cls, backend).execute(**kwargs, namespace=MINE)),
        code="outside_namespace",
    )
    getattr(backend, name).assert_not_awaited()


@pytest.mark.parametrize("name", ALL_TODO_TOOLS)
def test_tool_still_changes_the_callers_own_todo(name: str) -> None:
    backend = _todo_backend()
    tool_cls, kwargs = _todo_call(name, "todo-mine")
    asyncio.run(_tool(tool_cls, backend).execute(**kwargs, namespace=MINE))
    getattr(backend, name).assert_awaited_once()


class _TodoAdapter:
    def __init__(self) -> None:
        self.writes: list[str] = []

    def get_todo(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        return _widened_get_todo(uuid, namespace=namespace)

    def __getattr__(self, name: str):
        if name in ALL_TODO_TOOLS:
            def write(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                self.writes.append(name)
                return {"applied": True}
            return write
        raise AttributeError(name)


class _TodoRuntime(RuntimeProviderAdminOpsMixin):
    def __init__(self, adapter: _TodoAdapter) -> None:
        self.built = SimpleNamespace(graph_adapter=adapter)

    async def _off_loop(self, fn, *args: object, **kwargs: object) -> object:
        return fn(*args, **kwargs)

    async def _require_own_memory(self, _uuid: str) -> None:
        """The memory side is the read rule and its own mixin; out of scope here."""


_BACKEND_TODO_CALLS = {
    "supersede_todo": lambda t: {"old_uuid": t, "new_uuid": "todo-mine-2"},
    "resolve_todo": lambda t: {"todo_uuid": t, "memory_uuid": "m"},
    "reopen_todo": lambda t: {"todo_uuid": t, "memory_uuid": "m"},
}

_LINK = lambda t: {"todo_uuid": t, "memory_uuid": "m", "relation": "mentions"}  # noqa: E731


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_BACKEND_TODO_CALLS))
async def test_backend_refuses_a_pinned_write_to_a_shared_todo(pinned, operation: str) -> None:
    """close_todo and delete_todo are covered in tests/core/test_todo_close_delete_ownership.py."""
    adapter = _TodoAdapter()
    with pytest.raises(PermissionError, match="shared default namespace"):
        await getattr(_TodoRuntime(adapter), operation)(
            **_BACKEND_TODO_CALLS[operation]("todo-shared")
        )
    assert adapter.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_BACKEND_TODO_CALLS))
async def test_backend_runs_a_pinned_write_to_its_own_todo(pinned, operation: str) -> None:
    adapter = _TodoAdapter()
    await getattr(_TodoRuntime(adapter), operation)(**_BACKEND_TODO_CALLS[operation]("todo-mine"))
    assert adapter.writes == [operation]


def test_supersede_todo_may_point_an_own_todo_at_a_shared_replacement() -> None:
    """Only the old todo is changed; the new one keeps the read rule, as a link target does."""
    from menhir.mcp.tools.ops.supersede_todo import SupersedeTodoTool

    backend = _todo_backend()
    asyncio.run(_tool(SupersedeTodoTool, backend).execute(
        old_uuid="todo-mine", new_uuid="todo-shared", namespace=MINE,
    ))
    backend.supersede_todo.assert_awaited_once()

    backend = _todo_backend()
    error_of(
        asyncio.run(_tool(SupersedeTodoTool, backend).execute(
            old_uuid="todo-mine", new_uuid="todo-theirs", namespace=MINE,
        )),
        code="outside_namespace",
    )
    backend.supersede_todo.assert_not_awaited()


@pytest.mark.asyncio
async def test_backend_supersede_todo_may_point_at_a_shared_replacement(pinned) -> None:
    adapter = _TodoAdapter()
    await _TodoRuntime(adapter).supersede_todo(old_uuid="todo-mine", new_uuid="todo-shared")
    assert adapter.writes == ["supersede_todo"]


def test_tool_lets_an_own_memory_point_at_a_shared_todo() -> None:
    """link_memory_to_todo sets nothing on the todo (the edge runs from the memory), and the
    repository lets a memory point at a shared todo, so the todo keeps the read rule."""
    backend = _todo_backend()
    tool_cls, kwargs = _todo_call("link_memory_to_todo", "todo-shared")
    asyncio.run(_tool(tool_cls, backend).execute(**kwargs, namespace=MINE))
    backend.link_memory_to_todo.assert_awaited_once()


@pytest.mark.asyncio
async def test_backend_link_memory_to_todo_keeps_the_read_rule(pinned) -> None:
    adapter = _TodoAdapter()
    await _TodoRuntime(adapter).link_memory_to_todo(**_LINK("todo-shared"))
    assert adapter.writes == ["link_memory_to_todo"]
    with pytest.raises(PermissionError, match="outside namespace"):
        await _TodoRuntime(adapter).link_memory_to_todo(**_LINK("todo-theirs"))
    assert adapter.writes == ["link_memory_to_todo"]


# ---------------------------------------------------------------------------
# Listings mark what a scoped caller can read but not change
# ---------------------------------------------------------------------------

_LISTED = [
    {"uuid": "todo-mine", "content": "mine", "priority": "normal", "namespace": MINE},
    {"uuid": "todo-shared", "content": "everyone's", "priority": "normal", "namespace": DEFAULT},
]


def _line_for(text: str, uuid: str) -> str:
    return next(line for line in text.splitlines() if uuid in line)


def test_list_todos_marks_shared_todos_for_a_scoped_caller() -> None:
    from menhir.core.tenancy import SHARED_READ_ONLY_MARK
    from menhir.mcp.tools.ops.list_todos import ListTodosTool

    backend = MagicMock()
    backend.list_todos = AsyncMock(return_value=_LISTED)
    out = asyncio.run(_tool(ListTodosTool, backend).endpoint(namespace=MINE))
    assert SHARED_READ_ONLY_MARK in _line_for(out, "uuid=todo-shared")
    assert SHARED_READ_ONLY_MARK not in _line_for(out, "uuid=todo-mine")
    assert "can read it but not close" in out


def test_list_todos_marks_nothing_unscoped() -> None:
    from menhir.core.tenancy import SHARED_READ_ONLY_MARK
    from menhir.mcp.tools.ops.list_todos import ListTodosTool

    backend = MagicMock()
    backend.list_todos = AsyncMock(return_value=_LISTED)
    assert SHARED_READ_ONLY_MARK not in asyncio.run(_tool(ListTodosTool, backend).endpoint())


@pytest.mark.parametrize(("scope", "marked"), [(MINE, True), ("", False), (DEFAULT, False)])
def test_get_todo_marks_a_shared_todo_for_a_scoped_caller(scope: str, marked: bool) -> None:
    from menhir.core.tenancy import SHARED_READ_ONLY_MARK
    from menhir.mcp.tools.ops.get_todo import GetTodoTool

    backend = MagicMock()
    backend.get_todo = AsyncMock(return_value={"uuid": "todo-shared", "namespace": DEFAULT,
                                               "status": "open", "content": "x"})
    out = asyncio.run(_tool(GetTodoTool, backend).endpoint(uuid="todo-shared", namespace=scope))
    assert (SHARED_READ_ONLY_MARK in _line_for(out, "namespace:")) is marked


@pytest.mark.parametrize(("pin", "marked"), [(MINE, True), (None, False), ("", False)])
def test_hook_marks_shared_todos_only_for_a_pinned_client(pin, marked: bool) -> None:
    """Keyed on the pin: an unpinned agent's tools can still change a shared todo, even when the
    hook read a workspace namespace."""
    from menhir.cli.hook import _fetch_hook_fast_path

    adapter = MagicMock()
    adapter.fetch_flagged_memories.return_value = []
    adapter.list_todos.return_value = [dict(row) for row in _LISTED]
    adapter.list_temporal_in_window.return_value = []
    svc = SimpleNamespace(graph_adapter=adapter)
    _flagged, todos, _temporal = _fetch_hook_fast_path(
        svc, workspace="ws", pin=pin, read_namespace=pin or "ws"
    )
    by_uuid = {t["uuid"]: t for t in todos}
    assert bool(by_uuid["todo-shared"].get("shared_read_only")) is marked
    assert not by_uuid["todo-mine"].get("shared_read_only")


def test_hook_bootstrap_renders_the_shared_mark() -> None:
    from menhir.cli.output import format_hook_output
    from menhir.core.tenancy import SHARED_READ_ONLY_MARK

    todos = [{"uuid": "todo-shared", "content": "everyone's", "shared_read_only": True},
             {"uuid": "todo-mine", "content": "mine"}]
    out = format_hook_output([], todos=todos)
    assert SHARED_READ_ONLY_MARK in _line_for(out, "everyone's")
    assert SHARED_READ_ONLY_MARK not in _line_for(out, "- [NORMAL] — mine")
