"""Unit tests for the operator entity-split service, runtime ops and REST surface."""

from __future__ import annotations

import inspect
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.core.backend_client import BackendClient
from menhir.domain.entity_split import normalize_split_name
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.entity_split_service import request_split, request_undo
from menhir.services.name_embedding import EMBED_TIMEOUT_S
from menhir.services.split_coordinator import SplitCoordinator

SECRET = "ghp_" + "A1b2C3d4" * 4 + "E5f6G7h8"


class _Embedder:
    def __init__(self, *, vector=None, error=None):
        self.vector = [0.25, 0.75] if vector is None else vector
        self.error = error
        self.calls: list[str] = []

    async def embed_query(self, text: str) -> list[float]:
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return self.vector


class _FakeCoordinator:
    def __init__(self, *, preview=None):
        self.preview = preview or {"status": "preview", "counts": {}}
        self.calls: list[dict[str, object]] = []

    def split_node(self, original_uuid, *, episode_uuids, new_name, name_embedding=None,
              namespace=None, execute=False):
        self.calls.append({
            "kind": "split", "original_uuid": original_uuid, "episode_uuids": list(episode_uuids),
            "new_name": new_name, "name_embedding": name_embedding, "namespace": namespace,
            "execute": execute,
        })
        if not execute:
            return dict(self.preview)
        return {"status": "split", "op_id": "op-1", "new_uuid": "new-1", "counts": {}}

    def undo_split(self, split_op_id, *, namespace=None, execute=False):
        self.calls.append({
            "kind": "undo_split", "split_op_id": split_op_id, "namespace": namespace,
            "execute": execute,
        })
        return {"status": "undone" if execute else "preview", "split_op_id": split_op_id}


