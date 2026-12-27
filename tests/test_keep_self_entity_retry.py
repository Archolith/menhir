"""Local tests for GitHub #883: a retried erase and a multi-namespace erase release the self ids."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest

from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.infrastructure import graphiti_observation_store as store
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence import ErasureFenceRepository, SealResult
from menhir.infrastructure.erasure_fence_attempts import ReleaseResult
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.infrastructure.telemetry.erasure_denylist import (
    drop_erasure_denylist_triggers,
    ensure_erasure_denylist,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import enrichment_steps, erasure_coordinator
from menhir.services.erasure_self_release import run_self_release_pass, survivor_epochs
from tests.test_erasure_coordinator import FakeAdapter, _coordinator
from tests.test_keep_self_entity_lift import _denylisted, _release_epoch
from tests.test_replay_p4a_capture import _patch_staging, _run_ready

pytestmark = [pytest.mark.unit]

SELF_ID = self_uuid_for_namespace("default")
OTHER_SELF_ID = self_uuid_for_namespace("other")


def _adapter(*, seal_epoch: int, deletes: tuple[str, ...] = (), flags: tuple[str, ...] = ()):
    adapter = FakeAdapter()
    adapter.backend = Mock()
    # The spec makes it a real fence to the coordinator, which then runs under attempts.
    fence = Mock(spec=ErasureFenceRepository)
    adapter.backend.erasure_fence.return_value = fence
    fence.lists_op.return_value = True
    fence.read_purge_receipt.return_value = (set(), set())
    fence.read_purge_receipt_nodes.return_value = []
    fence.sealed_unfenced_inflight.return_value = False
    fence.release_attempt.return_value = ReleaseResult(released=["default"])
    fence.sealed_closure_uuids.return_value = set()
    fence.sealed_namespace_keys.return_value = {"default"}
    fence.rederive_flagged_uuids.return_value = set()
    fence.seal_memory.return_value = SealResult(sealed_epoch=seal_epoch, namespace_keys=["default"])
    adapter.erasure_derived_preview = Mock(
        return_value={
            "entities_delete": list(deletes), "entities_flag": list(flags),
            "edges_delete": [], "edges_flag": [], "unknown_provenance": 0,
        }
    )
    adapter.delete_memory_detailed = Mock(
        return_value={
            "touched": True,
            "derived_entities_flagged_uuids": list(flags),
            "derived_entities_deleted_uuids": list(deletes),
        }
    )
    return adapter, fence


def _erase_with_a_crash_then_retry(
    coord, db: Path, adapter, fence, node: str, *, epoch: int, namespace: str | None = "default"
) -> None:
    """The graph delete fails after the seal, and the retry takes the fence over at *epoch*."""
    delete = adapter.delete_memory_detailed
    adapter.delete_memory_detailed = Mock(side_effect=ConnectionError("blip"))
    with pytest.raises(ConnectionError):
        coord.erase_memory(node, caller_namespace=namespace)
    adapter.delete_memory_detailed = delete
    fence.sealed_closure_uuids.return_value = {node}
    fence.seal_memory.side_effect = AssertionError("a retry after the seal must not seal again")
    fence.take_attempt_for_memory_replay.return_value = epoch
    with contextlib.closing(sqlite3.connect(db)) as conn:
        op_id = conn.execute(
            "SELECT op_id FROM graph_operations WHERE state = 'PREPARED'"
        ).fetchone()[0]
    token = oo.new_claim_token()
    assert coord.journal.claim_ended_erasure(op_id, owner_token=token, ignore_delay=True)
    outcome, _diag = coord.replay_prepared_row({"op_id": op_id}, owner_token=token)
    assert outcome == "REPLAYED"
    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    fence.take_attempt_for_memory_replay.assert_called_once()


def _save(db: Path, node: str, epoch: int) -> bool:
    return McpTelemetryStore(db_path=db).record_memory_revision_unless_erased(
        node_uuid=node, field="content", old_value="t", new_value="t",
        changed_by="ingest", read_epoch=epoch,
    )


def test_an_erase_retried_after_its_seal_lifts_the_self_block(tmp_path: Path) -> None:
    adapter, fence = _adapter(seal_epoch=6, deletes=(SELF_ID,))
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"

    _erase_with_a_crash_then_retry(coord, db, adapter, fence, "n-1", epoch=7)

    assert not _denylisted(db, SELF_ID)
    assert _release_epoch(db, SELF_ID) == 7
    assert not _save(db, SELF_ID, 6)
    assert _save(db, SELF_ID, 7)


def test_a_retried_erase_refuses_text_read_between_two_erases(tmp_path: Path) -> None:
    """Without the retry's epoch the first erase's release stays in force and accepts it."""
    adapter, fence = _adapter(seal_epoch=5, flags=(SELF_ID,))
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    coord.erase_memory("n-0", caller_namespace="default")
    assert _release_epoch(db, SELF_ID) == 5

    _erase_with_a_crash_then_retry(coord, db, adapter, fence, "n-1", epoch=8)

    assert _release_epoch(db, SELF_ID) == 8
    assert not _save(db, SELF_ID, 6)


def test_a_request_without_a_namespace_releases_from_the_sealed_keys(tmp_path: Path) -> None:
    adapter, fence = _adapter(seal_epoch=6, deletes=(OTHER_SELF_ID,))
    fence.sealed_namespace_keys.return_value = {"other"}
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"

    _erase_with_a_crash_then_retry(coord, db, adapter, fence, "n-1", epoch=7, namespace=None)

    assert not _denylisted(db, OTHER_SELF_ID)
    assert _release_epoch(db, OTHER_SELF_ID) == 7


def test_each_sealed_namespace_is_released_at_its_own_epoch(tmp_path: Path) -> None:
    adapter, fence = _adapter(seal_epoch=40, flags=(SELF_ID, OTHER_SELF_ID))
    fence.sealed_namespace_keys.return_value = {"default", "other"}
    adapter.namespace_erasure_epochs = lambda: [("default", 40), ("other", 3), ("unrelated", 99)]
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"

    coord.erase_memory("n-1", caller_namespace="default")

    assert _release_epoch(db, SELF_ID) == 40
    assert _release_epoch(db, OTHER_SELF_ID) == 3


def test_each_survivor_is_released_at_its_own_namespace_epoch(tmp_path: Path) -> None:
    adapter, fence = _adapter(seal_epoch=40, flags=("ahead", "behind", "elsewhere"))
    fence.sealed_namespace_keys.return_value = {"default", "other"}
    adapter.namespace_erasure_epochs = lambda: [("default", 40), ("other", 3), ("unrelated", 99)]
    homes = {"behind": ["other"], "elsewhere": ["unrelated"]}
    adapter.erase_target_namespace_keys = lambda uuid: homes.get(uuid, ["default"])
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"

    coord.erase_memory("n-1", caller_namespace="default")

    assert _release_epoch(db, "ahead") == 40
    assert _release_epoch(db, "behind") == 3
    assert _release_epoch(db, "elsewhere") == 40


def test_a_survivor_is_released_at_the_retry_epoch(tmp_path: Path) -> None:
    adapter, fence = _adapter(seal_epoch=6, flags=("survivor",))
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"

    _erase_with_a_crash_then_retry(coord, db, adapter, fence, "n-1", epoch=7)

    assert _release_epoch(db, "survivor") == 7


def test_a_survivor_is_released_at_the_retry_epoch_when_the_record_is_older(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The crash falls after the graph step was recorded, so its bounds keep the first epoch."""
    adapter, fence = _adapter(seal_epoch=6, flags=("survivor",))
    adapter.namespace_erasure_epochs = lambda: [("default", 6)]
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    with monkeypatch.context() as patch:
        patch.setattr(
            erasure_coordinator, "purge_content", Mock(side_effect=sqlite3.OperationalError("disk"))
        )
        with pytest.raises(sqlite3.OperationalError):
            coord.erase_memory("n-1", caller_namespace="default")
    adapter.namespace_erasure_epochs = lambda: [("default", 7)]
    fence.sealed_closure_uuids.return_value = {"n-1"}
    fence.take_attempt_for_memory_replay.return_value = 7
    with contextlib.closing(sqlite3.connect(db)) as conn:
        op_id = conn.execute("SELECT op_id FROM graph_operations").fetchone()[0]
    token = oo.new_claim_token()
    assert coord.journal.claim_ended_erasure(op_id, owner_token=token, ignore_delay=True)

    assert coord.replay_prepared_row({"op_id": op_id}, owner_token=token)[0] == "REPLAYED"

    assert _release_epoch(db, "survivor") == 7


