"""Staging upload state machine: chunk plan, orphans, races between uploader, sweep and apply.

States: RECEIVING -> SEALED (last chunk, or at begin for zero bytes); RECEIVING -> EXPIRED (idle
past the TTL, by sweep or lazily when the record is loaded); RECEIVING/SEALED -> ABORTED (abort);
RECEIVING -> FAILED (conflicting replay, lost bytes); any terminal -> removed (retention sweep).
EXPIRED, FAILED and ABORTED are final. The durable fact behind every transition is the
``os.replace`` of ``record.json``; each race below interleaves two actors at a point where the
unserialised code read a record and then wrote a stale copy of it.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from pathlib import Path

import pytest

import menhir.snapshot.receive as receive_module
from menhir.mcp.tools.ingest.observation_staging import _record_with_apply
from menhir.snapshot.protocol import SnapshotLimits, sha256_hex
from menhir.snapshot.receive import (
    ERR_CHUNK_CONFLICT,
    ERR_CHUNK_LENGTH,
    ERR_DISK_BUDGET,
    ERR_NOT_FOUND,
    ERR_SIZE,
    ERR_WRONG_STATE,
    ReceiveError,
    StagingQuotas,
    StagingReceiver,
    UploadState,
)

pytestmark = pytest.mark.unit

_LIMITS = SnapshotLimits(chunk_bytes=8, max_chunk_bytes=16, max_compressed_bytes=1 << 20)
_TTL = StagingQuotas().inactivity_ttl_s


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def receiver(tmp_path: Path, clock: FakeClock) -> StagingReceiver:
    return StagingReceiver(tmp_path / "staging", limits=_LIMITS, clock=clock)


def _put(receiver: StagingReceiver, upload_id: str, index: int, data: bytes, declared=None):
    return receiver.put_chunk(
        upload_id=upload_id, principal="alice", index=index,
        data_b64=base64.b64encode(data).decode("ascii"),
        declared_len=len(data) if declared is None else declared, digest=sha256_hex(data),
    )


def _begin(receiver: StagingReceiver, size: int = 16, **kwargs):
    return receiver.begin(principal="alice", project_key="p", declared_bytes=size, **kwargs)


# --- 053/055: chunks must follow the declared plan exactly ---------------------------------------


def test_a_chunk_larger_than_the_declared_total_is_refused(receiver: StagingReceiver) -> None:
    record = _begin(receiver, size=1)

    with pytest.raises(ReceiveError) as excinfo:
        _put(receiver, record.upload_id, 0, b"x" * 8)

    assert excinfo.value.code == ERR_CHUNK_LENGTH
    assert receiver.status(upload_id=record.upload_id, principal="alice").received_bytes == 0


def test_a_short_non_final_chunk_is_refused(receiver: StagingReceiver) -> None:
    record = _begin(receiver, size=16)

    with pytest.raises(ReceiveError) as excinfo:
        _put(receiver, record.upload_id, 0, b"abcd")

    assert excinfo.value.code == ERR_CHUNK_LENGTH


def test_the_final_chunk_must_be_exactly_the_remainder(receiver: StagingReceiver) -> None:
    record = _begin(receiver, size=12)
    _put(receiver, record.upload_id, 0, b"x" * 8)

    with pytest.raises(ReceiveError) as excinfo:
        _put(receiver, record.upload_id, 1, b"y" * 8)
    assert excinfo.value.code == ERR_CHUNK_LENGTH

    sealed = _put(receiver, record.upload_id, 1, b"y" * 4)
    assert sealed.state is UploadState.SEALED
    assert sealed.received_bytes == record.declared_bytes == 12


def test_the_encoded_length_is_checked_before_the_decode(
    receiver: StagingReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _begin(receiver, size=16)

    def forbidden(*_a, **_k):
        raise AssertionError("decoded a chunk whose encoded length was already wrong")

    monkeypatch.setattr(receive_module.base64, "b64decode", forbidden)

    with pytest.raises(ReceiveError) as excinfo:
        _put(receiver, record.upload_id, 0, b"abcd", declared=8)

    assert excinfo.value.code == ERR_CHUNK_LENGTH


# --- 054: the chunk plan is bounded --------------------------------------------------------------


def test_a_chunk_size_that_plans_too_many_chunks_is_refused(receiver: StagingReceiver) -> None:
    with pytest.raises(ReceiveError) as excinfo:
        _begin(receiver, size=8192, chunk_bytes=1)
    assert excinfo.value.code == ERR_SIZE

    at_the_bound = _begin(receiver, size=4096, chunk_bytes=1)
    assert at_the_bound.total_chunks == 4096


# --- 057: foreign and orphan directories --------------------------------------------------------


def test_a_non_hex_directory_under_the_root_crashes_neither_begin_nor_sweep(
    receiver: StagingReceiver,
) -> None:
    foreign = receiver.root / "NotAnUploadId"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("x", encoding="utf-8")
    os.utime(foreign / "keep.txt", (1, 1))
    os.utime(foreign, (1, 1))

    record = _begin(receiver)
    counts = receiver.sweep()

    assert record.state is UploadState.RECEIVING
    assert counts["orphans"] == 0
    assert (foreign / "keep.txt").exists(), "a directory that is not an upload is not ours to delete"


def test_orphan_bytes_without_a_record_still_count_against_the_disk_budget(
    tmp_path: Path, clock: FakeClock
) -> None:
    receiver = StagingReceiver(
        tmp_path / "staging", limits=_LIMITS, clock=clock,
        quotas=StagingQuotas(disk_budget_bytes=1000, max_staged_bytes_per_principal=1000),
    )
    orphan = receiver.root / ("a" * 32)
    orphan.mkdir()
    (orphan / "blob").write_bytes(b"z" * 600)

    with pytest.raises(ReceiveError) as excinfo:
        _begin(receiver, size=500)

    assert excinfo.value.code == ERR_DISK_BUDGET
    assert orphan.exists(), "inside the grace the orphan is kept and still counted"


def test_removal_deletes_the_blob_before_the_record(
    receiver: StagingReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If an unlink fails, the survivor must be the record (counted), not an uncounted blob."""
    record = _begin(receiver)
    directory = receiver.root / record.upload_id
    real_unlink = Path.unlink

    def blob_is_locked(self: Path, *args, **kwargs):
        if self.name == "blob":
            raise PermissionError("sharing violation")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", blob_is_locked)
    receiver._remove(record.upload_id)

    assert (directory / "record.json").exists()
    assert (directory / "blob").exists()