class _OffLoop:
    def __init__(self):
        self.calls: list[tuple[object, tuple, dict]] = []

    async def __call__(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        return fn(*args, **kwargs)


class _FakeJournal:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.calls: list[list[str]] = []

    def standing_split_rows(self, uuids):
        self.calls.append(list(uuids))
        return self.rows


def _row(op_id, new_uuid, namespace, state="COMMITTED", *, request=None, raw=None):
    if raw is None:
        body = {"new_uuid": new_uuid, "namespace": namespace} if request is None else request
        raw = json.dumps(body)
    return {"op_id": op_id, "state": state, "request_json": raw}


# --------------------------------------------------------------------------- request_split


@pytest.mark.asyncio
async def test_preview_makes_no_embedding_call_and_never_executes() -> None:
    coord, embed, off_loop = _FakeCoordinator(), _Embedder(), _OffLoop()
    result = await request_split(
        coord, embed, entity_uuid="orig-1", episode_uuids=["ep-1"], new_name=" New Person ",
        namespace="default", execute=False, off_loop=off_loop,
    )
    assert result["status"] == "preview"
    assert embed.calls == []
    assert len(coord.calls) == 1
    assert coord.calls[0]["execute"] is False
    assert coord.calls[0]["new_name"] == "New Person"
    assert len(off_loop.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("execute", [1, "true", "false", None])
async def test_non_bool_execute_is_a_preview_in_the_service(execute) -> None:
    coord, embed, off_loop = _FakeCoordinator(), _Embedder(), _OffLoop()
    result = await request_split(
        coord, embed, entity_uuid="orig-1", episode_uuids=["ep-1"], new_name="Person",
        namespace="default", execute=execute, off_loop=off_loop,
    )
    assert result["status"] == "preview"
    assert embed.calls == []
    assert all(call["execute"] is False for call in coord.calls)


@pytest.mark.asyncio
async def test_execute_previews_then_embeds_scrubbed_normalized_name_and_splits() -> None:
    coord, embed, off_loop = _FakeCoordinator(), _Embedder(), _OffLoop()
    raw = f"  {SECRET}  \n  Person  "
    result = await request_split(
        coord, embed, entity_uuid="orig-1", episode_uuids=["ep-1"], new_name=raw,
        namespace="tenant-a", execute=True, off_loop=off_loop,
    )
    assert result["status"] == "split"
    assert len(coord.calls) == 2 and len(off_loop.calls) == 2
    assert coord.calls[0]["execute"] is False
    assert coord.calls[1]["execute"] is True
    assert coord.calls[1]["name_embedding"] == [0.25, 0.75]
    assert SECRET not in embed.calls[0] and "[REDACTED:" in embed.calls[0]
    for call in coord.calls:
        assert SECRET not in str(call["new_name"])
    assert embed.calls[0] == normalize_split_name(coord.calls[1]["new_name"])


@pytest.mark.asyncio
async def test_refused_preview_costs_no_embedding_on_execute() -> None:
    refused = {"status": "refused", "reason": "not_eligible", "details": {"reason": "x"}}
    coord, embed, off_loop = _FakeCoordinator(preview=refused), _Embedder(), _OffLoop()
    result = await request_split(
        coord, embed, entity_uuid="orig-1", episode_uuids=["ep-1"], new_name="Person",
        namespace="default", execute=True, off_loop=off_loop,
    )
    assert result == refused
    assert embed.calls == []
    assert len(coord.calls) == 1 and coord.calls[0]["execute"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("embedder", [None, "raising", "empty"])
async def test_missing_raising_or_empty_embedding_refuses_and_writes_nothing(embedder) -> None:
    if embedder is None:
        client = None
    elif embedder == "raising":
        client = _Embedder(error=RuntimeError("provider down"))
    else:
        client = _Embedder(vector=[])
    coord, off_loop = _FakeCoordinator(), _OffLoop()
    result = await request_split(
        coord, client, entity_uuid="orig-1", episode_uuids=["ep-1"], new_name="Person",
        namespace="default", execute=True, off_loop=off_loop,
    )
    assert result == {"status": "refused", "reason": "embedding_unavailable", "details": {}}
    assert len(coord.calls) == 1 and coord.calls[0]["execute"] is False


@pytest.mark.asyncio
async def test_embedding_failure_log_and_refusal_carry_uuid_not_name(caplog) -> None:
    coord, off_loop = _FakeCoordinator(), _OffLoop()
    client = _Embedder(error=RuntimeError(f"failed embedding {SECRET} Marlowe Secret"))
    with caplog.at_level(logging.WARNING, logger="menhir.services.name_embedding"):
        result = await request_split(
            coord, client, entity_uuid="orig-uuid-7", episode_uuids=["ep-1"],
            new_name=f"{SECRET} Marlowe Secret", namespace="default", execute=True,
            off_loop=off_loop,
        )
    assert result["reason"] == "embedding_unavailable"
    assert "orig-uuid-7" in caplog.text
    assert SECRET not in caplog.text and "Marlowe Secret" not in caplog.text
    assert SECRET not in json.dumps(result) and "Marlowe Secret" not in json.dumps(result)


# --------------------------------------------------------------------------- request_undo


def test_request_undo_with_op_id_delegates_and_only_true_executes() -> None:
    coord = _FakeCoordinator()
    journal = _FakeJournal()
    preview = request_undo(
        coord, journal, split_op_id=" op-7 ", entity_uuid=None,
        namespace="tenant-a", execute="true",
    )
    assert preview["status"] == "preview"
    assert coord.calls[-1] == {
        "kind": "undo_split", "split_op_id": "op-7", "namespace": "tenant-a", "execute": False,
    }
    done = request_undo(
        coord, journal, split_op_id="op-7", entity_uuid=None,
        namespace="tenant-a", execute=True,
    )
    assert done["status"] == "undone"
    assert coord.calls[-1]["execute"] is True
    assert journal.calls == []


def test_request_undo_without_op_id_lists_only_this_silos_splits() -> None:
    journal = _FakeJournal([
        _row("op-a", "new-a", "tenant-a"),
        _row("op-b", "new-b", "tenant-b"),
        _row("op-malformed", "new-m", "tenant-a", raw="not json"),
        _row("op-list", "new-l", "tenant-a", raw="[]"),
        _row("op-default", "new-d", None),
    ])
    result = request_undo(
        None, journal, split_op_id="", entity_uuid="orig-1",
        namespace="tenant-a", execute=True,
    )
    assert result == {
        "status": "refused", "reason": "op_id_required",
        "details": {"splits": [
            {"op_id": "op-a", "new_uuid": "new-a", "state": "COMMITTED"},
        ]},
    }
    assert journal.calls == [["orig-1"]]


def test_request_undo_hides_another_silos_splits_as_not_found() -> None:
    journal = _FakeJournal([_row("op-a", "new-a", "tenant-a")])
    result = request_undo(
        None, journal, split_op_id="", entity_uuid="orig-1",
        namespace="tenant-b", execute=True,
    )
    assert result == {"status": "refused", "reason": "not_found", "details": {}}


def test_request_undo_unscoped_lists_standing_splits_and_no_rows_is_not_found() -> None:
    journal = _FakeJournal([_row("op-a", "new-a", "tenant-a"), _row("op-b", "new-b", None)])
    listed = request_undo(
        None, journal, split_op_id="", entity_uuid="orig-1", namespace=None, execute=False,
    )
    assert [item["op_id"] for item in listed["details"]["splits"]] == ["op-a", "op-b"]
    empty = _FakeJournal([])
    assert request_undo(
        None, empty, split_op_id="", entity_uuid="orig-1", namespace=None, execute=False,
    ) == {"status": "refused", "reason": "not_found", "details": {}}
    assert request_undo(
        None, empty, split_op_id="", entity_uuid="", namespace=None, execute=False,
    ) == {"status": "refused", "reason": "invalid_argument", "details": {}}


# --------------------------------------------------------------------------- runtime ops


def _runtime(built):
    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.domain.session import new_session

    return RuntimeProvider(built, new_session("u"))


@pytest.mark.unit
def test_ops_declare_namespace_and_optional_undo_args_on_every_surface() -> None:
    from menhir.core.backend_protocol_temporal import TemporalBackend

    for method in (
        TemporalBackend.request_entity_split,
        BackendClient.request_entity_split,
    ):
        params = inspect.signature(method).parameters
        assert params["namespace"].default is None
        assert params["execute"].default is False
    for method in (
        TemporalBackend.request_entity_split_undo,
        BackendClient.request_entity_split_undo,
    ):
        params = inspect.signature(method).parameters
        assert params["namespace"].default is None
        assert params["entity_uuid"].default is None
        assert params["execute"].default is False


@pytest.mark.unit
def test_backend_ops_are_registered_operator_tier() -> None:
    from menhir.api.routes_support_admin import (
        _BACKEND_METHODS,
        _OP_TIER_OPERATOR,
        _required_tier_for_operation,
    )

    assert {"request_entity_split", "request_entity_split_undo"} <= _BACKEND_METHODS
    assert {"request_entity_split", "request_entity_split_undo"} <= _OP_TIER_OPERATOR
    for op in ("request_entity_split", "request_entity_split_undo"):
        assert _required_tier_for_operation(op) == "operator"


@pytest.mark.asyncio
async def test_client_sends_namespace_and_entity_uuid_only_when_set() -> None:
    client = BackendClient.__new__(BackendClient)
    client._request = AsyncMock(return_value={})  # type: ignore[method-assign]
    await client.request_entity_split(
        "e-1", episode_uuids=["ep-1"], new_name="n", execute=False,
    )
    await client.request_entity_split(
        "e-1", episode_uuids=["ep-1"], new_name="n", namespace="tenant-a", execute=True,
    )
    await client.request_entity_split_undo("op-1")
    await client.request_entity_split_undo(
        "op-1", entity_uuid="e-1", namespace="tenant-a", execute=True,
    )
    payloads = [(c.args[0], c.args[1]) for c in client._request.await_args_list]
    assert payloads[0] == ("request_entity_split", {
        "entity_uuid": "e-1", "episode_uuids": ["ep-1"], "new_name": "n", "execute": False,
    })
    assert payloads[1][1]["namespace"] == "tenant-a" and payloads[1][1]["execute"] is True
    assert payloads[2] == ("request_entity_split_undo", {"split_op_id": "op-1", "execute": False})
    assert payloads[3][1] == {
        "split_op_id": "op-1", "entity_uuid": "e-1", "namespace": "tenant-a", "execute": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("execute", ["false", 1, 0, None])
async def test_runtime_rejects_non_bool_execute_for_both_ops(execute) -> None:
    runtime = _runtime(SimpleNamespace(graph_adapter=object()))
    split = await runtime.request_entity_split(
        "e-1", episode_uuids=["ep-1"], new_name="n", execute=execute,
    )
    undo = await runtime.request_entity_split_undo("op-1", execute=execute)
    expected = {"status": "refused", "reason": "invalid_argument", "details": {}}
    assert split == expected and undo == expected


@pytest.mark.asyncio
async def test_runtime_split_delegates_with_resolved_namespace(monkeypatch) -> None:
    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.services import entity_split_service as svc

    captured: dict = {}
    coordinator, client = object(), object()

    async def fake_split(coord, graphiti_client, **kwargs):
        captured.update(
            coordinator=coord, graphiti_client=graphiti_client, **kwargs
        )
        return {"status": "preview"}

    monkeypatch.setattr(svc, "request_split", fake_split)
    monkeypatch.setattr(
        RuntimeProvider, "_split_coordinator_for", lambda _self, _adapter: coordinator
    )
    adapter = object()
    runtime = _runtime(SimpleNamespace(graph_adapter=adapter, graphiti_client=client))
    out = await runtime.request_entity_split(
        "e-1", episode_uuids=["ep-1"], new_name="n", namespace="", execute=True,
    )
    assert out == {"status": "preview"}
    assert captured["coordinator"] is coordinator and captured["graphiti_client"] is client
    assert captured["entity_uuid"] == "e-1" and captured["episode_uuids"] == ["ep-1"]
    assert captured["new_name"] == "n" and captured["namespace"] == "default"
    assert captured["execute"] is True and captured["off_loop"] == runtime._off_loop


@pytest.mark.asyncio
async def test_runtime_undo_delegates_through_off_loop(monkeypatch, tmp_path) -> None:
    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.services import entity_split_service as svc

    captured: dict = {}
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    coordinator = SimpleNamespace(journal=journal)

    def fake_undo(coord, passed_journal, **kwargs):
        captured.update(coordinator=coord, journal=passed_journal, **kwargs)
        return {"status": "preview"}

    monkeypatch.setattr(svc, "request_undo", fake_undo)
    monkeypatch.setattr(
        RuntimeProvider, "_split_coordinator_for", lambda _self, _adapter: coordinator
    )
    runtime = _runtime(SimpleNamespace(graph_adapter=object()))
    out = await runtime.request_entity_split_undo(
        "op-1", entity_uuid="e-1", namespace="tenant-a", execute=True,
    )
    assert out == {"status": "preview"}
    assert captured["coordinator"] is coordinator and captured["journal"] is journal
    assert captured["split_op_id"] == "op-1" and captured["entity_uuid"] == "e-1"
    assert captured["namespace"] == "tenant-a" and captured["execute"] is True


@pytest.mark.unit
@pytest.mark.parametrize("history", [True, False])
def test_split_coordinator_caches_and_uses_the_scheduler_history_flag(
    monkeypatch, tmp_path, history
) -> None:
    import menhir.infrastructure.graph_operations as go
    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.domain.session import new_session

    journal = GraphOperationsJournal(db_path=tmp_path / f"history-{history}.db")
    monkeypatch.setattr(go, "GraphOperationsJournal", lambda *a, **k: journal)

    class _Adapter:
        def __init__(self):
            self.histories = []
            self.scalar = object()

        def scalar_state_service(self, *, scalar_history_enabled=False):
            self.histories.append(scalar_history_enabled)
            return self.scalar

    adapter = _Adapter()
    built = SimpleNamespace(
        graph_adapter=adapter,
        settings=SimpleNamespace(personal_memory_scalar_history_enabled=history),
    )
    runtime = RuntimeProvider(built, new_session("u"))
    first = runtime._split_coordinator_for(adapter)
    second = runtime._split_coordinator_for(adapter)
    assert first is second and isinstance(first, SplitCoordinator)
    assert first.scalar_state is adapter.scalar
    assert adapter.histories == [history]
    assert first.journal.db_path == journal.db_path


# --------------------------------------------------------------------------- REST dispatch


class _PinSplitBackend:
    """Signatures match RuntimeProvider's, which the dispatch inspects."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def request_entity_split(
        self, entity_uuid, *, episode_uuids, new_name, namespace=None, execute=False
    ):
        self.calls.append((
            "request_entity_split",
            {"entity_uuid": entity_uuid, "episode_uuids": episode_uuids,
             "new_name": new_name, "namespace": namespace, "execute": execute},
        ))
        return {"status": "preview"}

    async def request_entity_split_undo(
        self, split_op_id, *, entity_uuid=None, namespace=None, execute=False
    ):
        self.calls.append((
            "request_entity_split_undo",
            {"split_op_id": split_op_id, "entity_uuid": entity_uuid,
             "namespace": namespace, "execute": execute},
        ))
        return {"status": "preview"}


class _Session:
    session_id = "sess-split"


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
        logger=logging.getLogger("menhir.test.entity_split"),
    )


@pytest.mark.unit
def test_fake_matches_the_real_split_op_signatures() -> None:
    from menhir.core.backend_impl import RuntimeProvider

    for op in ("request_entity_split", "request_entity_split_undo"):
        assert (
            list(inspect.signature(getattr(RuntimeProvider, op)).parameters)
            == list(inspect.signature(getattr(_PinSplitBackend, op)).parameters)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("request_entity_split", {
            "entity_uuid": "e-1", "episode_uuids": ["ep-1"], "new_name": "n",
            "execute": False, "namespace": "tenant-b",
        }),
        ("request_entity_split", {
            "entity_uuid": "e-1", "episode_uuids": ["ep-1"], "new_name": "n",
            "execute": False,
        }),
        ("request_entity_split_undo", {
            "split_op_id": "op-1", "namespace": "tenant-b", "execute": False,
        }),
        ("request_entity_split_undo", {"split_op_id": "op-1", "execute": False}),
    ],
)
async def test_dispatch_forces_the_pinned_silo_onto_both_ops(monkeypatch, op, body) -> None:
    from menhir.api import routes_handlers

    monkeypatch.setattr(routes_handlers, "get_pinned_namespace", lambda: "tenant-a")
    backend = _PinSplitBackend()
    await _dispatch(backend, op, body)
    assert backend.calls[0][1]["namespace"] == "tenant-a"


def test_embed_timeout_constant_matches_the_shared_default() -> None:
    from menhir.services import candidate_service

    assert candidate_service._EMBED_TIMEOUT_S == EMBED_TIMEOUT_S < 30.0