def test_survivor_epochs_skip_items_without_exactly_one_sealed_namespace() -> None:
    homes = {"one": ["b"], "two": ["a", "b"], "gone": [], "unsealed": ["z"]}
    graph = Mock()
    graph.erase_target_namespace_keys.side_effect = lambda uuid: homes[uuid]

    assert survivor_epochs(graph, set(homes), {"a": 9, "b": 4}) == {"one": 4}


def test_survivor_epochs_read_nothing_when_the_sealed_epochs_agree() -> None:
    graph = Mock()

    assert survivor_epochs(graph, {"one"}, {"a": 9, "b": 9}) == {}
    graph.erase_target_namespace_keys.assert_not_called()


def _observation(db: Path, *, gate_epoch: int) -> str:
    observation = store.GraphitiObservation(
        namespace="ns", source_episode_uuid="ep-1", capture_id="c1",
        chat_attempts=[
            store.ObservationChatAttempt(
                request_sha256="r" * 64, ordinal=0, outcome="ok", response=None
            )
        ],
    )
    subjects = [store.ObservationSubject(SELF_ID, "candidate")]
    return store.stage(observation, subjects, [], gate_epoch, db_path=db)


def _release_row(db: Path, *, denied: bool = False, floor: int = 0) -> None:
    with contextlib.closing(connect_telemetry_db(db)) as conn:
        conn.execute(
            "INSERT INTO erased_subject_release (subject_value, epoch) VALUES (?, 5)", (SELF_ID,)
        )
        if denied:
            conn.execute(
                "INSERT INTO erased_subject_denylist (subject_value, op_id) VALUES (?, 'op')",
                (SELF_ID,),
            )
        if floor:
            store.upsert_namespace_floor(conn, "ns", floor)
        conn.commit()


