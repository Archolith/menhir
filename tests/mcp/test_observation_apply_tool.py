"""Apply tool: validated observations reach the backend exactly once per upload."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from menhir.mcp.telemetry.tracker import McpToolRefusal
import menhir.mcp.tools.ingest.observation_staging as observation_staging
from menhir.mcp.tools.ingest import snapshot_staging
from menhir.mcp.tools.ingest.observation_staging import (
    ApplyProjectObservationTool,
    BeginProjectObservationTool,
    PutProjectObservationChunkTool,
)
from menhir.snapshot.observation import (
    ObservationError,
    ProjectScanResult,
    encode_observation,
    observation_contract,
)

pytestmark = pytest.mark.asyncio

HOST_LABEL = "test-host"
ROOT_PATH = "/srv/demo"
SCAN_STARTED_AT = 1_700_000_000_000_000_000
APPLIED = {
    "applied": True,
    "outcome": "applied",
    "project_id": "proj-1",
    "scan_generation": 7,
    "counts": {"files": 3},
}


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("MENHIR_SNAPSHOT_RECEIVE_MODE", "receive")
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path))
    session = SimpleNamespace(user_id="owner")
    monkeypatch.setattr(snapshot_staging, "get_mcp_session", lambda: session)
    return session


async def test_cancel_during_apply_claim_clears_claim_and_retry_applies_once(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _payload = await _validated_upload()
    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    real_sweep = observation_staging.StagingReceiver.sweep

    def blocking_sweep(receiver: Any) -> dict[str, int]:
        entered.set()
        assert release.wait(timeout=10)
        return real_sweep(receiver)

    monkeypatch.setattr(observation_staging.StagingReceiver, "sweep", blocking_sweep)

    task = asyncio.create_task(tool.endpoint(upload_id))
    assert await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake.calls == []
    assert _record(tmp_path, upload_id).get("apply") is None
    assert (_staging_dir(tmp_path, upload_id) / "blob").exists()

    out = json.loads(await tool.endpoint(upload_id))

    assert out["applied"] is True
    assert len(fake.calls) == 1


async def test_cancel_during_decode_clears_claim_and_retry_applies_once(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _payload = await _validated_upload()
    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    real_decode = observation_staging.decode_observation

    def blocking_decode(payload: bytes) -> dict[str, Any]:
        entered.set()
        assert release.wait(timeout=10)
        return real_decode(payload)

    monkeypatch.setattr(observation_staging, "decode_observation", blocking_decode)

    task = asyncio.create_task(tool.endpoint(upload_id))
    assert await asyncio.to_thread(entered.wait, 10)
    assert _record(tmp_path, upload_id)["apply"]["status"] == "applying"
    task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake.calls == []
    assert _record(tmp_path, upload_id).get("apply") is None
    assert (_staging_dir(tmp_path, upload_id) / "blob").exists()

    out = json.loads(await tool.endpoint(upload_id))

    assert out["applied"] is True
    assert len(fake.calls) == 1


async def test_cancel_scope_during_decode_does_not_dispatch(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _ = await _validated_upload()
    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)
    loop = asyncio.get_running_loop()
    decode = observation_staging.decode_observation
    scope = anyio.CancelScope()
    cancel_ran = threading.Event()

    def cancel_on_loop() -> None:
        scope.cancel()
        cancel_ran.set()

    def cancel_during_decode(payload: bytes) -> dict[str, Any]:
        loop.call_soon_threadsafe(cancel_on_loop)
        # Required because Python 3.13 hands over an already finished thread without a loop pass,
        # so a cancel that is only queued would land after the apply is dispatched.
        assert cancel_ran.wait(timeout=10)
        return decode(payload)

    with monkeypatch.context() as patch:
        patch.setattr(observation_staging, "decode_observation", cancel_during_decode)
        with scope:
            await tool.endpoint(upload_id)

    assert scope.cancel_called
    assert fake.calls == []
    assert _record(tmp_path, upload_id).get("apply") is None
    assert json.loads(await tool.endpoint(upload_id))["applied"] is True
    assert len(fake.calls) == 1


async def test_apply_in_progress_refuses_duplicate_while_backend_active(
    owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload_id, _payload = await _validated_upload()
    entered = asyncio.Event()
    release = asyncio.Event()
    fake = FakeBackend(entered=entered, release=release)
    tool = _tool(fake, monkeypatch)

    first = asyncio.create_task(tool.endpoint(upload_id))
    await asyncio.wait_for(entered.wait(), timeout=10)

    with pytest.raises(McpToolRefusal) as excinfo:
        await tool.endpoint(upload_id)

    assert excinfo.value.code == "observation.apply_in_progress"
    assert len(fake.calls) == 1

    release.set()
    out = json.loads(await first)

    assert out["applied"] is True
    assert len(fake.calls) == 1


async def test_cancel_while_backend_active_stores_outcome_once(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _payload = await _validated_upload()
    entered = asyncio.Event()
    release = asyncio.Event()
    fake = FakeBackend(entered=entered, release=release)
    tool = _tool(fake, monkeypatch)

    task = asyncio.create_task(tool.endpoint(upload_id))
    await asyncio.wait_for(entered.wait(), timeout=10)
    task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(fake.calls) == 1
    assert _record(tmp_path, upload_id)["apply"] == {"status": "applied", "result": APPLIED}
    assert not (_staging_dir(tmp_path, upload_id) / "blob").exists()

    repeat = json.loads(await tool.endpoint(upload_id))

    assert repeat["applied"] is True
    assert len(fake.calls) == 1


class FakeBackend:
    """Records apply calls; returns a canned verdict or raises a canned error.

    ``entered``/``release`` optionally hold the call inside the backend so a test can
    act while the apply is in flight.
    """

    def __init__(
        self,
        result: dict[str, Any] | None = None,
        exc: Exception | None = None,
        entered: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self.result = dict(APPLIED) if result is None else result
        self.exc = exc
        self.entered = entered
        self.release = release
        self.calls: list[dict[str, Any]] = []

    async def apply_project_observation(
        self,
        observation: dict[str, Any],
        *,
        host_label: str,
        root_path: str,
        name: str,
        scan_started_at: int,
        principal: str,
        upload_id: str,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "observation": observation,
                "host_label": host_label,
                "root_path": root_path,
                "name": name,
                "scan_started_at": scan_started_at,
                "principal": principal,
                "upload_id": upload_id,
            }
        )
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.exc is not None:
            raise self.exc
        return dict(self.result)


def _tool(fake: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> ApplyProjectObservationTool:
    tool = ApplyProjectObservationTool()
    monkeypatch.setattr(tool, "get_backend", lambda: fake)
    return tool


async def _begin(payload: bytes) -> str:
    contract = observation_contract()
    result = json.loads(
        await BeginProjectObservationTool().endpoint(
            "demo",
            len(payload),
            contract["schema"],
            contract["scanner"],
            contract["policy"],
            contract["languages"],
            HOST_LABEL,
            ROOT_PATH,
            SCAN_STARTED_AT,
        )
    )
    return result["upload_id"]


async def _put(upload_id: str, payload: bytes) -> None:
    await PutProjectObservationChunkTool().endpoint(
        upload_id,
        0,
        base64.b64encode(payload).decode("ascii"),
        len(payload),
        hashlib.sha256(payload).hexdigest(),
    )


async def _validated_upload() -> tuple[str, bytes]:
    payload = encode_observation(ProjectScanResult("demo", "", "unknown", ""))
    upload_id = await _begin(payload)
    await _put(upload_id, payload)
    return upload_id, payload


def _staging_dir(tmp_path: Path, upload_id: str) -> Path:
    return tmp_path / "observation-staging" / upload_id


def _record(tmp_path: Path, upload_id: str) -> dict[str, Any]:
    return json.loads((_staging_dir(tmp_path, upload_id) / "record.json").read_text())


async def test_apply_success_stores_result_drops_blob_and_is_idempotent(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _payload = await _validated_upload()
    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)

    out = json.loads(await tool.endpoint(upload_id))

    assert out == {
        "ok": True,
        "upload_id": upload_id,
        "applied": True,
        "outcome": "applied",
        "project_id": "proj-1",
        "scan_generation": 7,
    }
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["host_label"] == HOST_LABEL
    assert call["root_path"] == ROOT_PATH
    assert call["name"] == "demo"
    assert call["scan_started_at"] == SCAN_STARTED_AT
    assert call["principal"] == "owner"
    assert call["upload_id"] == upload_id
    assert not (_staging_dir(tmp_path, upload_id) / "blob").exists()
    assert _record(tmp_path, upload_id)["apply"] == {
        "status": "applied",
        "result": APPLIED,
    }

    repeat = json.loads(await tool.endpoint(upload_id))

    assert repeat == out
    assert len(fake.calls) == 1


async def test_apply_non_owner_is_not_found(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _payload = await _validated_upload()
    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)
    owner.user_id = "other"

    with pytest.raises(McpToolRefusal) as excinfo:
        await tool.endpoint(upload_id)

    assert excinfo.value.code == "snapshot.upload.not_found"
    assert fake.calls == []
    assert (_staging_dir(tmp_path, upload_id) / "blob").exists()


async def test_apply_before_validation_is_refused(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = encode_observation(ProjectScanResult("demo", "", "unknown", ""))
    receiving_id = await _begin(payload)
    sealed_id, _payload = await _validated_upload()
    # Strip the validation marker: sealed, but never validated.
    record_path = _staging_dir(tmp_path, sealed_id) / "record.json"
    raw = json.loads(record_path.read_text())
    raw.pop("validated", None)
    raw.pop("validation_digest", None)
    record_path.write_text(json.dumps(raw))

    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)

    with pytest.raises(McpToolRefusal) as receiving_exc:
        await tool.endpoint(receiving_id)
    assert receiving_exc.value.code == "snapshot.upload.wrong_state"

    with pytest.raises(McpToolRefusal) as sealed_exc:
        await tool.endpoint(sealed_id)
    assert sealed_exc.value.code == "observation.not_validated"

    assert fake.calls == []
    assert (_staging_dir(tmp_path, sealed_id) / "blob").exists()
    assert _record(tmp_path, sealed_id).get("apply") is None


async def test_apply_failed_record_is_refused(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = b"not an observation payload"
    upload_id = await _begin(payload)
    with pytest.raises(McpToolRefusal):
        await _put(upload_id, payload)
    assert _record(tmp_path, upload_id)["state"] == "FAILED"

    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)

    with pytest.raises(McpToolRefusal) as excinfo:
        await tool.endpoint(upload_id)

    assert excinfo.value.code == "snapshot.upload.wrong_state"
    assert fake.calls == []


async def test_apply_refusal_drops_blob_and_is_idempotent(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _payload = await _validated_upload()
    refused = {
        "applied": False,
        "code": "observation.conflict",
        "message": "Conflicting observation.",
    }
    fake = FakeBackend(result=refused)
    tool = _tool(fake, monkeypatch)

    with pytest.raises(McpToolRefusal) as excinfo:
        await tool.endpoint(upload_id)

    assert excinfo.value.code == "observation.conflict"
    assert str(excinfo.value) == "Conflicting observation."
    assert not (_staging_dir(tmp_path, upload_id) / "blob").exists()
    assert _record(tmp_path, upload_id)["apply"] == {
        "status": "refused",
        "result": refused,
    }

    with pytest.raises(McpToolRefusal) as repeat_exc:
        await tool.endpoint(upload_id)

    assert repeat_exc.value.code == "observation.conflict"
    assert len(fake.calls) == 1


async def test_backend_exception_clears_applying_and_leaves_blob(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _payload = await _validated_upload()
    fake = FakeBackend(exc=RuntimeError("backend boom"))
    tool = _tool(fake, monkeypatch)

    with pytest.raises(RuntimeError, match="backend boom"):
        await tool.endpoint(upload_id)

    assert (_staging_dir(tmp_path, upload_id) / "blob").exists()
    assert _record(tmp_path, upload_id).get("apply") is None

    fake.exc = None
    out = json.loads(await tool.endpoint(upload_id))

    assert out["applied"] is True
    assert len(fake.calls) == 2


async def test_apply_decodes_off_the_event_loop(
    owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload_id, _payload = await _validated_upload()
    tool = _tool(FakeBackend(), monkeypatch)
    threads: list[int] = []
    real = observation_staging.decode_observation

    def recording(payload: bytes) -> dict[str, Any]:
        threads.append(threading.get_ident())
        return real(payload)

    monkeypatch.setattr(observation_staging, "decode_observation", recording)

    await tool.endpoint(upload_id)

    assert len(threads) == 1
    assert threads[0] != threading.get_ident()


async def test_apply_invalid_observation_refuses_off_the_event_loop(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload_id, _payload = await _validated_upload()
    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)
    threads: list[int] = []

    def failing(payload: bytes) -> dict[str, Any]:
        threads.append(threading.get_ident())
        raise ObservationError("observation.invalid")

    monkeypatch.setattr(observation_staging, "decode_observation", failing)

    with pytest.raises(McpToolRefusal) as excinfo:
        await tool.endpoint(upload_id)

    assert excinfo.value.code == "observation.invalid"
    assert threads and threads[0] != threading.get_ident()
    assert fake.calls == []


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"host_label": "Bad_Host"}, "observation.host_label"),
        ({"host_label": ""}, "observation.host_label"),
        ({"root_path": ""}, "observation.root_path"),
        ({"root_path": "x" * 1025}, "observation.root_path"),
        ({"root_path": "/srv/demo\n"}, "observation.root_path"),
        ({"name": "bad name"}, "observation.name"),
        ({"name": ".."}, "observation.name"),
        ({"name": "a/b"}, "observation.name"),
        ({"scan_started_at": 0}, "observation.scan_started_at"),
        ({"scan_started_at": -5}, "observation.scan_started_at"),
        ({"scan_started_at": "1700000000000000000"}, "observation.scan_started_at"),
        ({"scan_started_at": True}, "observation.scan_started_at"),
    ],
)
async def test_begin_refuses_bad_envelope_without_reserving(
    owner, tmp_path: Path, overrides: dict[str, Any], code: str
) -> None:
    contract = observation_contract()
    kwargs: dict[str, Any] = {
        "project_key": "demo",
        "declared_bytes": 10,
        "schema": contract["schema"],
        "scanner": contract["scanner"],
        "policy": contract["policy"],
        "languages": contract["languages"],
        "host_label": HOST_LABEL,
        "root_path": ROOT_PATH,
        "scan_started_at": SCAN_STARTED_AT,
    }
    kwargs.update(overrides)

    with pytest.raises(McpToolRefusal) as excinfo:
        await BeginProjectObservationTool().endpoint(**kwargs)

    assert excinfo.value.code == code
    assert not (tmp_path / "observation-staging").exists()


async def test_a_pinned_caller_in_another_namespace_cannot_read_abort_put_or_apply(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """W17: same principal, namespace B pinned; namespace A's observation upload is not found."""
    from menhir.mcp.tools.ingest.observation_staging import (
        AbortProjectObservationTool,
        GetProjectObservationStatusTool,
    )

    payload = encode_observation(ProjectScanResult("demo", "", "unknown", ""))
    contract = observation_contract()
    upload_id = json.loads(
        await BeginProjectObservationTool().endpoint(
            "demo", len(payload), contract["schema"], contract["scanner"], contract["policy"],
            contract["languages"], HOST_LABEL, ROOT_PATH, SCAN_STARTED_AT, namespace="silo-a",
        )
    )["upload_id"]
    await _put(upload_id, payload)
    fake = FakeBackend()
    apply_tool = _tool(fake, monkeypatch)

    monkeypatch.setattr(snapshot_staging, "get_pinned_namespace", lambda: "silo-b", raising=False)
    for call in (
        GetProjectObservationStatusTool().endpoint(upload_id),
        AbortProjectObservationTool().endpoint(upload_id),
        PutProjectObservationChunkTool().endpoint(
            upload_id, 0, base64.b64encode(payload).decode("ascii"), len(payload),
            hashlib.sha256(payload).hexdigest(),
        ),
        apply_tool.endpoint(upload_id),
    ):
        with pytest.raises(McpToolRefusal) as excinfo:
            await call
        assert excinfo.value.code == "snapshot.upload.not_found"
    assert fake.calls == []
    assert (_staging_dir(tmp_path, upload_id) / "blob").exists()
    assert _record(tmp_path, upload_id)["state"] == "SEALED"

    monkeypatch.setattr(snapshot_staging, "get_pinned_namespace", lambda: "silo-a", raising=False)
    applied = json.loads(await apply_tool.endpoint(upload_id))
    assert applied["applied"] is True
    assert len(fake.calls) == 1
    assert _record(tmp_path, upload_id)["namespace"] == "silo-a"


