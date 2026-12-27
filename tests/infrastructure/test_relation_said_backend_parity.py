"""Relation-said entity reads on BOTH graph engines, through the production entry point.

``find_entities_by_relation_said`` returns the entities an episode in a namespace called by a
relation ("my brother"), so a later typed claim whose subject is that relation can bind. These
tests build the same graph on Neo4j and FalkorDBLite and assert the exact rows each engine
produces: a match found, another namespace not found, a retired episode's surface ignored, a
retired entity ignored, and ``"r":"brother"`` never matching a surface for "brother-in-law".

The read is driven through ``MemoryGraphAdapter(neo4j=store)``. All names are invented.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

_T1 = "2023-01-01T00:00:00+00:00"
_T2 = "2023-05-20T00:00:00+00:00"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "relation-said.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _surface(name: str, role: str | None = None, kind: str = "PERSON") -> str:
    payload: dict[str, str] = {"k": kind, "s": name}
    if role is not None:
        payload["r"] = role
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _ids(store: Any, namespace: str = "default", role: str = "brother") -> list[dict[str, str]]:
    adapter = MemoryGraphAdapter(neo4j=store)
    return adapter.find_entities_by_relation_said(namespace=namespace, role=role, limit=3)


@pytest.fixture
def relation_graph(store: Any) -> Iterator[dict[str, str]]:
    """One entity called "my brother", one called "my brother-in-law", plus a plain name."""

    tag = f"test-relation-said-{uuidlib.uuid4()}"
    ids = {
        "bro": f"{tag}-bro", "inlaw": f"{tag}-inlaw", "plain": f"{tag}-plain",
        "ep": f"{tag}-ep", "ep2": f"{tag}-ep2",
    }
    store.execute(
        """
        CREATE (bro:Entity {uuid:$bro, name:'Adam Kin', test_tag:$t, namespace:'default',
                            group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (inlaw:Entity {uuid:$inlaw, name:'Bella Kin', test_tag:$t, namespace:'default',
                              group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (plain:Entity {uuid:$plain, name:'Cara Friend', test_tag:$t, namespace:'default',
                              group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (ep:Episodic {uuid:$ep, name:'episode one', test_tag:$t, group_id:'default',
                             namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (ep2:Episodic {uuid:$ep2, name:'episode two', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2})
        CREATE (ep)-[:MENTIONS {surfaces:$surf_bro}]->(bro)
        CREATE (ep)-[:MENTIONS {surfaces:$surf_inlaw}]->(inlaw)
        CREATE (ep)-[:MENTIONS {surfaces:$surf_plain}]->(plain)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2,
            "surf_bro": [_surface("my brother", role="brother")],
            "surf_inlaw": [_surface("my brother-in-law", role="brother-in-law")],
            "surf_plain": [_surface("Cara Friend")],
        },
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_match_found(store: Any, relation_graph: dict[str, str]) -> None:
    """Fails if the entity an episode called "my brother" is not returned."""

    rows = _ids(store, role="brother")
    assert rows == [{"uuid": relation_graph["bro"], "name": "Adam Kin"}]


@pytest.mark.online
def test_brother_does_not_match_brother_in_law_surface(
    store: Any, relation_graph: dict[str, str]
) -> None:
    """Fails if ``"r":"brother"`` matches the "brother-in-law" surface by prefix."""

    rows = _ids(store, role="brother")
    assert {row["uuid"] for row in rows} == {relation_graph["bro"]}
    assert relation_graph["inlaw"] not in {row["uuid"] for row in rows}
    assert _ids(store, role="brother-in-law") == [
        {"uuid": relation_graph["inlaw"], "name": "Bella Kin"}
    ]


@pytest.mark.online
def test_other_namespace_not_found(store: Any, relation_graph: dict[str, str]) -> None:
    """Fails if a relation surface in another namespace leaks into the default lookup."""

    assert _ids(store, namespace="other-ns", role="brother") == []


@pytest.fixture
def retired_graph(store: Any) -> Iterator[dict[str, str]]:
    """A retired episode's surface and a retired entity's surface, each with a live counterpart."""

    tag = f"test-relation-said-retired-{uuidlib.uuid4()}"
    ids = {
        "live_ep": f"{tag}-live-ep", "retired_ep": f"{tag}-retired-ep",
        "live_ent": f"{tag}-live-ent", "retired_ent": f"{tag}-retired-ent",
        "only_retired_ep": f"{tag}-only-retired-ep",
        "only_retired": f"{tag}-only-retired",
    }
    store.execute(
        """
        CREATE (le:Episodic {uuid:$live_ep, name:'live episode', test_tag:$t, group_id:'default',
                             namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (re:Episodic {uuid:$retired_ep, name:'retired episode', test_tag:$t,
                             group_id:'default', namespace:'default', valid_at:$t2,
                             created_at:$t2, memory_retired:true})
        CREATE (ore:Episodic {uuid:$only_retired_ep, name:'only retired episode', test_tag:$t,
                              group_id:'default', namespace:'default', valid_at:$t2,
                              created_at:$t2, memory_retired:true})
        CREATE (lent:Entity {uuid:$live_ent, name:'Dan Kin', test_tag:$t, namespace:'default',
                             group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (rent:Entity {uuid:$retired_ent, name:'Eve Kin', test_tag:$t, namespace:'default',
                             group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT',
                             memory_retired:true})
        CREATE (oren:Entity {uuid:$only_retired, name:'Fay Kin', test_tag:$t, namespace:'default',
                             group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (le)-[:MENTIONS {surfaces:$surf_live}]->(lent)
        CREATE (re)-[:MENTIONS {surfaces:$surf_live}]->(lent)
        CREATE (le)-[:MENTIONS {surfaces:$surf_live}]->(rent)
        CREATE (ore)-[:MENTIONS {surfaces:$surf_live}]->(oren)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2,
            "surf_live": [_surface("my brother", role="brother")],
        },
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_retired_episode_surface_ignored(store: Any, retired_graph: dict[str, str]) -> None:
    """Fails if an entity mentioned ONLY by a retired episode is returned."""

    rows = _ids(store, role="brother")
    uuids = {row["uuid"] for row in rows}
    assert retired_graph["only_retired"] not in uuids
    # The live episode still mentions the live entity, so it is returned.
    assert retired_graph["live_ent"] in uuids


@pytest.mark.online
def test_retired_entity_ignored(store: Any, retired_graph: dict[str, str]) -> None:
    """Fails if an entity with the retired marker is returned even when a live episode mentions it."""

    rows = _ids(store, role="brother")
    assert retired_graph["retired_ent"] not in {row["uuid"] for row in rows}