def _ready_db(tmp_path: Path) -> Path:
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    with contextlib.closing(store._connect(db)) as conn:
        ensure_erasure_denylist(conn)
        conn.commit()
    return db


def test_only_the_release_epoch_makes_an_observation_too_old(tmp_path: Path) -> None:
    db = _ready_db(tmp_path)
    _release_row(db)
    with pytest.raises(store.ObservationTooOld):
        _observation(db, gate_epoch=4)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM graphiti_replay_subjects").fetchone()[0] == 0
    assert _observation(db, gate_epoch=5)


@pytest.mark.parametrize("cause", [{"denied": True}, {"floor": 5}])
def test_a_denylisted_subject_or_a_floor_still_refuses_the_episode(
    tmp_path: Path, cause: dict[str, Any]
) -> None:
    db = _ready_db(tmp_path)
    _release_row(db, **cause)
    with pytest.raises(store.StageRefused):
        _observation(db, gate_epoch=4)


@pytest.mark.asyncio
async def test_a_too_old_observation_does_not_park_the_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_staging(monkeypatch)

    def too_old(*_a: Any, **_k: Any) -> str:
        raise store.ObservationTooOld("x")

    monkeypatch.setattr(enrichment_steps.observation_store, "stage", too_old)
    adapter = MagicMock()
    adapter.mark_episode_ready_with_receipt.return_value = "ready"

    assert await _run_ready(adapter) is True

    call = adapter.mark_episode_ready_with_receipt.call_args.kwargs
    assert call["receipt_fields"]["observation_sha256"] is None
    assert call["gate_epoch"] is not None  # the write still checks its own epoch


