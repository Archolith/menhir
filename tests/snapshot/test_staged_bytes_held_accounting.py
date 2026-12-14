"""P4: staging quotas count HELD bytes, not just RECEIVING declared bytes.

Before this change a sealed-but-unapplied upload escaped both the per-principal and the disk
budget accounting, so a principal could stage bytes without limit by never applying. A RECEIVING
record counts its declared size; any other non-removed record counts the blob still on disk.
"""

from __future__ import annotations

import base64
import threading
from pathlib import Path

import pytest

from menhir.snapshot.protocol import SnapshotLimits, sha256_hex
from menhir.snapshot.receive import (
    ERR_DISK_BUDGET,
    ERR_PRINCIPAL_BYTES,
    ERR_TOO_MANY_PER_PRINCIPAL,
    ReceiveError,
    StagingQuotas,
    StagingReceiver,
    UploadState,
)

pytestmark = pytest.mark.unit

_LIMITS = SnapshotLimits(chunk_bytes=256, max_chunk_bytes=256, max_compressed_bytes=4096)


def _receiver(tmp_path: Path, **quota: int) -> StagingReceiver:
    base = {"max_receiving_per_principal": 50, "max_receiving_per_project": 500}
    base.update(quota)
    return StagingReceiver(tmp_path / "staging", limits=_LIMITS, quotas=StagingQuotas(**base))


def _seal(receiver: StagingReceiver, principal: str, size: int, project: str = "p"):
    """Begin an upload of `size` bytes and send every chunk, leaving it sealed (not applied)."""
    record = receiver.begin(principal=principal, project_key=project, declared_bytes=size)
    sent = 0
    for index in range(record.total_chunks):
        piece = bytes([index % 251 + 1]) * min(record.chunk_bytes, size - sent)
        sent += len(piece)
        record = receiver.put_chunk(
            upload_id=record.upload_id,
            principal=principal,
            index=index,
            data_b64=base64.b64encode(piece).decode("ascii"),
            declared_len=len(piece),
            digest=sha256_hex(piece),
        )
    assert record.state is not UploadState.RECEIVING
    return record


def test_sealed_bytes_count_against_the_principal_cap(tmp_path: Path) -> None:
    receiver = _receiver(tmp_path, disk_budget_bytes=10_000, max_staged_bytes_per_principal=100)
    _seal(receiver, "alice", 48)
    _seal(receiver, "alice", 48)

    # No upload is RECEIVING, so the receiving-count cap cannot be what refuses this.
    with pytest.raises(ReceiveError) as excinfo:
        receiver.begin(principal="alice", project_key="p", declared_bytes=48)

    assert excinfo.value.code == ERR_PRINCIPAL_BYTES
    assert excinfo.value.code != ERR_TOO_MANY_PER_PRINCIPAL
    # Another principal is unaffected: the cap is per principal.
    assert receiver.begin(principal="bob", project_key="p", declared_bytes=48).state is UploadState.RECEIVING


def test_sealed_bytes_from_several_principals_count_against_the_disk_budget(tmp_path: Path) -> None:
    receiver = _receiver(tmp_path, disk_budget_bytes=4000, max_staged_bytes_per_principal=1600)
    for principal in ("a", "b"):
        _seal(receiver, principal, 1500)

    with pytest.raises(ReceiveError) as excinfo:
        receiver.begin(principal="c", project_key="p", declared_bytes=1500)

    assert excinfo.value.code == ERR_DISK_BUDGET


def test_aborting_or_dropping_frees_the_held_bytes(tmp_path: Path) -> None:
    receiver = _receiver(tmp_path, disk_budget_bytes=10_000, max_staged_bytes_per_principal=100)
    first = _seal(receiver, "alice", 96)
    with pytest.raises(ReceiveError) as excinfo:
        receiver.begin(principal="alice", project_key="p", declared_bytes=96)
    assert excinfo.value.code == ERR_PRINCIPAL_BYTES

    # The apply path settles a verdict and drops the blob; a dropped blob holds zero bytes.
    receiver.drop_blob(first.upload_id)
    second = receiver.begin(principal="alice", project_key="p", declared_bytes=96)
    assert second.state is UploadState.RECEIVING

    receiver.abort(upload_id=second.upload_id, principal="alice")
    assert receiver.begin(principal="alice", project_key="p", declared_bytes=96).state is UploadState.RECEIVING


def test_a_refused_begin_leaves_no_reservation_behind(tmp_path: Path) -> None:
    receiver = _receiver(tmp_path, disk_budget_bytes=10_000, max_staged_bytes_per_principal=100)
    _seal(receiver, "alice", 96)
    for _ in range(3):
        with pytest.raises(ReceiveError):
            receiver.begin(principal="alice", project_key="p", declared_bytes=96)
    receiver.drop_blob(next(iter(receiver._all_records())).upload_id)  # noqa: SLF001
    # Had the refused begins kept their reservations, this would still be over the cap.
    assert receiver.begin(principal="alice", project_key="p", declared_bytes=96)


def test_concurrent_begins_from_one_principal_are_never_both_admitted(tmp_path: Path) -> None:
    for round_no in range(5):
        receiver = _receiver(
            tmp_path / f"r{round_no}", disk_budget_bytes=10_000, max_staged_bytes_per_principal=100
        )
        barrier = threading.Barrier(2)
        outcomes: list[str] = []

        def attempt() -> None:
            barrier.wait()
            try:
                receiver.begin(principal="alice", project_key="p", declared_bytes=64)
                outcomes.append("ok")
            except ReceiveError as exc:
                outcomes.append(exc.code)

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # 64 + 64 > 100: at most one may be admitted. (Both may be refused: reserve-then-verify
        # backs a record out on a violation, so a mutual refusal is the safe failure.)
        assert outcomes.count("ok") <= 1, outcomes
        assert all(o == "ok" or o == ERR_PRINCIPAL_BYTES for o in outcomes), outcomes


def test_a_principal_cap_above_the_disk_budget_is_refused() -> None:
    with pytest.raises(ValueError):
        StagingQuotas(disk_budget_bytes=100, max_staged_bytes_per_principal=101)
    assert StagingQuotas(disk_budget_bytes=100, max_staged_bytes_per_principal=100)
    # The default is clamped, so a small budget does not have to restate it.
    assert StagingQuotas(disk_budget_bytes=100).principal_cap_bytes == 100