@pytest.mark.parametrize("applied", [True, False])
async def test_status_and_final_chunk_replay_preserve_outcome(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, applied: bool
) -> None:
    uid, payload = await _validated_upload()
    fake = FakeBackend(result=APPLIED if applied else {
        "applied": False, "code": "observation.conflict", "message": "Conflict."
    })
    tool = _tool(fake, monkeypatch)

    async def apply() -> None:
        if applied:
            assert json.loads(await tool.endpoint(uid))["applied"] is True
        else:
            with pytest.raises(McpToolRefusal) as exc:
                await tool.endpoint(uid)
            assert exc.value.code == "observation.conflict"

    await apply()
    saved = _record(tmp_path, uid)
    status = await observation_staging.GetProjectObservationStatusTool().endpoint(uid)
    assert json.loads(status)["state"] == "VALIDATED"
    await _put(uid, payload)
    with pytest.raises(McpToolRefusal) as exc:
        await _put(uid, bytes(len(payload)))
    assert exc.value.code == "observation.chunk"
    assert _record(tmp_path, uid) == saved
    await apply()
    assert len(fake.calls) == 1


async def test_status_overlapping_apply_does_not_fail_published_record(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    uid, _ = await _validated_upload()
    fake = FakeBackend()
    tool = _tool(fake, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    validate = observation_staging._validate_sealed_payload

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return validate(*args, **kwargs)

    monkeypatch.setattr(observation_staging, "_validate_sealed_payload", paused)
    status = asyncio.create_task(observation_staging.GetProjectObservationStatusTool().endpoint(uid))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        result = await tool.endpoint(uid)
    finally:
        release.set()
    assert json.loads(await status)["state"] == "VALIDATED"
    assert _record(tmp_path, uid)["apply"]["status"] == "applied"
    assert await tool.endpoint(uid) == result
    assert len(fake.calls) == 1


@pytest.mark.parametrize("applied", [True, False])
async def test_abort_cannot_override_a_claim_or_a_stored_verdict(
    owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, applied: bool
) -> None:
    uid, _ = await _validated_upload()
    entered, release = asyncio.Event(), asyncio.Event()
    fake = FakeBackend(
        result=APPLIED if applied else {
            "applied": False, "code": "observation.conflict", "message": "Conflict."
        },
        entered=entered,
        release=release,
    )
    tool = _tool(fake, monkeypatch)
    abort = observation_staging.AbortProjectObservationTool()
    task = asyncio.create_task(tool.endpoint(uid))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        claim = _record(tmp_path, uid)
        with pytest.raises(McpToolRefusal) as exc:
            await abort.endpoint(uid)
        assert exc.value.code == "observation.apply_in_progress"
        assert _record(tmp_path, uid) == claim
        assert (_staging_dir(tmp_path, uid) / "blob").exists()
    finally:
        release.set()
        if applied:
            assert json.loads(await task)["applied"] is True
        else:
            with pytest.raises(McpToolRefusal) as refused:
                await task
            assert refused.value.code == "observation.conflict"

    saved = _record(tmp_path, uid)
    with pytest.raises(McpToolRefusal) as finished:
        await abort.endpoint(uid)
    assert finished.value.code == "observation.apply_finished"
    assert _record(tmp_path, uid) == saved
    assert len(fake.calls) == 1