def test_a_stopped_startup_pass_makes_no_schema_write(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    stop = threading.Event()

    class Graph:
        def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
            stop.set()
            return [("default", 3)]

    assert run_self_release_pass(Graph(), db, stop=stop) == 0
    assert not db.exists()


def test_dropping_the_denylist_tables_drops_the_release_table(tmp_path: Path) -> None:
    db = _ready_db(tmp_path)
    with contextlib.closing(connect_telemetry_db(db)) as conn:
        drop_erasure_denylist_triggers(conn, drop_table=True)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not names & {"erased_subject_denylist", "erased_subject_release"}


def _gone_target(adapter, fence, *, homes: dict[str, list[str]], epochs: dict[str, int]) -> None:
    """The next erase finds no target node, so it seals nothing; each bump raises *epochs*."""
    fence.seal_memory.return_value = SealResult()
    fence.sealed_namespace_keys.return_value = set()
    adapter.erase_target_namespace_keys = lambda uuid: homes.get(uuid, [])

    def bump(keys: set[str]) -> dict[str, int]:
        for key in keys:
            epochs[key] += 1
        return {key: epochs[key] for key in keys}

    fence.bump_epochs.side_effect = bump


def test_an_erase_without_a_seal_refuses_text_read_before_it_and_releases_after(
    tmp_path: Path,
) -> None:
    adapter, fence = _adapter(seal_epoch=5, flags=(SELF_ID, "holder", "abroad"))
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    coord.erase_memory("n-0", caller_namespace="default")
    assert _release_epoch(db, "holder") == 5
    homes = {SELF_ID: ["default"], "holder": ["default"], "abroad": ["other"]}
    _gone_target(adapter, fence, homes=homes, epochs={"default": 7, "other": 30})

    coord.erase_memory("gone")

    for item in (SELF_ID, "holder"):
        assert not _save(db, item, 7)
        assert _save(db, item, 8)
    assert not _save(db, "abroad", 30)
    assert _save(db, "abroad", 31)


@pytest.mark.parametrize("namespace", [None, "default"])
def test_a_survivor_without_a_known_namespace_loses_its_old_release(
    tmp_path: Path, namespace: str | None
) -> None:
    """Only the caller's namespace can place a fact; without one its history stays blocked."""
    adapter, fence = _adapter(seal_epoch=5, flags=("holder", "fact"))
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    coord.erase_memory("n-0", caller_namespace="default")
    assert _release_epoch(db, "fact") == 5
    _gone_target(adapter, fence, homes={"holder": ["default"]}, epochs={"default": 7})

    coord.erase_memory("gone", caller_namespace=namespace)

    assert _release_epoch(db, "holder") == 8
    assert not _save(db, "fact", 7)
    assert _save(db, "fact", 8) is (namespace is not None)


def test_a_self_id_an_earlier_erase_deleted_loses_its_old_release_too(tmp_path: Path) -> None:
    """Its purged closure row keeps it out of the survivor release, not out of the reset."""
    adapter, fence = _adapter(seal_epoch=5, deletes=(SELF_ID,))
    coord = _coordinator(tmp_path, adapter)
    db = tmp_path / "t.db"
    coord.erase_memory("n-0", caller_namespace="default")
    assert _release_epoch(db, SELF_ID) == 5
    adapter.delete_memory_detailed.return_value = {
        "touched": True, "derived_entities_flagged_uuids": [SELF_ID],
    }
    adapter.erasure_derived_preview.return_value = {
        "entities_delete": [], "entities_flag": [SELF_ID],
        "edges_delete": [], "edges_flag": [], "unknown_provenance": 0,
    }
    _gone_target(adapter, fence, homes={}, epochs={})

    coord.erase_memory("gone")

    assert not _save(db, SELF_ID, 5)


def test_an_erase_without_a_seal_or_survivors_raises_no_fence(tmp_path: Path) -> None:
    adapter, fence = _adapter(seal_epoch=0)
    _gone_target(adapter, fence, homes={}, epochs={})
    coord = _coordinator(tmp_path, adapter)

    coord.erase_memory("gone", caller_namespace="default")

    assert all(not call.args[0] for call in fence.bump_epochs.call_args_list)
