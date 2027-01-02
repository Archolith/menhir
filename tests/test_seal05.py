from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from menhir.infrastructure import erasure_fence as ef
from menhir.infrastructure import publish_fence as pf


@pytest.mark.parametrize("change", [
    "SET f.locked_at = datetime()", "SET f.publish_seq = 1", "SET f += $map",
    "REMOVE f.lock_nonce", "DETACH DELETE f",
])
def test_guard(change):
    assert ef.is_fence_lock_query("MATCH (f:EvidenceNamespaceFence) " + change)


def test_target_moves(monkeypatch):
    monkeypatch.setattr(ef, "_is_falkor", lambda _: True)
    repo = Mock()
    repo.fence_locks.hold.return_value = nullcontext()
    repo.execute.side_effect = [[{"uuid": "a", "key": key}] for key in ("x", "y")]
    with pytest.raises(RuntimeError, match="seal targets changed"):
        ef.seal_memory(repo, "op", ["a"], caller_namespace="x")
    assert repo.execute.call_count == 2


@pytest.mark.parametrize("seconds,prepared,expected", [
    (10, False, []), (120, False, ["op"]), (120, True, []),
])
def test_orphan(monkeypatch, seconds, prepared, expected):
    monkeypatch.setattr(ef, "_is_falkor", lambda _: True)
    monkeypatch.setattr(ef, "_decode_falkor_instant", lambda x: x)
    release = Mock(return_value=["x"])
    monkeypatch.setattr(ef, "release_memory", release)
    repo, journal = Mock(), Mock()
    journal.get.side_effect = [None, {"state": "PREPARED"} if prepared else None]
    stamp = datetime.now(UTC) - timedelta(seconds=seconds)
    repo.execute.side_effect = [[{"op": "op"}], [{"markers": 0}], [{"newest_locked_at": stamp}]]
    assert ef.release_orphaned_erasing_ops(repo, journal, absent_grace_s=60) == expected
    assert release.called == bool(expected)


def test_requeue_guard(monkeypatch):
    guard = Mock(side_effect=RuntimeError("guard"))
    monkeypatch.setattr(pf, "warn_if_on_event_loop", guard)
    with pytest.raises(RuntimeError, match="guard"):
        pf.requeue_fenced(Mock(), Mock())
    guard.assert_called_once_with("requeue_fenced")


def test_native_primary_metadata_in_same_statement(monkeypatch):
    monkeypatch.setattr(ef, "_is_falkor", lambda _: True)
    repo = Mock()
    repo.fence_locks.hold.return_value = nullcontext()
    found = [{"uuid": "a", "key": "x"}]
    repo.execute.side_effect = [found, found, [{"epoch": 2}], [], [{"qs": ["a"]}], [{}], []]
    ef.seal_memory(repo, "op", ["a"])
    query, params = repo.execute.call_args.args
    assert "MERGE (m:" in query and "SET m.sealed_epoch" in query
    assert params["subjects"] == ["a"]
    assert "last_seal_at" in repo.execute.call_args_list[2].args[0]
