"""S1 W1/W2/W36: decay and rehydrate against a racing erasure (offline, stubbed graph).

Safety property: no archived or rehydrated copy of content survives or reappears after its
erasure commits. The SQLite revision table is a side store the graph fence cannot see, so a
revision row is written only after the fenced graph write, and only if the node is not an
erasure subject at insert time.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from menhir.domain.memory_types import get_policy
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.telemetry import telemetry_store
from menhir.services.lifecycle_service import LifecycleService
from tests.test_lifecycle_service import _FakeLLM


def _service(adapter, graphiti, tmp_path, llm) -> LifecycleService:
    return LifecycleService(
        graph_adapter=adapter, graphiti_client=graphiti, llm=llm,
        pending_actions=PendingActionStore(db_path=Path(tmp_path) / "pending.db"),
    )


def _revisions(node_uuid: str) -> list[tuple]:
    telemetry_store._ensure_ready()
    with sqlite3.connect(telemetry_store.db_path) as conn:
        return conn.execute(
            "SELECT old_value, new_value, changed_by FROM memory_revisions WHERE node_uuid = ?",
            (node_uuid,),
        ).fetchall()


def _erase(node_uuid: str) -> None:
    store = ErasureSubjectStore(db_path=telemetry_store.db_path)
    store.record_subjects("op-1", [("NODE_UUID", node_uuid)])


def _candidate(**extra) -> dict[str, object]:
    old = datetime.now(timezone.utc) - timedelta(days=400)
    return {
        "uuid": "a-1", "name": "A", "content": "x" * 240, "summary": None, "type": "SEMANTIC",
        "scope": "PERSISTENT", "sharpness": 0.0, "edge_count": 2, "freshness": "ACTIVE",
        "user_flagged": False, "last_accessed": old, "created_at": old, **extra,
    }


def _decay_setup(adapter, graphiti, tmp_path, candidates) -> LifecycleService:
    adapter.decay_candidates_by_freshness = {"ACTIVE": candidates}
    graphiti.count_similar_by_cosine_results = 4
    return _service(adapter, graphiti, tmp_path, _FakeLLM(compress_return="gist"))


@pytest.mark.asyncio
async def test_a_vetoed_compression_leaves_no_archive_row(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path, monkeypatch
) -> None:
    """Erasure commits between the decay read and the fenced write: compress_node is refused
    (CopyFenced -> False). Fails on main: the row with the erased text was written first."""
    svc = _decay_setup(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, [_candidate()])
    monkeypatch.setattr(stub_memory_graph_adapter, "compress_node", lambda *a, **k: False)

    result = await svc.apply_decay()

    assert result.compressed == 0
    assert _revisions("a-1") == []


@pytest.mark.asyncio
async def test_an_erase_between_compress_and_archive_leaves_no_late_row(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path, monkeypatch
) -> None:
    """The graph write committed, then the erasure intent became durable, then the archive
    insert runs: it must not add a copy of the erased text."""
    svc = _decay_setup(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, [_candidate()])

    def compress_then_erase(node_uuid, summary, **_kw):
        _erase(node_uuid)
        return True

    monkeypatch.setattr(stub_memory_graph_adapter, "compress_node", compress_then_erase)

    await svc.apply_decay()

    assert _revisions("a-1") == []


@pytest.mark.asyncio
async def test_a_committed_compression_is_archived_after_the_graph_write(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path
) -> None:
    svc = _decay_setup(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, [_candidate()])

    result = await svc.apply_decay()

    assert result.compressed == 1
    assert _revisions("a-1") == [("x" * 240, "gist", "decay")]


@pytest.mark.asyncio
async def test_a_purged_erasure_subject_gets_no_archive_row_but_a_neighbour_does(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path
) -> None:
    """The erase already finished (subject purged) when a stale sweep archives it."""
    _erase("a-1")
    with sqlite3.connect(telemetry_store.db_path) as conn:
        conn.execute("UPDATE erasure_subjects SET purged_at = '2026-01-01'")
    other = {**_candidate(), "uuid": "a-2"}
    svc = _decay_setup(stub_memory_graph_adapter, stub_graphiti_client, tmp_path,
                       [_candidate(), other])

    await svc.apply_decay()

    assert _revisions("a-1") == []
    assert _revisions("a-2") == [("x" * 240, "gist", "decay")]


@pytest.mark.asyncio
async def test_compress_window_is_the_type_policy_not_the_sweep_floor(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path, monkeypatch
) -> None:
    seen: dict[str, object] = {}

    def record(node_uuid, summary, **kwargs):
        seen.update(kwargs)
        return True

    svc = _decay_setup(stub_memory_graph_adapter, stub_graphiti_client, tmp_path,
                       [_candidate()])
    monkeypatch.setattr(stub_memory_graph_adapter, "compress_node", record)
    await svc.apply_decay()
    assert seen["min_days_since_accessed"] == get_policy("SEMANTIC").compress_days != 7


def test_policy_tolerates_a_missing_edge_count_and_honours_node_exemption() -> None:
    node = _candidate(edge_count=None, rehydration_count=None, last_accessed_days_ago=400)
    assert get_policy("SEMANTIC").should_compress(node) is True  # no TypeError on None
    assert get_policy("SEMANTIC").should_compress({**node, "decay_exempt": True}) is False
    gone = {**node, "freshness": "COMPRESSED", "last_accessed_days_ago": 900}
    assert get_policy("SEMANTIC").should_delete({**gone, "decay_exempt": True}) is False


@pytest.mark.asyncio
async def test_rehydrating_a_rederive_pending_node_does_nothing(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path
) -> None:
    """Fails on main: a contextless rehydrate flips the scrubbed node ACTIVE."""
    stub_memory_graph_adapter.candidate_metadata = [{
        "uuid": "n-1", "scope": "PERSISTENT", "freshness": "COMPRESSED", "content": "s",
        "rederive_pending": True,
    }]
    llm = _FakeLLM()
    svc = _service(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, llm)

    assert await svc.rehydrate_node("n-1") is False
    assert await svc.rehydrate_node("n-1", new_context="ctx", source_episode_uuid="e") is False

    assert stub_memory_graph_adapter.rehydrated_nodes == []
    assert llm.merge_calls == []


@pytest.mark.asyncio
async def test_rehydrate_always_passes_an_integer_epoch(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path, monkeypatch
) -> None:
    """A never-erased namespace has no fence row; None would skip the epoch comparison."""
    stub_memory_graph_adapter.candidate_metadata = [{
        "uuid": "n-1", "scope": "PERSISTENT", "freshness": "COMPRESSED", "content": "s",
        "fence_epoch": None,
    }]
    epochs: list[object] = []

    def record(node_uuid, updated_content=None, **kwargs):
        epochs.append(kwargs["read_epoch"])
        return True

    monkeypatch.setattr(stub_memory_graph_adapter, "complete_rehydration", record)
    svc = _service(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, _FakeLLM())
    await svc.rehydrate_node("n-1")
    await svc.rehydrate_node("n-1", new_context="c", source_episode_uuid="e")

    assert epochs == [0, 0]


@pytest.mark.asyncio
async def test_a_contextful_rehydrate_erased_mid_merge_leaves_no_revision(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path, monkeypatch
) -> None:
    stub_memory_graph_adapter.candidate_metadata = [{
        "uuid": "n-1", "scope": "PERSISTENT", "freshness": "COMPRESSED", "content": "s",
        "original_content": "body",
    }]

    def complete_then_erase(node_uuid, updated_content=None, **_kw):
        _erase(node_uuid)
        return True

    monkeypatch.setattr(stub_memory_graph_adapter, "complete_rehydration", complete_then_erase)
    svc = _service(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, _FakeLLM())
    await svc.rehydrate_node("n-1", new_context="c", source_episode_uuid="e")

    assert _revisions("n-1") == []
