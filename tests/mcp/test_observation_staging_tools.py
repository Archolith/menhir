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
import menhir.mcp.tools.ingest.observation_staging as observation_staging
from menhir.snapshot.observation import (
    decode_observation,
    encode_observation,
    observation_contract,
)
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
    contract = observation_contract()
    result = json.loads(
        await BeginProjectObservationTool().endpoint(
            "demo",
            len(payload),
            contract["schema"],
            contract["scanner"],
            contract["policy"],
            contract["languages"],
            "test-host",
            "/srv/demo",
            1_700_000_000_000_000_000,
            chunk_bytes=size,
        )
    )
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
        assert cls.required_tier == "agent" and cls.oauth_scopes == ("menhir:write",)
    monkeypatch.setenv("MENHIR_SNAPSHOT_RECEIVE_MODE", "off")
    assert set(OBSERVATION_STAGING_TOOLS).isdisjoint(registered_tools())
    with pytest.raises(McpToolRefusal, match="disabled"):
        await _begin(b"a")


@pytest.mark.parametrize(
    "schema,length,size",
    [
        (2, 1, None),
        (1, 0, None),
        (1, -1, None),
        (1, 1, 0),
        (1, 1, -1),
    ],
)
async def test_bad_request_never_reserves(owner, tmp_path, schema, length, size):
    contract = observation_contract()
    with pytest.raises(McpToolRefusal):
        await BeginProjectObservationTool().endpoint(
            "p",
            length,
            schema,
            contract["scanner"],
            contract["policy"],
            contract["languages"],
            "test-host",
            "/srv/demo",
            1_700_000_000_000_000_000,
            chunk_bytes=size,
        )
    assert not (tmp_path / "observation-staging").exists()


@pytest.mark.parametrize(
    "kwarg,code,mismatched",
    [
        ("scanner", "observation.scanner_version", lambda contract: contract["scanner"] + 1),
        ("policy", "observation.policy_version", lambda contract: contract["policy"] + 1),
        (
            "languages",
            "observation.languages",
            lambda contract: "0" * len(contract["languages"]),
        ),
    ],
)
async def test_begin_negotiates_contract_before_reserving(owner, tmp_path, kwarg, code, mismatched):
    contract = observation_contract()
    kwargs = {
        "project_key": "p",
        "declared_bytes": 1,
        "schema": contract["schema"],
        "scanner": contract["scanner"],
        "policy": contract["policy"],
        "languages": contract["languages"],
        "host_label": "test-host",
        "root_path": "/srv/demo",
        "scan_started_at": 1_700_000_000_000_000_000,
    }
    kwargs[kwarg] = mismatched(contract)
    with pytest.raises(McpToolRefusal) as error:
        await BeginProjectObservationTool().endpoint(**kwargs)
    assert error.value.code == code
    assert not (tmp_path / "observation-staging").exists()


async def test_begin_requires_scanner_policy_languages_types(owner, tmp_path):
    contract = observation_contract()
    valid = {
        "project_key": "demo",
        "declared_bytes": 10,
        "schema": contract["schema"],
        "scanner": contract["scanner"],
        "policy": contract["policy"],
        "languages": contract["languages"],
        "host_label": "test-host",
        "root_path": "/srv/demo",
        "scan_started_at": 1_700_000_000_000_000_000,
    }
    for kwarg, bad, code in (
        ("scanner", "1", "observation.scanner_version"),
        ("policy", True, "observation.policy_version"),
        ("languages", 1, "observation.languages"),
    ):
        with pytest.raises(McpToolRefusal) as error:
            await BeginProjectObservationTool().endpoint(**{**valid, kwarg: bad})
        assert error.value.code == code
    assert not (tmp_path / "observation-staging").exists()


async def test_out_of_order_resume_validation_and_abort(owner, tmp_path):
    payload = encode_observation(ProjectScanResult("demo", "", "unknown", ""))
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
    owner.user_id = "other"
    with pytest.raises(McpToolRefusal, match="no such upload"):
        await _put(uid, b"a")
    with pytest.raises(McpToolRefusal, match="no such upload"):
        await GetProjectObservationStatusTool().endpoint(uid)
    with pytest.raises(McpToolRefusal, match="no such upload"):
        await AbortProjectObservationTool().endpoint(uid)


async def test_malformed_observations_fail_and_drop_blob(
    owner: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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

    blob = tmp_path / "observation-staging" / uid / "blob"
    record = json.loads(await GetProjectObservationStatusTool().endpoint(uid))
    assert record["state"] == "FAILED"
    assert record["failure_code"] == "observation.invalid"
    assert not blob.exists()

    # A terminal FAILED record is returned as-is; it is not re-decoded.
    calls: list[bytes] = []

    def counting(payload: bytes) -> object:
        calls.append(payload)
        return decode_observation(payload)

    monkeypatch.setattr(observation_staging, "decode_observation", counting)
    assert json.loads(await GetProjectObservationStatusTool().endpoint(uid))["state"] == "FAILED"
    assert calls == []


async def test_validation_is_cached_after_sealing(
    owner: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = encode_observation(ProjectScanResult("demo", "", "unknown", ""))
    uid = await _begin(payload)
    calls: list[bytes] = []

    def counting(payload: bytes) -> object:
        calls.append(payload)
        return decode_observation(payload)

    monkeypatch.setattr(observation_staging, "decode_observation", counting)

    result = await _put(uid, payload, 0)
    assert result["state"] == "VALIDATED"
    assert len(calls) == 1

    for _ in range(3):
        assert json.loads(await GetProjectObservationStatusTool().endpoint(uid))["state"] == "VALIDATED"
    assert len(calls) == 1

    # A byte-identical final-chunk replay is acknowledged without re-decoding.
    result = await _put(uid, payload, 0)
    assert result["state"] == "VALIDATED"
    assert len(calls) == 1


def test_status_tool_is_not_read_only() -> None:
    assert GetProjectObservationStatusTool.read_only_hint is False


async def test_an_observation_holding_a_credential_is_refused_by_name(
    owner: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#814 round 9: the sealed check says what is wrong, not "upgrade the scanner"."""
    from menhir.snapshot.observation import ObservationError

    payload = encode_observation(ProjectScanResult("demo", "", "unknown", ""))
    uid = await _begin(payload)

    def holds_secret(_payload: bytes) -> object:
        raise ObservationError("observation.secret")

    monkeypatch.setattr(observation_staging, "decode_observation", holds_secret)
    with pytest.raises(McpToolRefusal) as error:
        await _put(uid, payload)
    assert error.value.code == "observation.secret"
    assert "credential" in str(error.value)
    assert "upgrade" not in str(error.value)