# --- 056: read-modify-write races ----------------------------------------------------------------


def _during_chunk_check(monkeypatch: pytest.MonkeyPatch, action) -> None:
    """Run `action` once, from inside put_chunk, after it loaded the record and before it wrote."""
    real = receive_module.sha256_hex
    fired = {"done": False}

    def hooked(data: bytes) -> str:
        if not fired["done"]:
            fired["done"] = True
            action()
        return real(data)

    monkeypatch.setattr(receive_module, "sha256_hex", hooked)


def _in_thread(target) -> threading.Thread:
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=0.3)  # a serialised actor is still waiting for the lock here
    return thread


def test_a_sweep_cannot_expire_a_record_while_put_chunk_is_writing_it(
    receiver: StagingReceiver, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _begin(receiver)
    issued_at = clock.now
    sweepers: list[threading.Thread] = []

    def sweep_after_the_ttl() -> None:
        clock.now = issued_at + _TTL  # the chunk below is activity at exactly the TTL boundary
        sweepers.append(_in_thread(lambda: receiver.sweep(now=issued_at + _TTL + 1)))

    _during_chunk_check(monkeypatch, sweep_after_the_ttl)

    updated = _put(receiver, record.upload_id, 0, b"x" * 8)
    sweepers[0].join(timeout=5)

    current = receiver.status(upload_id=record.upload_id, principal="alice")
    assert updated.state is UploadState.RECEIVING and current.state is UploadState.RECEIVING
    assert set(current.received) == {0}
    assert (receiver.root / record.upload_id / "blob").exists()


def test_two_chunks_in_flight_do_not_lose_each_others_receipt(
    receiver: StagingReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _begin(receiver, size=24)
    others: list[threading.Thread] = []

    _during_chunk_check(
        monkeypatch,
        lambda: others.append(_in_thread(lambda: _put(receiver, record.upload_id, 1, b"y" * 8))),
    )

    _put(receiver, record.upload_id, 0, b"x" * 8)
    others[0].join(timeout=5)

    current = receiver.status(upload_id=record.upload_id, principal="alice")
    assert set(current.received) == {0, 1}
    assert current.received_bytes == 16


def test_an_abort_during_a_chunk_leaves_the_upload_aborted_not_resurrected(
    receiver: StagingReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _begin(receiver)
    aborters: list[threading.Thread] = []
    _during_chunk_check(
        monkeypatch,
        lambda: aborters.append(
            _in_thread(lambda: receiver.abort(upload_id=record.upload_id, principal="alice"))
        ),
    )

    try:
        _put(receiver, record.upload_id, 0, b"x" * 8)
    except ReceiveError:
        pass
    aborters[0].join(timeout=5)

    final = receiver.status(upload_id=record.upload_id, principal="alice")
    assert final.state is UploadState.ABORTED


def test_two_begins_that_mint_the_same_id_get_distinct_uploads(
    receiver: StagingReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = iter(["c" * 32, "c" * 32, "d" * 32])
    real = receive_module.secrets.token_hex
    monkeypatch.setattr(
        receive_module.secrets, "token_hex", lambda n=16: next(ids) if n == 16 else real(n)
    )

    first = _begin(receiver)
    second = _begin(receiver)

    assert first.upload_id != second.upload_id
    assert receiver.status(upload_id=first.upload_id, principal="alice").upload_id == first.upload_id


def test_a_write_after_the_upload_was_removed_does_not_recreate_it(
    receiver: StagingReceiver, clock: FakeClock
) -> None:
    record = _begin(receiver)
    receiver.abort(upload_id=record.upload_id, principal="alice")
    clock.now += StagingQuotas().terminal_retention_s + 1
    receiver.sweep()
    assert not (receiver.root / record.upload_id).exists()

    with pytest.raises(ReceiveError) as excinfo:
        receiver.write_record(record)

    assert excinfo.value.code == ERR_NOT_FOUND
    assert not (receiver.root / record.upload_id).exists()


def test_concurrent_record_writes_do_not_share_a_temp_file(
    receiver: StagingReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _begin(receiver)
    real_replace = os.replace
    fired = {"done": False}

    def interleave(src, dst):
        if not fired["done"]:
            fired["done"] = True
            receiver._write_record(record)  # a second writer lands while the first is mid-write
        return real_replace(src, dst)

    monkeypatch.setattr(receive_module.os, "replace", interleave)

    receiver._write_record(record)

    assert json.loads((receiver.root / record.upload_id / "record.json").read_text("utf-8"))
    assert not list((receiver.root / record.upload_id).glob("*.tmp"))


# --- 058: the TTL holds without a sweep ----------------------------------------------------------


def test_an_idle_upload_cannot_be_revived_by_a_late_chunk(
    receiver: StagingReceiver, clock: FakeClock
) -> None:
    record = _begin(receiver)
    clock.now += _TTL + 1

    with pytest.raises(ReceiveError) as excinfo:
        _put(receiver, record.upload_id, 0, b"x" * 8)

    assert excinfo.value.code == ERR_WRONG_STATE
    assert receiver.status(upload_id=record.upload_id, principal="alice").state is UploadState.EXPIRED
    assert not (receiver.root / record.upload_id / "blob").exists()


def test_a_conflicting_replay_releases_the_blob(receiver: StagingReceiver) -> None:
    record = _begin(receiver)
    _put(receiver, record.upload_id, 0, b"x" * 8)

    with pytest.raises(ReceiveError) as excinfo:
        _put(receiver, record.upload_id, 0, b"y" * 8)

    assert excinfo.value.code == ERR_CHUNK_CONFLICT
    assert not (receiver.root / record.upload_id / "blob").exists()


# --- 059: zero-byte uploads ----------------------------------------------------------------------


def test_zero_byte_uploads_do_not_hold_a_concurrency_slot(tmp_path: Path) -> None:
    receiver = StagingReceiver(
        tmp_path / "staging", limits=_LIMITS, quotas=StagingQuotas(max_receiving_per_principal=1)
    )

    first = receiver.begin(principal="alice", project_key="p", declared_bytes=0)
    second = receiver.begin(principal="alice", project_key="p", declared_bytes=0)

    assert first.state is second.state is UploadState.SEALED


# --- 060: terminal states are final, unreadable records are not state ----------------------------


@pytest.mark.parametrize("terminal", [UploadState.EXPIRED, UploadState.FAILED])
def test_abort_does_not_rewrite_an_expired_or_failed_upload(
    receiver: StagingReceiver, clock: FakeClock, terminal: UploadState
) -> None:
    from dataclasses import replace

    record = _begin(receiver)
    settled = replace(record, state=terminal, updated_at=clock.now, failure_code="x")
    receiver.write_record(settled)
    clock.now += 600

    result = receiver.abort(upload_id=record.upload_id, principal="alice")

    assert result.state is terminal
    assert result.updated_at == settled.updated_at
    assert receiver.status(upload_id=record.upload_id, principal="alice").state is terminal


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw.update(received=[1, 2]),
        lambda raw: raw.update(updated_at=float("nan")),
        lambda raw: raw.update(created_at=float("inf")),
    ],
    ids=["received-is-a-list", "nan-timestamp", "inf-timestamp"],
)
def test_a_corrupt_record_reads_as_not_found_instead_of_crashing_or_never_expiring(
    receiver: StagingReceiver, mutate
) -> None:
    record = _begin(receiver)
    path = receiver.root / record.upload_id / "record.json"
    raw = json.loads(path.read_text("utf-8"))
    mutate(raw)
    path.write_text(json.dumps(raw), encoding="utf-8")  # json.dumps emits NaN/Infinity tokens

    with pytest.raises(ReceiveError) as excinfo:
        receiver.status(upload_id=record.upload_id, principal="alice")

    assert excinfo.value.code == ERR_NOT_FOUND


def test_a_blob_that_cannot_be_removed_is_logged_not_swallowed(
    receiver: StagingReceiver, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    record = _begin(receiver)

    def locked(self: Path, *args, **kwargs):
        raise PermissionError("sharing violation")

    monkeypatch.setattr(Path, "unlink", locked)
    with caplog.at_level(logging.WARNING, logger=receive_module.__name__):
        receiver.abort(upload_id=record.upload_id, principal="alice")

    assert "could not be removed" in caplog.text


# --- 051: namespace is part of the record --------------------------------------------------------


def test_a_namespaced_upload_is_invisible_to_a_caller_scoped_to_another_namespace(
    receiver: StagingReceiver,
) -> None:
    record = _begin(receiver, namespace="silo-a")

    for call in (
        lambda: receiver.status(upload_id=record.upload_id, principal="alice", namespace="silo-b"),
        lambda: receiver.abort(upload_id=record.upload_id, principal="alice", namespace="silo-b"),
        lambda: receiver.put_chunk(
            upload_id=record.upload_id, principal="alice", namespace="silo-b", index=0,
            data_b64=base64.b64encode(b"x" * 8).decode(), declared_len=8,
            digest=sha256_hex(b"x" * 8),
        ),
    ):
        with pytest.raises(ReceiveError) as excinfo:
            call()
        assert excinfo.value.code == ERR_NOT_FOUND

    assert receiver.status(upload_id=record.upload_id, principal="alice", namespace="silo-a")
    assert receiver.status(upload_id=record.upload_id, principal="alice").namespace == "silo-a"


def test_an_apply_rewrite_keeps_the_namespace(receiver: StagingReceiver) -> None:
    record = _begin(receiver, namespace="silo-a")

    rewritten = _record_with_apply(
        record, apply=None, validated=True, validation_digest=None, updated_at=time.time()
    )

    assert rewritten.namespace == "silo-a"
    assert json.loads(json.dumps(rewritten.as_json()))["namespace"] == "silo-a"
