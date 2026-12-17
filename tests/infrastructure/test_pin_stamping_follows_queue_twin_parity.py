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
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.episode_stamping import EpisodeStampingRepository
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j import Neo4jRepository

pytestmark = [pytest.mark.online]


@contextmanager
def _temporary_falkor_store(tmp_path: Path) -> Iterator[FalkorLiteRepository]:
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "stamping.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    with _temporary_falkor_store(tmp_path) as repo:
        yield repo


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


@pytest.fixture(params=["neo4j", "falkor"])
def stamp_trace_fixture(
    request: pytest.FixtureRequest, tmp_path: Path,
) -> Iterator[tuple[Neo4jRepository | FalkorLiteRepository, tuple[str, str, str]]]:
    # Reuse the guarded Neo4j test driver without the general fixture's whole-graph cleanup.
    store_context = (
        nullcontext(request.getfixturevalue("_session_neo4j_repo"))
        if request.param == "neo4j"
        else _temporary_falkor_store(tmp_path)
    )
    ids = (uuidlib.uuid4().hex, uuidlib.uuid4().hex, uuidlib.uuid4().hex)
    with store_context as trace_store:
        try:
            yield trace_store, ids
        finally:
            trace_store.execute(
                "MATCH (n) WHERE n.uuid IN $uuids DELETE n",
                params={"uuids": list(ids)},
            )


@pytest.mark.parametrize(("scope_input", "expected_stamp", "existing_group"), [
    pytest.param({}, "default", "", id="omitted"),
    pytest.param({"namespace": "default"}, "default", "", id="default-alias"),
    pytest.param({"namespace": ""}, "", "", id="explicit-internal-empty"),
    pytest.param({"namespace": "TraceNamed"}, "TraceNamed", "TraceNamed", id="named"),
])
def test_ingest_stamp_namespace_at_native_dispatch(
    stamp_trace_fixture: tuple[Neo4jRepository | FalkorLiteRepository, tuple[str, str, str]],
    monkeypatch: pytest.MonkeyPatch,
    scope_input: dict[str, str],
    expected_stamp: str,
    existing_group: str,
) -> None:
    """Trace the current direct node writer, not the coordinated fence/canonical cutover."""
    store, (episode, entity, neighbor) = stamp_trace_fixture
    store.execute(
        "CREATE (:Episodic {uuid: $episode, group_id: $group_id, scope: 'SESSION'}), "
        "(:Entity {uuid: $entity, group_id: $group_id, scope: 'SESSION'}), "
        "(:Episodic {uuid: $neighbor, group_id: $group_id, scope: 'SESSION'})",
        params={"episode": episode, "entity": entity, "neighbor": neighbor, "group_id": existing_group},
    )

    calls: list[tuple[str, dict[str, Any]]] = []
    # Observe final client calls but still execute both statements on the real
    # disposable graph. Stop observing before the separate persisted-state read.
    with monkeypatch.context() as patch:
        if isinstance(store, FalkorLiteRepository):
            client = store._get_db()
            select_graph = client.select_graph

            def traced_graph(name: str) -> Any:
                graph = select_graph(name)
                query = graph.query

                def traced_query(cypher: str, params: dict[str, Any], **kwargs: Any) -> Any:
                    calls.append((cypher, dict(params)))
                    return query(cypher, params, **kwargs)

                patch.setattr(graph, "query", traced_query)
                return graph

            patch.setattr(client, "select_graph", traced_graph)
        else:
            driver = store._get_driver()
            open_session = driver.session

            def traced_session(**kwargs: Any) -> Any:
                session = open_session(**kwargs)
                run = session.run

                def traced_run(
                    cypher: str, parameters: dict[str, Any] | None = None, **bindings: Any,
                ) -> Any:
                    calls.append((cypher, (parameters or {}) | bindings))
                    return run(cypher, parameters, **bindings)

                patch.setattr(session, "run", traced_run)
                return session

            patch.setattr(driver, "session", traced_session)

        result = _stamping(store).stamp_ingest_metadata(
            node_uuids=[episode, entity],
            edge_uuids=[],
            session_id="stamp-session",
            user_id="stamp-user",
            source="stamp-fixture",
            source_confidence=0.75,
            **scope_input,
        )

    assert (result.nodes_touched, result.edges_touched) == (2, 0)
    (episode_cypher, episode_params), (entity_cypher, entity_params) = calls
    assert "MATCH (n:Episodic)" in episode_cypher
    assert "n.namespace = $namespace" in episode_cypher
    assert "MATCH (n:Entity)" in entity_cypher
    assert "coalesce(n.namespace, $namespace)" in entity_cypher
    for params in (episode_params, entity_params):
        if isinstance(store, FalkorLiteRepository):
            # The Falkor adapter also receives generated clocks, not scope keys.
            now = params.pop("episode_now")
            assert isinstance(now, str) and now
            assert params.pop("fence_now") == now
    expected = {
        "namespace": expected_stamp,
        "uuids": [episode, entity],
        "session_id": "stamp-session",
        "user_id": "stamp-user",
        "source": "stamp-fixture",
        "source_confidence": 0.75,
    }
    assert episode_params == {**expected, "bootstrap_scope": None}
    assert entity_params == expected

    rows = store.execute(
        "MATCH (n) WHERE n.uuid IN $uuids "
        "RETURN n.uuid AS uuid, n.namespace AS namespace, n.group_id AS group_id",
        params={"uuids": [episode, entity, neighbor]},
    )
    assert len(rows) == 3
    assert {row["uuid"]: (row["namespace"], row["group_id"]) for row in rows} == {
        episode: (expected_stamp, existing_group),
        entity: (expected_stamp, existing_group),
        neighbor: (None, existing_group),
    }
