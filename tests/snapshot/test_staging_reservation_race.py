"""Reservation races: a sweep must not delete an in-flight reservation, and verify fails closed.

`begin` reserves (mkdir, write record.json.tmp, os.replace) and then counts. A sweep from another
begin used to reclaim the half-written directory, so both racers counted without the other.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

import menhir.snapshot.receive as receive_module
from menhir.snapshot.protocol import SnapshotLimits
from menhir.snapshot.receive import (
    ERR_DISK_BUDGET,
    ERR_PRINCIPAL_BYTES,
    ORPHAN_GRACE_S,
    ReceiveError,
    StagingQuotas,
    StagingReceiver,
)

pytestmark = pytest.mark.unit

_LIMITS = SnapshotLimits(chunk_bytes=256, max_chunk_bytes=256, max_compressed_bytes=4096)


def _receiver(tmp_path: Path, **quota: int) -> StagingReceiver:
    base = {"max_receiving_per_principal": 50, "max_receiving_per_project": 500}
    base.update(quota)
    return StagingReceiver(tmp_path / "staging", limits=_LIMITS, quotas=StagingQuotas(**base))


def test_sweep_by_a_second_begin_does_not_delete_an_in_flight_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = _receiver(tmp_path, disk_budget_bytes=10_000, max_staged_bytes_per_principal=100)
    real_replace = os.replace
    state: dict = {"fired": False, "b": None, "a_dir_alive": None}

    def replace_with_interleave(src, dst):
        if not state["fired"]:
            state["fired"] = True
            # A is between writing record.json.tmp and the replace. Run a whole begin B now.
            a_dir = Path(src).parent
            try:
                state["b"] = receiver.begin(principal="alice", project_key="p", declared_bytes=64)
            except ReceiveError as exc:
                state["b"] = exc.code
            state["a_dir_alive"] = a_dir.exists()
        return real_replace(src, dst)

    monkeypatch.setattr(receive_module.os, "replace", replace_with_interleave)

    outcome_a: str
    try:
        receiver.begin(principal="alice", project_key="p", declared_bytes=64)
        outcome_a = "ok"
    except ReceiveError as exc:
        outcome_a = exc.code

    outcome_b = "ok" if not isinstance(state["b"], str) else state["b"]
    assert state["a_dir_alive"] is True, "B's sweep removed A's in-flight reservation"
    assert [outcome_a, outcome_b].count("ok") <= 1, (outcome_a, outcome_b)


def test_reclaim_orphans_keeps_fresh_recordless_dirs_and_removes_aged_ones(
    tmp_path: Path,
) -> None:
    receiver = _receiver(tmp_path)
    root = receiver.root
    fresh = root / ("a" * 32)
    fresh.mkdir()
    (fresh / "record.json.tmp").write_text("{}", encoding="utf-8")
    stale = root / ("b" * 32)
    stale.mkdir()
    (stale / "blob").write_bytes(b"x")
    old = time.time() - ORPHAN_GRACE_S - 30
    os.utime(stale / "blob", (old, old))
    os.utime(stale, (old, old))
    # Aged directory but a freshly written entry inside: still in progress, so kept.
    rewriting = root / ("c" * 32)
    rewriting.mkdir()
    (rewriting / "blob").write_bytes(b"x")
    (rewriting / "record.json.tmp").write_text("{}", encoding="utf-8")
    os.utime(rewriting, (old, old))
    os.utime(rewriting / "blob", (old, old))

    assert receiver.sweep()["orphans"] == 1

    assert fresh.exists()
    assert rewriting.exists()
    assert not stale.exists()


def test_verify_fails_closed_when_a_present_record_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = _receiver(tmp_path, disk_budget_bytes=10_000, max_staged_bytes_per_principal=100)
    first = receiver.begin(principal="alice", project_key="p", declared_bytes=64)
    record_path = receiver.root / first.upload_id / "record.json"
    real_read_text = Path.read_text

    def flaky_read_text(self, *args, **kwargs):
        if self == record_path:
            raise PermissionError("sharing violation")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(receive_module, "_VERIFY_READ_PAUSE_S", 0.0)
    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    # Skip the pre-check (which uses the lenient read) so verify is what must refuse.
    monkeypatch.setattr(receiver, "_all_records", lambda: [])
    monkeypatch.setattr(receiver, "staged_bytes", lambda: 0)

    with pytest.raises(ReceiveError) as caught:
        receiver.begin(principal="alice", project_key="p", declared_bytes=64)

    assert caught.value.code in {ERR_DISK_BUDGET, ERR_PRINCIPAL_BYTES}
    assert caught.value.code == ERR_DISK_BUDGET
    # Our own reservation was backed out; only the first upload's directory remains.
    monkeypatch.undo()
    assert [p.name for p in receiver.root.iterdir()] == [first.upload_id]
