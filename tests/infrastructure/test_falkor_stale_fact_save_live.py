"""#258: a publish holding an old copy of a fact never revives or recreates it, on either engine.

Graphiti reads a fact, spends time in the LLM, and saves its copy back. Another writer may end or
delete the fact in between. Every publish here goes through Graphiti's bulk write with a fact read
from the store before that happens and the production fence.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure import publish_fence as pf
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from tests.infrastructure import test_falkor_one_command_publish_live as one_command

pytestmark = pytest.mark.online

backend = one_command.backend

_EARLY = datetime(2026, 12, 5, tzinfo=UTC)
_MID = datetime(2026, 12, 10, 8, 30, 0, 250000, tzinfo=UTC)
_LATE = datetime(2026, 12, 15, tzinfo=UTC)


@pytest.fixture
async def seeded(backend: tuple[Any, Any]) -> AsyncIterator[tuple[Any, Any, Any, Any]]:
    """A store with one live fact, and the copy of it Graphiti read."""
    from graphiti_core.edges import EntityEdge

    store, driver = backend
    g = one_command._Graph("stale-" + uuid4().hex[:10])
    await one_command._seed(store, driver, g)
    stale = await EntityEdge.get_by_uuid(driver, g.old_fact)
    await stale.load_fact_embedding(driver)
    yield store, driver, g, stale


def _stamp(store: Any, value: datetime | None) -> Any:
    if value is None:
        return None
    return encode_instant(value) if isinstance(store, FalkorLiteRepository) else value


def _end(store: Any, uuid: str, expired_at: datetime, invalid_at: datetime | None) -> None:
    store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() SET r.expired_at = $e, r.invalid_at = $i",
        {"u": uuid, "e": _stamp(store, expired_at), "i": _stamp(store, invalid_at)},
    )


def _delete(store: Any, uuid: str) -> None:
    store.execute("MATCH ()-[r:RELATES_TO {uuid: $u}]->() DELETE r", {"u": uuid})


def _instants(store: Any, uuid: str) -> tuple[datetime | None, datetime | None]:
    [row] = store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() "
        "RETURN toString(r.expired_at) AS expired, toString(r.invalid_at) AS invalid",
        {"u": uuid},
    )
    return tuple(  # type: ignore[return-value]
        None if row[key] is None else datetime.fromisoformat(row[key].replace("Z", "+00:00"))
        for key in ("expired", "invalid")
    )


def _facts(store: Any, g: Any) -> list[str]:
    rows = store.execute(
        "MATCH ()-[r:RELATES_TO]->() WHERE r.group_id = $ns RETURN r.uuid AS uuid", {"ns": g.ns}
    )
    return sorted(row["uuid"] for row in rows)


async def _publish(store: Any, driver: Any, g: Any, facts: list[Any], *, nodes: bool = True) -> None:
    from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode
    from graphiti_core.utils.bulk_utils import add_nodes_and_edges_bulk

    twin = EpisodicNode(
        uuid=g.twin, name="ep1", group_id=g.ns, source=EpisodeType.message,
        source_description="test", content="Ada again.", valid_at=_LATE, created_at=_LATE,
    )
    entities = [
        EntityNode(uuid=uuid, name=name, group_id=g.ns, summary=name, created_at=_EARLY,
                   name_embedding=[0.0, 0.0, 1.0], labels=["Entity"])
        for uuid, name in ((g.ada, "Ada"), (g.paris, "Paris"))
    ]
    await add_nodes_and_edges_bulk(
        driver, [twin], [], entities if nodes else [], facts, embedder=None,
        publish_fence=one_command._fence(g, store, (), capture=True), fence_episode_uuid=g.twin,
        previous_episode_uuids=[g.ep0],
    )


def _linked(store: Any, g: Any) -> bool:
    [row] = store.execute(
        "MATCH (q:Episodic {uuid: $q}) RETURN q.resolved_episode_uuid AS twin", {"q": g.q}
    )
    return row["twin"] == g.twin


@pytest.mark.timeout(120)
@pytest.mark.parametrize("nodes", [True, False], ids=["endpoints-saved", "endpoints-only-stored"])
async def test_a_stale_save_keeps_a_fact_ended(seeded: tuple[Any, Any, Any, Any], nodes: bool) -> None:
    store, driver, g, stale = seeded
    _end(store, g.old_fact, _MID, _EARLY)
    stale.episodes = [*stale.episodes, g.twin]
    await _publish(store, driver, g, [stale], nodes=nodes)
    assert _linked(store, g)
    assert _instants(store, g.old_fact) == (_MID, _EARLY)
    # The rest of the save still lands.
    [row] = store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.episodes AS episodes, r.fact AS fact",
        {"u": g.old_fact},
    )
    assert row == {"episodes": [g.ep0, g.twin], "fact": "Ada lives in Paris"}


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("stored", "saved", "kept"),
    [
        ((_EARLY, _EARLY), (_LATE, _MID), (_EARLY, _EARLY)),
        ((_LATE, _MID), (_EARLY, _EARLY), (_EARLY, _EARLY)),
        ((_EARLY, None), (_LATE, _MID), (_EARLY, _MID)),
        ((_LATE, _EARLY), (_MID, None), (_MID, _EARLY)),
        # Not expired in the store: the save's own values stand.
        ((None, _EARLY), (None, _LATE), (None, _LATE)),
    ],
    ids=["stored-earlier", "saved-earlier", "stored-no-end", "saved-no-end", "stored-live"],
)
async def test_the_earliest_end_wins(
    seeded: tuple[Any, Any, Any, Any],
    stored: tuple[Any, Any], saved: tuple[Any, Any], kept: tuple[Any, Any],
) -> None:
    store, driver, g, stale = seeded
    _end(store, g.old_fact, *stored)
    stale.expired_at, stale.invalid_at = saved
    await _publish(store, driver, g, [stale])
    assert _instants(store, g.old_fact) == kept


@pytest.mark.timeout(120)
@pytest.mark.parametrize("nodes", [True, False], ids=["endpoints-saved", "endpoints-only-stored"])
async def test_a_deleted_fact_is_not_recreated(seeded: tuple[Any, Any, Any, Any], nodes: bool) -> None:
    """The publish still commits, with the new fact beside the skipped one."""
    store, driver, g, stale = seeded
    _delete(store, g.old_fact)
    fresh = _new_fact(g)
    await _publish(store, driver, g, [stale, fresh], nodes=nodes)
    assert _linked(store, g)
    assert _facts(store, g) == [g.new_fact]


def _new_fact(g: Any) -> Any:
    from graphiti_core.edges import EntityEdge

    return EntityEdge(
        uuid=g.new_fact, group_id=g.ns, source_node_uuid=g.ada, target_node_uuid=g.paris,
        created_at=_LATE, name="VISITED", fact="Ada visited Paris", episodes=[g.twin],
        valid_at=_LATE, fact_embedding=[0.0, 1.0, 0.0],
    )


@pytest.mark.timeout(120)
async def test_a_saved_fact_keeps_a_searchable_vector(seeded: tuple[Any, Any, Any, Any]) -> None:
    from graphiti_core.search.search_filters import SearchFilters
    from graphiti_core.search.search_utils import edge_similarity_search

    store, driver, g, stale = seeded
    if not isinstance(store, FalkorLiteRepository):
        pytest.skip("Neo4j vectors have no separate storage type")
    stale.fact_embedding = [0.0, 0.0, 1.0]
    await _publish(store, driver, g, [stale, _new_fact(g)])
    for vector, uuid in (([0.0, 0.0, 1.0], g.old_fact), ([0.0, 1.0, 0.0], g.new_fact)):
        found = await edge_similarity_search(
            driver, vector, None, None, SearchFilters(), group_ids=[g.ns], min_score=0.99
        )
        assert [edge.uuid for edge in found] == [uuid]


@pytest.mark.timeout(120)
async def test_a_missing_endpoint_still_fails_the_publish(
    seeded: tuple[Any, Any, Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The skip is for deleted facts only: a saved fact whose endpoint is gone rolls back."""
    from menhir.infrastructure import falkor_publish as fp

    store, driver, g, stale = seeded
    if not isinstance(store, FalkorLiteRepository):
        pytest.skip("the link count check is part of the one-command publish")
    stale.target_node_uuid = "not-an-entity"
    monkeypatch.setattr(fp, "_link_endpoints_saved", lambda *_: True)
    with pytest.raises(pf.PublishFenced) as refused:
        await _publish(store, driver, g, [stale])
    assert refused.value.reason == "links_not_written"
    assert not _linked(store, g)


@pytest.mark.timeout(120)
async def test_the_stored_copy_is_found_by_index(tmp_path: Path) -> None:
    """A publish saves up to 512 facts, so finding each stored copy must not scan every fact."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor_publish import fact_save_cypher

    store = FalkorLiteRepository(tmp_path / "plan.rdb")
    try:
        driver = store.graphiti_driver()
        await store.graphiti_schema_settled()
        await driver.build_indices_and_constraints()
        store.execute(
            "CREATE (a:Entity {uuid: 'a'}) CREATE (b:Entity {uuid: 'b'}) "
            "CREATE (a)-[:RELATES_TO {uuid: 'seed'}]->(b)"
        )
        row = {"uuid": "f", "source_node_uuid": "a", "target_node_uuid": "b",
               "fact_embedding": [1.0, 0.0], "expired_at": None, "invalid_at": None}
        graph = store._get_db().select_graph(store.database)
        plan = graph.explain(fact_save_cypher(loaded=True), {"entity_edges": [row]})
        text = str(plan)
        assert "Edge By Index Scan" in text, text
        await driver.close()
    finally:
        store.close()
