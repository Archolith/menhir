"""#941: an artifact WRITE must be the pinned caller's own exactly, not a shared one it can read.

`get_artifact(uuid, namespace=ns)` widens to `ns` plus the shared default silo, which is right for
a read. The ownership guards on `supersede_artifact`, `link_artifacts` and
`relocate_artifact_source` used that read as their check, so a client pinned to `mine` could
supersede two shared artifacts and move the old one to SUPERSEDED for every client. The rule the
artifact repository already states for `transition_status` -- scoped exactly, not
requested-plus-default -- now holds for these writes too.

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
@pytest.mark.parametrize("scope", [MINE, DEFAULT])
def test_a_result_without_a_namespace_is_refused_not_admitted(stored, scope) -> None:
    """Fail closed, as `transition_status`'s exact match does for the same legacy row -- even for
    a caller scoped to default, which `normalize_namespace` would otherwise equate with blank."""

    async def lookup(u: str, **kw: Any) -> dict[str, Any]:
        return {"artifact_uuid": u} if stored == "absent" else {"artifact_uuid": u,
                                                                  "namespace": stored}

    refusal = asyncio.run(
        foreign_object_write_refusal(uuid="x", namespace=scope, lookup=lookup, label="artifact")
    )
    assert refusal is not None
    assert "no recorded namespace" in refusal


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["supersede_artifact", "link_artifacts", "relocate_artifact_source"]
)
async def test_dispatch_refuses_a_pinned_client_these_writes(pinned, operation: str) -> None:
    """`_refuse_restricted_client` refuses a pinned client every operation without a `namespace`
    parameter, which covers these three. If that rule is relaxed, the backend methods' own check
    (below) is what remains."""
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
