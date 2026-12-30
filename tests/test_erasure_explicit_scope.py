"""Preserve an explicit default silo through erasure and replay."""

import json
from unittest.mock import AsyncMock, Mock

import pytest

from menhir.core import backend_runtime_data_ops_admin as admin
from menhir.core.backend_client_ops_queue import BackendQueueMemoryMixin
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.erasure_request import read_request

pytestmark = [pytest.mark.unit]
TARGET = "c6eac00e-2bd4-497d-81b3-1fd3bc50a2da"


@pytest.mark.parametrize("scope", ["", "   ", "default"])
def test_explicit_default_refuses_foreign_target_before_prepare(scope, tmp_path):
    adapter = Mock()
    adapter.erase_target_namespace_keys.return_value = ["other"]
    db = tmp_path / "telemetry.db"
    coord = ErasureCoordinator(adapter, GraphOperationsJournal(db_path=db), ErasureSubjectStore(db_path=db))
    outcome = coord.erase_memory(TARGET, caller_namespace=scope)
    assert outcome["incomplete_reasons"] == ["foreign_target"]
    adapter.episodic_twin_uuids.assert_not_called()


@pytest.mark.parametrize("scope, expected", [(None, None), ("", "default"), (" team ", "team")])
def test_replay_scope(scope, expected):
    row = {
        "target_key": None,
        "target_uuid": TARGET,
        "request_json": json.dumps(
            {"targets": [TARGET], "caller_namespace": scope, "namespace": None}
        ),
    }
    assert read_request(row, set()).caller_namespace == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("scope, pin, expected", [(None, "", None), ("", "", "default"), ("", "team", "team")])
async def test_remote_erase_scope(monkeypatch, scope, pin, expected):
    monkeypatch.setattr(admin, "pinned_namespace", lambda: pin)
    runtime = Mock()
    runtime._require_own_memory = AsyncMock()
    runtime._off_loop = AsyncMock(return_value={})

    async def dispatch(operation, payload):
        assert operation == "erase_memory"
        return await admin.NamespaceMemoryAdminMixin.erase_memory(runtime, **payload)

    client = Mock()
    client._request = dispatch
    await BackendQueueMemoryMixin.erase_memory(client, TARGET, namespace=scope)
    assert runtime._off_loop.await_args.kwargs["caller_namespace"] == expected
