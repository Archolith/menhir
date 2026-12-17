"""Post-ingest stamping copies pin state from the queue twin to its Graphiti twin.

A flagged queue twin (namespace only, no group_id) and its Graphiti twin
(group_id + namespace) are linked by ``q.resolved_episode_uuid = g.uuid``.
``stamp_ingest_metadata`` must stamp the Graphiti twin from the queue twin's
*current* stored values (user_flagged, bootstrap_scope, pin_priority), never
from the values the worker read at claim time. With no linked queue twin the
worker's ``bootstrap_scope`` is the only source.

Dual-engine: neo4j and falkor, one unique namespace per test.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.episode_stamping import EpisodeStampingRepository
from menhir.infrastructure.graph_backend import build_graph_backend

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "stamping.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def ns(store: Any) -> Iterator[str]:
    """One unique namespace per test; every node stamped with it is deleted on teardown."""
    value = f"stamp-{uuidlib.uuid4().hex}"
    yield value
    store.execute(
        "MATCH (n) WHERE n.namespace = $ns OR n.group_id = $ns DETACH DELETE n",
        params={"ns": value},
    )


def _seed_twin_pair(
    store: Any,
    namespace: str,
    queue_uuid: str,
    twin_uuid: str,
    *,
    content: str = "twin pin",
    queue_flagged: bool = True,
    twin_flagged: bool = False,
    queue_bootstrap_scope: str = "general",
    twin_bootstrap_scope: str = "general",
    queue_pin_priority: int | None = None,
    twin_pin_priority: int | None = None,
) -> None:
    """Queue twin (namespace only, NO group_id) and its Graphiti twin (group_id + namespace)."""
    store.execute(
        "CREATE (q:Episodic {"
        "uuid: $uuid, namespace: $ns, user_flagged: $queue_flagged, "
        "bootstrap_scope: $queue_scope, pin_priority: $queue_prio, "
        "resolved_episode_uuid: $twin, "
        "scope: 'SESSION', freshness: 'ACTIVE', memory_retired: false, "
        "content: $content, name: $content})",
        params={
            "uuid": queue_uuid, "ns": namespace, "queue_flagged": queue_flagged,
            "queue_scope": queue_bootstrap_scope, "queue_prio": queue_pin_priority,
            "twin": twin_uuid, "content": content,
        },
    )
    store.execute(
        "CREATE (g:Episodic {"
        "uuid: $uuid, group_id: $ns, namespace: $ns, user_flagged: $twin_flagged, "
        "bootstrap_scope: $twin_scope, pin_priority: $twin_prio, memory_retired: false, "
        "scope: 'SESSION', freshness: 'ACTIVE', content: $content, name: $content})",
        params={
            "uuid": twin_uuid, "ns": namespace, "twin_flagged": twin_flagged,
            "twin_scope": twin_bootstrap_scope, "twin_prio": twin_pin_priority,
            "content": content,
        },
    )


def _g_state(store: Any, twin_uuid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (g:Episodic {uuid: $u}) "
        "RETURN g.user_flagged AS flagged, g.bootstrap_scope AS scope, g.pin_priority AS priority",
        params={"u": twin_uuid},
    )
    assert len(rows) == 1, f"twin {twin_uuid} not found"
    return dict(rows[0])


def _stamping(store: Any) -> EpisodeStampingRepository:
    stamping = EpisodeStampingRepository()
    stamping.neo4j = store
    return stamping


def _stamp(
    store: Any,
    twin_uuid: str,
    ns: str,
    *,
    bootstrap_scope: str | None = "general",
) -> None:
    _stamping(store).stamp_ingest_metadata(
        node_uuids=[twin_uuid],
        edge_uuids=[],
        session_id="session-1",
        user_id="user-1",
        source="test",
        source_confidence=1.0,
        namespace=ns,
        bootstrap_scope=bootstrap_scope,
    )


def test_stamp_after_unflag_clears_pin(store: Any, ns: str) -> None:
    """(1) q flagged general prio 5 at claim; unflag before stamp; stamp scope general
    -> g unflagged, scope null, priority null."""
    repo = build_graph_backend(store).memory_queries()
    q = f"q-{uuidlib.uuid4().hex}"
    g = f"g-{uuidlib.uuid4().hex}"
    _seed_twin_pair(
        store, ns, q, g,
        queue_flagged=True, queue_bootstrap_scope="general", queue_pin_priority=5,
    )
    assert repo.unflag_memory(q) is True
    _stamp(store, g, ns, bootstrap_scope="general")
    assert _g_state(store, g) == {"flagged": False, "scope": None, "priority": None}


def test_stamp_picks_up_flag_before_stamp(store: Any, ns: str) -> None:
    """(2) q unflagged, stamp scope None; flag q (scope general, prio 9) before stamp
    -> g flagged, scope general, priority 9."""
    repo = build_graph_backend(store).memory_queries()
    q = f"q-{uuidlib.uuid4().hex}"
    g = f"g-{uuidlib.uuid4().hex}"
    _seed_twin_pair(
        store, ns, q, g,
        queue_flagged=False, queue_bootstrap_scope="general", queue_pin_priority=None,
    )
    assert repo.flag_memory(q, bootstrap_scope="general", pin_priority=9) is True
    _stamp(store, g, ns, bootstrap_scope=None)
    assert _g_state(store, g) == {"flagged": True, "scope": "general", "priority": 9}


def test_stamp_takes_directly_set_priority(store: Any, ns: str) -> None:
    """(3) q flagged prio 5; set q.pin_priority=77 directly before stamp
    -> g.pin_priority 77."""
    q = f"q-{uuidlib.uuid4().hex}"
    g = f"g-{uuidlib.uuid4().hex}"
    _seed_twin_pair(
        store, ns, q, g,
        queue_flagged=True, queue_bootstrap_scope="general", queue_pin_priority=5,
    )
    store.execute(
        "MATCH (q:Episodic {uuid: $u}) SET q.pin_priority = $p",
        params={"u": q, "p": 77},
    )
    _stamp(store, g, ns, bootstrap_scope=None)
    assert _g_state(store, g)["priority"] == 77


def test_stamp_after_link_then_unflag_stays_unflagged(store: Any, ns: str) -> None:
    """(4) q linked, unflag clears both, then stamp scope general -> g stays unflagged."""
    repo = build_graph_backend(store).memory_queries()
    q = f"q-{uuidlib.uuid4().hex}"
    g = f"g-{uuidlib.uuid4().hex}"
    _seed_twin_pair(
        store, ns, q, g,
        queue_flagged=True, queue_bootstrap_scope="general", queue_pin_priority=5,
    )
    assert repo.unflag_memory(q) is True
    _stamp(store, g, ns, bootstrap_scope="general")
    assert _g_state(store, g) == {"flagged": False, "scope": None, "priority": None}


def test_stamp_with_no_linked_queue_twin_uses_worker_scope(store: Any, ns: str) -> None:
    """(5) g with no linked q: stamp scope general -> g flagged true, scope general."""
    g = f"g-{uuidlib.uuid4().hex}"
    store.execute(
        "CREATE (g:Episodic {"
        "uuid: $uuid, group_id: $ns, namespace: $ns, user_flagged: false, "
        "bootstrap_scope: null, pin_priority: null, memory_retired: false, "
        "scope: 'SESSION', freshness: 'ACTIVE', content: 'orphan', name: 'orphan'})",
        params={"uuid": g, "ns": ns},
    )
    _stamp(store, g, ns, bootstrap_scope="general")
    assert _g_state(store, g) == {"flagged": True, "scope": "general", "priority": None}
