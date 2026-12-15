"""Pin twin surfaces return the SAME answers on BOTH engines.

Each test seeds one unique namespace, drives a real repository call through
``build_graph_backend``, and asserts one engine-independent expected value
(hard-coded, not merely no-exception). The twin pair is a Menhir queue
:Episodic (namespace only, no group_id) and the Graphiti :Episodic it
resolves to (group_id + namespace); flagging either half must act on both.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "parity.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def ns(store: Any) -> Iterator[str]:
    """One unique namespace per test; every node stamped with it is deleted on teardown."""
    value = f"parity-{uuidlib.uuid4()}"
    yield value
    store.execute(
        "MATCH (n) WHERE n.namespace = $ns OR n.group_id = $ns DETACH DELETE n",
        params={"ns": value},
    )


def _seed_view(store: Any, namespace: str, view_uuid: str, episode_uuids: list[str]) -> None:
    store.execute(
        "CREATE (v:Entity {"
        "uuid: $uuid, is_view: true, view_class: 'FACT', view_audience: 'RECALL', "
        "view_current: true, view_kind: 'fact', view_subject: 'subject', view_value: 'value', "
        "name: 'v', episode_uuids: $episode_uuids, namespace: $ns, group_id: $ns})",
        params={"uuid": view_uuid, "episode_uuids": episode_uuids, "ns": namespace},
    )


def _seed_episode(
    store: Any, namespace: str, episode_uuid: str, *, content: str, retired: bool = False,
) -> None:
    store.execute(
        "CREATE (e:Episodic {"
        "uuid: $uuid, content: $content, name: $content, "
        "processing_state: 'PENDING', processing_status: 'pending', "
        "memory_retired: $retired, namespace: $ns, group_id: $ns})",
        params={"uuid": episode_uuid, "content": content, "retired": retired, "ns": namespace},
    )


def _seed_entity(store: Any, namespace: str, entity_uuid: str, *, scope: str = "PERSISTENT") -> None:
    store.execute(
        "CREATE (n:Entity {uuid: $uuid, name: $uuid, scope: $scope, "
        "namespace: $ns, group_id: $ns})",
        params={"uuid": entity_uuid, "scope": scope, "ns": namespace},
    )


def _seed_twin_pair(
    store: Any,
    namespace: str,
    queue_uuid: str,
    twin_uuid: str,
    *,
    content: str = "twin pin",
    queue_flagged: bool | None = True,
    twin_flagged: bool = False,
    twin_retired: bool = False,
) -> None:
    """Queue twin (namespace only, NO group_id) and its Graphiti twin (group_id + namespace)."""
    store.execute(
        "CREATE (q:Episodic {"
        "uuid: $uuid, namespace: $ns, user_flagged: $flagged, "
        "bootstrap_scope: 'general', resolved_episode_uuid: $twin, "
        "content: $content, name: $content})",
        params={
            "uuid": queue_uuid, "ns": namespace, "flagged": queue_flagged,
            "twin": twin_uuid, "content": content,
        },
    )
    store.execute(
        "CREATE (g:Episodic {"
        "uuid: $uuid, group_id: $ns, namespace: $ns, user_flagged: $flagged, "
        "bootstrap_scope: 'general', memory_retired: $retired, "
        "content: $content, name: $content})",
        params={
            "uuid": twin_uuid, "ns": namespace, "flagged": twin_flagged,
            "retired": twin_retired, "content": content,
        },
    )


def _flag_state(store: Any, node_uuid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (n) WHERE n.uuid = $u "
        "RETURN n.user_flagged AS flagged, n.bootstrap_scope AS scope",
        params={"u": node_uuid},
    )
    assert len(rows) == 1
    return dict(rows[0])


class _EraseTwinAfterFirstCall:
    """Delegate to the real execute, erasing the twin right after the first (probe) call."""

    def __init__(self, original_execute: Any, twin_uuid: str) -> None:
        self._original_execute = original_execute
        self._twin_uuid = twin_uuid
        self._calls = 0

    def __call__(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        result = self._original_execute(query, params=params, **kwargs)
        self._calls += 1
        if self._calls == 1:
            self._original_execute(
                "MATCH (g:Episodic {uuid: $u}) SET g.erased_at = $erased_at",
                params={"u": self._twin_uuid, "erased_at": "2026-01-01T00:00:00Z"},
            )
        return result


def test_flag_unflag_twin_pair_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    queue_uuid = f"q-{uuidlib.uuid4()}"
    twin_uuid = f"g-{uuidlib.uuid4()}"
    _seed_twin_pair(store, ns, queue_uuid, twin_uuid)
    # Premise: the queue twin starts flagged, the Graphiti twin does not.
    assert _flag_state(store, queue_uuid) == {"flagged": True, "scope": "general"}
    assert _flag_state(store, twin_uuid) == {"flagged": False, "scope": "general"}
    assert repo.flag_memory(twin_uuid) is True
    assert _flag_state(store, queue_uuid)["flagged"] is True
    assert _flag_state(store, twin_uuid)["flagged"] is True
    assert repo.unflag_memory(queue_uuid) is True
    assert _flag_state(store, queue_uuid) == {"flagged": False, "scope": None}
    assert _flag_state(store, twin_uuid) == {"flagged": False, "scope": None}


def test_fetch_flagged_twin_pair_counted_once_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    queue_uuid = f"q-{uuidlib.uuid4()}"
    twin_uuid = f"g-{uuidlib.uuid4()}"
    _seed_twin_pair(store, ns, queue_uuid, twin_uuid)
    assert repo.flag_memory(twin_uuid) is True
    rows = repo.fetch_flagged_memories(namespace=ns)
    assert len(rows) == 1
    assert rows[0]["uuid"] == queue_uuid
    counts = repo.fetch_flagged_pin_counts(namespace=ns)
    assert sum(counts.values()) == 1
    assert counts == {"general": 1}
    other_ns = f"other-{uuidlib.uuid4()}"
    assert repo.fetch_flagged_memories(namespace=other_ns) == []
    assert sum(repo.fetch_flagged_pin_counts(namespace=other_ns).values()) == 0


def test_flag_memory_derived_view_refused_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    view_uuid = f"view-{uuidlib.uuid4()}"
    _seed_view(store, ns, view_uuid, [])
    with pytest.raises(ValueError, match="Cannot flag a derived View"):
        repo.flag_memory(view_uuid)
    assert _flag_state(store, view_uuid)["flagged"] is None


def test_flag_memory_evidence_projection_refused_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    episode_uuid = f"ep-evidence-{uuidlib.uuid4()}"
    _seed_episode(store, ns, episode_uuid, content="evidence projection")
    store.execute(
        "MATCH (e:Episodic {uuid: $u}) SET e.is_evidence_projection = true",
        params={"u": episode_uuid},
    )
    with pytest.raises(ValueError, match="Cannot flag an evidence projection"):
        repo.flag_memory(episode_uuid)
    assert _flag_state(store, episode_uuid)["flagged"] is None


def test_flag_memory_erased_tombstone_refused_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    episode_uuid = f"ep-erased-{uuidlib.uuid4()}"
    _seed_episode(store, ns, episode_uuid, content="erased tombstone")
    store.execute(
        "MATCH (e:Episodic {uuid: $u}) "
        "SET e.erased_at = $at, e.processing_substage = 'deleted_by_user'",
        params={"u": episode_uuid, "at": "2026-01-01T00:00:00Z"},
    )
    with pytest.raises(ValueError, match="Cannot flag an erased memory"):
        repo.flag_memory(episode_uuid)
    assert _flag_state(store, episode_uuid)["flagged"] is None


def test_flag_memory_erasure_marker_refused_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    episode_uuid = f"ep-marked-{uuidlib.uuid4()}"
    _seed_episode(store, ns, episode_uuid, content="marked episode")
    store.execute(
        "CREATE (:ErasureMarker {subject_uuid: $u, namespace: $ns})",
        params={"u": episode_uuid, "ns": ns},
    )
    with pytest.raises(ValueError, match="Cannot flag an erased memory"):
        repo.flag_memory(episode_uuid)
    assert _flag_state(store, episode_uuid)["flagged"] is None


def test_flag_memory_legacy_structural_refused_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    entity_uuid = f"ent-legacy-{uuidlib.uuid4()}"
    _seed_entity(store, ns, entity_uuid)
    store.execute(
        "MATCH (n:Entity {uuid: $u}) SET n.structure_role = ''",
        params={"u": entity_uuid},
    )
    with pytest.raises(ValueError, match="Cannot flag structural graph node"):
        repo.flag_memory(entity_uuid)
    assert _flag_state(store, entity_uuid)["flagged"] is None


def test_flag_memory_twin_retired_refused_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    queue_uuid = f"q-{uuidlib.uuid4()}"
    twin_uuid = f"g-{uuidlib.uuid4()}"
    _seed_twin_pair(
        store, ns, queue_uuid, twin_uuid, queue_flagged=None, twin_retired=True
    )
    with pytest.raises(ValueError, match="Cannot flag a retired memory"):
        repo.flag_memory(queue_uuid)
    assert _flag_state(store, queue_uuid)["flagged"] is None
    assert _flag_state(store, twin_uuid)["flagged"] is False


def test_flag_memory_race_twin_erased_refused_parity(store: Any, ns: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    queue_uuid = f"q-{uuidlib.uuid4()}"
    twin_uuid = f"g-{uuidlib.uuid4()}"
    _seed_twin_pair(store, ns, queue_uuid, twin_uuid, queue_flagged=None)
    # repo.neo4j is the store; wrap its execute so the twin is erased between
    # flag_memory's probe (first call) and its write.
    original_execute = repo.neo4j.execute
    setattr(repo.neo4j, "execute", _EraseTwinAfterFirstCall(original_execute, twin_uuid))
    try:
        with pytest.raises(ValueError, match="changed concurrently"):
            repo.flag_memory(queue_uuid)
    finally:
        if "execute" in vars(repo.neo4j):
            delattr(repo.neo4j, "execute")
    assert _flag_state(store, queue_uuid)["flagged"] is None
