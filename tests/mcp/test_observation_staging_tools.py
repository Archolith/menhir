"""The metadata receiver is isolated from archives and only acknowledges decoded observations."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from menhir.infrastructure.project_scanner import ProjectScanResult
from menhir.mcp.contracts import assert_tool_scopes_declared, validate_tool_metadata
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools import ALL_TOOLS, registered_tools
from menhir.mcp.tools.ingest import snapshot_staging
from menhir.mcp.tools.ingest.observation_staging import (
    OBSERVATION_STAGING_TOOLS,
    AbortProjectObservationTool,
    BeginProjectObservationTool,
    GetProjectObservationStatusTool,
    PutProjectObservationChunkTool,
)
from menhir.snapshot.observation import MAX_OBSERVATION_BYTES, encode_observation
from menhir.snapshot.protocol import sha256_hex

pytestmark = pytest.mark.unit


@pytest.fixture
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MENHIR_SNAPSHOT_RECEIVE_MODE", "receive")
    session = SimpleNamespace(user_id="owner")
    monkeypatch.setattr(snapshot_staging, "get_mcp_session", lambda: session)
    return session


async def _begin(payload: bytes, size: int | None = None) -> str:
    result = json.loads(
        await BeginProjectObservationTool().endpoint("demo", len(payload), 1, size)
    )
    assert result["observation_schema"] == 1
    assert result["state"] == "RECEIVING"
    return result["upload_id"]


async def _put(upload_id: str, payload: bytes, index: int = 0) -> dict:
    return json.loads(
        await PutProjectObservationChunkTool().endpoint(
            upload_id,
            index,
            base64.b64encode(payload).decode(),
            len(payload),
            sha256_hex(payload),
        )
    )


async def test_registration_and_runtime_guard(
    owner: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert_tool_scopes_declared(OBSERVATION_STAGING_TOOLS)
    validate_tool_metadata(OBSERVATION_STAGING_TOOLS)
    assert set(OBSERVATION_STAGING_TOOLS).isdisjoint(ALL_TOOLS)
    assert set(OBSERVATION_STAGING_TOOLS).issubset(registered_tools())
    for cls in OBSERVATION_STAGING_TOOLS:
        assert cls.required_tier == "operator" and cls.oauth_scopes == ("menhir:admin",)
    monkeypatch.setenv("MENHIR_SNAPSHOT_RECEIVE_MODE", "off")
    assert set(OBSERVATION_STAGING_TOOLS).isdisjoint(registered_tools())
    with pytest.raises(McpToolRefusal, match="disabled"):
        await _begin(b"a")


@pytest.mark.parametrize(
    "schema,length,size",
    [
        (2, 1, None),
        (1, 0, None),
        (1, MAX_OBSERVATION_BYTES + 1, None),
        (1, 1, 0),
        (1, 4097, 1),
    ],
)
async def test_bad_request_never_reserves(
    owner: SimpleNamespace,
    tmp_path: Path,
    schema: int,
    length: int,
    size: int | None,
) -> None:
    with pytest.raises(McpToolRefusal):
        await BeginProjectObservationTool().endpoint("p", length, schema, size)
    assert not (tmp_path / "observation-staging").exists()


async def test_out_of_order_resume_validation_and_abort(
    owner: SimpleNamespace, tmp_path: Path
) -> None:
    payload = encode_observation(ProjectScanResult("demo", "", "", ""))
    size = len(payload) - 2
    uid = await _begin(payload, size)
    status = GetProjectObservationStatusTool()
    assert (await _put(uid, payload[size:], 1))["missing_chunks"] == [0]
    assert (await _put(uid, payload[size:], 1))["received_bytes"] == 2
    assert (await _put(uid, payload[:size]))["state"] == "VALIDATED"
    assert (await _put(uid, payload[:size]))["state"] == "VALIDATED"
    with pytest.raises(McpToolRefusal, match="unchanged"):
        await _put(uid, b"X" * size)
    assert json.loads(await status.endpoint(uid))["state"] == "VALIDATED"
    blob = tmp_path / "observation-staging" / uid / "blob"
    assert blob.read_bytes() == payload
    blob.write_bytes(payload[:-1])
    with pytest.raises(McpToolRefusal, match="validation failed"):
        await status.endpoint(uid)
    assert (
        json.loads(await AbortProjectObservationTool().endpoint(uid))["state"]
        == "ABORTED"
    )
    assert not blob.exists()


async def test_owner_and_archive_isolation(owner: SimpleNamespace) -> None:
    uid = await _begin(b"a")
    legacy = json.loads(
        await snapshot_staging.BeginProjectSnapshotTool().endpoint("p", 1)
    )
    with pytest.raises(McpToolRefusal, match="no such upload"):
        await GetProjectObservationStatusTool().endpoint(legacy["upload_id"])
    with pytest.raises(McpToolRefusal, match="no such upload"):
        await snapshot_staging.GetProjectSnapshotStatusTool().endpoint(uid)
    owner.user_id = "other"
    with pytest.raises(McpToolRefusal, match="no such upload"):
        await _put(uid, b"a")
    with pytest.raises(McpToolRefusal, match="no such upload"):
        await GetProjectObservationStatusTool().endpoint(uid)
    with pytest.raises(McpToolRefusal, match="no such upload"):
        await AbortProjectObservationTool().endpoint(uid)


async def test_malformed_observations_never_validate_or_leak(
    owner: SimpleNamespace,
) -> None:
    payload = b"PK\x03\x04private-file"
    uid = await _begin(payload)
    with pytest.raises(McpToolRefusal) as error:
        await _put(uid, payload[:-1])
    assert error.value.code == "observation.chunk"
    with pytest.raises(McpToolRefusal) as error:
        await _put(uid, payload)
    assert error.value.code == "observation.invalid"
    assert "private-file" not in str(error.value)
    with pytest.raises(McpToolRefusal, match="validation failed"):
        await GetProjectObservationStatusTool().endpoint(uid)
    assert PutProjectObservationChunkTool().call_payload(
        data_b64="secret",
        digest="secret",
        upload_id="secret",
        index=0,
    ) == {"index": 0}
