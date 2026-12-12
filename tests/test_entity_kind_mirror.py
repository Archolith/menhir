"""E1 part B: mirror Graphiti kind labels onto the ``entity_kind`` property (offline)."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.graphiti_resolution_policy import (
    MenhirNodePreResolutionHook,
    _stamp_inferred_self,
)
from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

pytestmark = pytest.mark.unit

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _FakeTx:
    """Sync tx shape ``_tx_run`` drives: ``execute(query, params)`` returns row dicts."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "MENTIONS" in query:
            return list(self.rows)
        return []

    @property
    def writes(self) -> list[tuple[str, dict[str, Any]]]:
        return [(q, p) for q, p in self.calls if "entity_kind" in q]


def _client(entity_types_mode: str = "off") -> GraphitiClient:
    return GraphitiClient(client=SimpleNamespace(driver=SimpleNamespace()),
                          entity_types_mode=entity_types_mode)


async def test_entity_kind_extra_mirrors_labels_and_skips_bare_entity() -> None:
    tx = _FakeTx([
        {"uuid": "p1", "labels": ["Entity", "Person"]},
        {"uuid": "d1", "labels": ["Entity", "Device"]},
        {"uuid": "b1", "labels": ["Entity"]},
    ])
    extra = _client()._entity_kind_extra()
    await extra(tx, episode_uuid="ep-1", entity_edge_uuids=[])

    read_query, read_params = tx.calls[0]
    assert "MATCH (:Episodic {uuid:$episode_uuid})-[:MENTIONS]->(n:Entity)" in read_query
    assert "labels(n) AS labels" in read_query
    assert read_params == {"episode_uuid": "ep-1"}

    writes = tx.writes
    assert len(writes) == 2
    by_kind = {params["kind"]: params["uuids"] for _query, params in writes}
    assert by_kind == {"person": ["p1"], "device": ["d1"]}
    for query, _params in writes:
        assert "UNWIND $uuids AS u MATCH (n:Entity {uuid:u}) SET n.entity_kind = $kind" in query


async def test_entity_kind_extra_marks_both_self_tiers_person_without_label() -> None:
    tx = _FakeTx([
        {"uuid": "self-c", "labels": ["Entity"], "is_self": True, "entity_role": "self"},
        {"uuid": "self-i", "labels": ["Entity"], "is_self": False, "entity_role": "inferred_self"},
        {"uuid": "o1", "labels": ["Entity"], "is_self": False, "entity_role": None},
    ])
    extra = _client()._entity_kind_extra()
    await extra(tx, episode_uuid="ep-1", entity_edge_uuids=[])
    by_kind = {params["kind"]: params["uuids"] for _query, params in tx.writes}
    assert by_kind == {"person": ["self-c", "self-i"]}


async def test_entity_kind_extra_with_no_rows_writes_nothing() -> None:
    tx = _FakeTx([])
    extra = _client()._entity_kind_extra()
    await extra(tx, episode_uuid="ep-1", entity_edge_uuids=[])
    assert tx.writes == []
    assert len(tx.calls) == 1  # the MENTIONS read only


class _NativeWithFence:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        self.driver = SimpleNamespace()

    async def add_episode(
        self,
        *,
        name: str,
        episode_body: str,
        source_description: str,
        reference_time: datetime,
        group_id: str = "",
        new_episode_uuid: str | None = None,
        publish_fence: Any = None,
        entity_types: Any = None,
        **_kwargs: Any,
    ) -> Any:
        self.kwargs = {"new_episode_uuid": new_episode_uuid, "publish_fence": publish_fence}
        return SimpleNamespace(episode=SimpleNamespace(uuid="ep-1"), edges=[])


async def _add_with_fence(entity_types_mode: str) -> MenhirPublishFence:
    native = _NativeWithFence()
    client = GraphitiClient(client=native, entity_types_mode=entity_types_mode)
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    await client.add_episode(
        name="t",
        episode_body="x",
        source_description="u",
        reference_time=NOW,
        group_id="g",
        new_episode_uuid="twin",
        publish_fence=fence,
    )
    forwarded = native.kwargs["publish_fence"]
    assert isinstance(forwarded, MenhirPublishFence)
    return forwarded


async def test_add_episode_extra_count_depends_on_mode() -> None:
    off = await _add_with_fence("off")
    on = await _add_with_fence("on")
    assert len(off.after_write_extras) == 2
    assert len(on.after_write_extras) == len(off.after_write_extras) + 1


def test_stamp_inferred_self_enabled_sets_person_kind() -> None:
    node = SimpleNamespace(attributes={})
    _stamp_inferred_self(node, "ns-1", entity_types_enabled=True)
    assert node.attributes["entity_kind"] == "person"


def test_stamp_inferred_self_disabled_leaves_kind_absent() -> None:
    node = SimpleNamespace(attributes={})
    _stamp_inferred_self(node, "ns-1")
    assert "entity_kind" not in node.attributes
    node2 = SimpleNamespace(attributes={})
    _stamp_inferred_self(node2, "ns-1", entity_types_enabled=False)
    assert "entity_kind" not in node2.attributes


def test_node_pre_resolution_hook_carries_entity_types_flag() -> None:
    assert MenhirNodePreResolutionHook().entity_types_enabled is False
    assert MenhirNodePreResolutionHook(entity_types_enabled=True).entity_types_enabled is True


class _RecordingNeo4j:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


def _repo() -> tuple[EpisodeLifecycleRepository, _RecordingNeo4j]:
    repo = EpisodeLifecycleRepository()
    neo4j = _RecordingNeo4j()
    repo.neo4j = neo4j
    return repo, neo4j


def test_ensure_self_entity_with_entity_kind_carries_it() -> None:
    repo, neo4j = _repo()
    repo.ensure_self_entity("ns-1", entity_kind="person")
    query, params = neo4j.calls[0]
    assert "n.entity_kind = $entity_kind" in query
    assert params["entity_kind"] == "person"


def test_ensure_self_entity_without_entity_kind_is_unchanged() -> None:
    repo, neo4j = _repo()
    repo.ensure_self_entity("ns-1")
    query, params = neo4j.calls[0]
    assert "entity_kind" not in query
    assert "entity_kind" not in params
    # The previous SET fragment, byte-identical.
    assert "n.entity_role = 'self')" in query


def test_adapter_ensure_self_entity_forwards_entity_kind() -> None:
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    class _Episodes:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        def ensure_self_entity(self, namespace, *, entity_kind=None):
            self.calls.append((namespace, entity_kind))
            return "self-uuid"

    adapter = MemoryGraphAdapter.__new__(MemoryGraphAdapter)
    episodes = _Episodes()
    adapter._episodes = episodes

    assert adapter.ensure_self_entity("ns-1", entity_kind="person") == "self-uuid"
    assert adapter.ensure_self_entity("ns-1") == "self-uuid"
    assert episodes.calls == [("ns-1", "person"), ("ns-1", None)]
