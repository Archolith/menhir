"""No entity lookup serves text from an erased, withheld or erasing row, on BOTH graph engines.

A row is hidden when it is tombstoned (``erased_at``), withheld (``rederive_pending``,
``activation_pending``), named by an ``ErasureMarker``, or in a silo whose erase holds the
namespace fence. The guard applies to the entity itself and, for reads of what episodes said,
to the mentioning episode. An idle or missing fence hides nothing.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.candidate_approval_repository import fetch_mention_candidates
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

_T = "2023-05-20T00:00:00+00:00"
_SURFACE = json.dumps(
    {"k": "person", "r": "brother", "s": "my brother"}, sort_keys=True, separators=(",", ":")
)


def _proposal_surface(proposed_uuid: str) -> str:
    """A surface carrying the ``p`` identity-proposal key, exactly as the ingest writer encodes it."""
    return json.dumps(
        {"k": "person", "p": proposed_uuid, "s": "Adam Kin"},
        sort_keys=True,
        separators=(",", ":"),
    )


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "lookup-guards.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def graph(store: Any) -> Iterator[dict[str, str]]:
    """``entity`` mentioned by ``episode``, with one fact to ``other``, in a silo of its own."""

    tag = f"test-lookup-guards-{uuidlib.uuid4()}"
    ids = {
        "ns": tag, "entity": f"{tag}-entity", "other": f"{tag}-other",
        "episode": f"{tag}-episode", "fact": f"{tag}-fact",
    }
    store.execute(
        """
        CREATE (n:Entity {uuid:$entity, name:'Adam Kin', entity_kind:'person', namespace:$ns,
                          group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT', test_tag:$ns})
        CREATE (o:Entity {uuid:$other, name:'Cara Friend', entity_kind:'person', namespace:$ns,
                          group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT', test_tag:$ns})
        CREATE (e:Episodic {uuid:$episode, name:'episode', namespace:$ns, group_id:$ns,
                            valid_at:$at, created_at:$at, test_tag:$ns})
        CREATE (e)-[:MENTIONS {surfaces:$surfaces}]->(n)
        CREATE (n)-[:RELATES_TO {uuid:$fact, name:'KNOWS', fact:'Adam knows Cara', namespace:$ns,
                                 group_id:$ns, valid_at:$at, created_at:$at,
                                 episodes:[$episode]}]->(o)
        """,
        params={**ids, "at": _T, "surfaces": [_SURFACE, _proposal_surface(ids["other"])]},
    )
    yield ids
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


_Lookup = Callable[[Any, dict[str, str]], bool]


def _entity(store: Any, ids: dict[str, str]) -> bool:
    row = MemoryGraphAdapter(neo4j=store).fetch_profile_entity(
        node_uuid=ids["entity"], namespace=ids["ns"]
    )
    return row is not None


def _kinds(store: Any, ids: dict[str, str]) -> bool:
    return ids["entity"] in build_graph_backend(store).fetch_entity_kinds(
        [ids["entity"], ids["other"]], ids["ns"]
    )


def _listed(store: Any, ids: dict[str, str]) -> bool:
    rows = MemoryGraphAdapter(neo4j=store).list_profile_entities(
        namespace=ids["ns"], kind=None, limit=50, after=None
    )
    return ids["entity"] in {row["uuid"] for row in rows}


def _facts(store: Any, ids: dict[str, str]) -> bool:
    return bool(MemoryGraphAdapter(neo4j=store).fetch_profile_facts(
        node_uuids=[ids["entity"]], namespace=ids["ns"], limit=50
    ))


def _by_relation(store: Any, ids: dict[str, str]) -> bool:
    return bool(MemoryGraphAdapter(neo4j=store).find_entities_by_relation_said(
        namespace=ids["ns"], role="brother", limit=3
    ))


def _approval_mentions(store: Any, ids: dict[str, str]) -> bool:
    return bool(fetch_mention_candidates(
        store, episode_uuid=ids["episode"], namespace=ids["ns"]
    ))


def _mentions(store: Any, ids: dict[str, str]) -> bool:
    read = build_graph_backend(store).fetch_profile_mentions(
        node_uuids=[ids["entity"]], namespace=ids["ns"], surface_limit=50
    )
    # The count and the surfaces come from two queries; both must agree.
    assert bool(read["mention_count"]) == bool(read["surfaces"])
    return bool(read["surfaces"])


def _identity(store: Any, ids: dict[str, str]) -> bool:
    return bool(build_graph_backend(store).fetch_identity_evidence(
        node_uuid=ids["entity"], namespace=ids["ns"]
    ))


def _bands(store: Any, ids: dict[str, str]) -> bool:
    return bool(build_graph_backend(store).fetch_mention_bands(
        node_uuid=ids["entity"], namespace=ids["ns"]
    )["mentions"])


def _proposals(store: Any, ids: dict[str, str]) -> bool:
    """The identity-proposal read filters BOTH the mentioned entity and the episode (I5/I7)."""
    return bool(build_graph_backend(store).fetch_identity_proposals(
        namespace=ids["ns"], limit=50
    )["proposals"])


def _self_relations(store: Any, ids: dict[str, str]) -> bool:
    """The split-suggestion evidence read filters the mentioned entity and the episode."""
    return bool(build_graph_backend(store).fetch_self_relation_evidence(
        namespace=ids["ns"], limit=50
    )["mentions"])


_ENTITY_GUARDED: list[_Lookup] = [
    _entity, _kinds, _listed, _facts, _by_relation, _approval_mentions, _proposals,
    _self_relations,
]
_EPISODE_GUARDED: list[_Lookup] = [
    _by_relation, _approval_mentions, _mentions, _identity, _bands, _proposals,
    _self_relations,
]
_GUARDED = [
    *((lookup, "entity") for lookup in _ENTITY_GUARDED),
    *((lookup, "episode") for lookup in _EPISODE_GUARDED),
]
_GUARDED_IDS = [f"{lookup.__name__[1:]}-{target}" for lookup, target in _GUARDED]
_ALL = list(dict.fromkeys([*_ENTITY_GUARDED, *_EPISODE_GUARDED]))
_ALL_IDS = [lookup.__name__[1:] for lookup in _ALL]


def _fence(store: Any, ids: dict[str, str], erasing_ops: list[str]) -> None:
    store.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key:$ns, generation:0, erasure_epoch:0, "
        "erasing_ops:$ops, test_tag:$ns})",
        params={"ns": ids["ns"], "ops": erasing_ops},
    )


@pytest.mark.online
@pytest.mark.parametrize(("lookup", "target"), _GUARDED, ids=_GUARDED_IDS)
@pytest.mark.parametrize(
    ("prop", "value"),
    [("erased_at", _T), ("rederive_pending", True), ("activation_pending", True)],
)
def test_a_tombstoned_or_withheld_row_is_not_served(
    store: Any, graph: dict[str, str], lookup: _Lookup, target: str, prop: str, value: Any
) -> None:
    """Fails if a lookup serves an entity, or what an episode said, once the row is hidden."""

    assert lookup(store, graph)
    store.execute(
        f"MATCH (n {{uuid:$u}}) SET n.{prop} = $value", params={"u": graph[target], "value": value}
    )
    assert not lookup(store, graph)


@pytest.mark.online
@pytest.mark.parametrize(("lookup", "target"), _GUARDED, ids=_GUARDED_IDS)
def test_a_marked_row_is_not_served(
    store: Any, graph: dict[str, str], lookup: _Lookup, target: str
) -> None:
    """Fails if an ErasureMarker on the row does not hide it."""

    store.execute(
        "CREATE (:ErasureMarker {namespace_key:$ns, subject_uuid:$u, op_id:$ns, test_tag:$ns})",
        params={"ns": graph["ns"], "u": graph[target]},
    )
    assert not lookup(store, graph)


@pytest.mark.online
@pytest.mark.parametrize("lookup", _ALL, ids=_ALL_IDS)
def test_only_a_running_silo_erase_hides_its_rows(
    store: Any, graph: dict[str, str], lookup: _Lookup
) -> None:
    """Fails if a lookup reads a silo while it is being erased, or an idle fence hides a silo."""

    _fence(store, graph, [])
    assert lookup(store, graph)
    store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key:$ns}) SET f.erasing_ops = ['op']",
        params={"ns": graph["ns"]},
    )
    assert not lookup(store, graph)
