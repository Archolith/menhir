"""Identity proposals on BOTH graph engines, through the production backend op.

``GraphBackend.fetch_identity_proposals`` reads the ``p`` proposal uuids off the NEWEST live
MENTIONS surfaces of visible ``person`` entities. The LIMIT applies to the (newest-first) edges,
both the mentioning episode and the mentioned entity are filtered, and a self-pair, a non-``person``
proposed entity, or a pair whose two nodes sit in different namespaces is dropped. With
``namespace=None`` the two nodes' normalised namespaces are compared explicitly (I5).

These tests build the same graph on Neo4j and FalkorDBLite and assert the exact rows each engine
returns. All names are invented.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository

_T1 = "2023-01-01T00:00:00+00:00"
_T2 = "2023-05-20T00:00:00+00:00"
_T3 = "2023-09-01T00:00:00+00:00"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "identity-proposals.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _surface(name: str, proposed: str | None = None, kind: str = "person") -> str:
    payload: dict[str, Any] = {"k": kind, "s": name}
    if proposed is not None:
        payload["p"] = proposed
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _proposals(store: Any, namespace: str | None = "default", limit: int = 50,
               entity_uuids: list[str] | None = None):
    return build_graph_backend(store).fetch_identity_proposals(
        namespace=namespace, limit=limit, entity_uuids=entity_uuids
    )


@pytest.fixture
def proposals_graph(store: Any) -> Iterator[dict[str, str]]:
    """A valid pair in each of two silos, plus a self, a non-person and a cross-silo proposal."""

    tag = f"test-identity-proposals-{uuidlib.uuid4()}"
    ids = {
        "e": f"{tag}-e", "proposed": f"{tag}-proposed", "org": f"{tag}-org",
        "foreign_e": f"{tag}-foreign-e", "foreign_p": f"{tag}-foreign-p",
        "ep1": f"{tag}-ep1", "ep2": f"{tag}-ep2", "ep_foreign": f"{tag}-ep-foreign",
    }
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Dana Person', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (p:Entity {uuid:$proposed, name:'Dana P.', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (o:Entity {uuid:$org, name:'Acme Org', entity_kind:'organization', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (fe:Entity {uuid:$foreign_e, name:'Foreign Person', entity_kind:'person', test_tag:$t,
                           namespace:'other-ns', group_id:'other-ns', freshness:'ACTIVE',
                           scope:'PERSISTENT'})
        CREATE (fp:Entity {uuid:$foreign_p, name:'Foreign Peer', entity_kind:'person', test_tag:$t,
                           namespace:'other-ns', group_id:'other-ns', freshness:'ACTIVE',
                           scope:'PERSISTENT'})
        CREATE (ep1:Episodic {uuid:$ep1, name:'first', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (ep2:Episodic {uuid:$ep2, name:'second', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2})
        CREATE (epf:Episodic {uuid:$ep_foreign, name:'foreign', test_tag:$t, group_id:'other-ns',
                              namespace:'other-ns', valid_at:$t3, created_at:$t3})
        CREATE (ep1)-[:MENTIONS {surfaces:$s1}]->(e)
        CREATE (ep2)-[:MENTIONS {surfaces:$s2}]->(e)
        CREATE (epf)-[:MENTIONS {surfaces:$sf}]->(fe)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2, "t3": _T3,
            "s1": [_surface("Dana Person", proposed=ids["proposed"])],
            "s2": [
                _surface("Dana Person", proposed=ids["e"]),   # self-pair -> dropped
                _surface("Dana Person", proposed=ids["org"]),  # non-person target -> dropped
                _surface("Dana Person", proposed=ids["foreign_p"]),  # other silo -> dropped
            ],
            "sf": [_surface("Foreign Person", proposed=ids["foreign_p"])],  # valid pair, other silo
        },
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_returns_only_well_formed_person_pairs(store: Any, proposals_graph: dict[str, str]) -> None:
    """Fails if a self-pair, a non-person target, or a foreign pair leaks into the read."""

    result = _proposals(store, namespace="default")
    rows = result["proposals"]
    assert rows == [{
        "entity_uuid": proposals_graph["e"],
        "proposed_uuid": proposals_graph["proposed"],
        "namespace": "default",
        "episode_uuid": proposals_graph["ep1"],
        "name": "Dana Person",
        "b": None,
        "c": None,
    }]


@pytest.mark.online
def test_namespace_none_compares_node_namespaces(store: Any, proposals_graph: dict[str, str]) -> None:
    """I5: with namespace=None the two nodes' normalised namespaces are compared explicitly."""

    rows = _proposals(store, namespace=None)["proposals"]
    pairs = {(row["entity_uuid"], row["proposed_uuid"]) for row in rows}
    # A pair is listed only when both of its nodes sit in one silo, whichever silo that is.
    assert (proposals_graph["e"], proposals_graph["foreign_p"]) not in pairs
    assert (proposals_graph["foreign_e"], proposals_graph["foreign_p"]) in pairs
    assert (proposals_graph["e"], proposals_graph["proposed"]) in pairs


@pytest.mark.online
def test_namespace_isolation(store: Any, proposals_graph: dict[str, str]) -> None:
    """Fails if another namespace's proposals leak into the default read."""

    assert _proposals(store, namespace="other-ns")["proposals"] == [
        {
            "entity_uuid": proposals_graph["foreign_e"],
            "proposed_uuid": proposals_graph["foreign_p"],
            "namespace": "other-ns",
            "episode_uuid": proposals_graph["ep_foreign"],
            "name": "Foreign Person",
            "b": None,
            "c": None,
        }
    ]


@pytest.mark.online
def test_limit_applies_before_expansion(store: Any, proposals_graph: dict[str, str]) -> None:
    """Fails if the edge cap is not detected as ``sampled``."""

    result = _proposals(store, namespace="default", limit=1)
    assert result["sampled"] is True


@pytest.mark.online
def test_entity_uuids_filter_restricts_the_read(store: Any, proposals_graph: dict[str, str]) -> None:
    """``entity_uuids`` restricts to the named mentioning entities (``n.uuid IN $entity_uuids``).

    Fails if the parameter is ignored, or if it widens the read instead of narrowing it. A uuid
    that names no mentioning entity returns no rows; the named one returns only its own pair.
    """
    ids = proposals_graph
    # Only the entity ``e`` is named -> only its pair is returned.
    only_e = _proposals(store, namespace="default", entity_uuids=[ids["e"]])["proposals"]
    assert only_e == [{
        "entity_uuid": ids["e"],
        "proposed_uuid": ids["proposed"],
        "namespace": "default",
        "episode_uuid": ids["ep1"],
        "name": "Dana Person",
        "b": None,
        "c": None,
    }]
    # Naming only a foreign entity returns nothing in the ``default`` silo.
    default_only_foreign = _proposals(
        store, namespace="default", entity_uuids=[ids["foreign_e"]]
    )["proposals"]
    assert default_only_foreign == []
    # The empty filter matches nothing at all.
    assert _proposals(store, namespace="default", entity_uuids=[])["proposals"] == []


@pytest.mark.online
def test_public_repository_method_delegates(store: Any, proposals_graph: dict[str, str]) -> None:
    """Fails if the public entry points (repository, adapter) diverge from the backend op."""

    expected = _proposals(store, namespace="default")
    assert MemoryQueryRepository(store).fetch_identity_proposals(
        namespace="default", limit=50
    ) == expected
    assert MemoryGraphAdapter(neo4j=store).fetch_identity_proposals(
        namespace="default", limit=50
    ) == expected
