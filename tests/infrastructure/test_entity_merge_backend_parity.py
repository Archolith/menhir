"""Entity merge and exact unmerge on BOTH graph engines, through the production coordinators (#1215).

`FalkorBackend.correlations()` returns the shared `CorrelationRepository`, so `merge_entity` and
the unmerge restore run their Cypher on FalkorDBLite too. Before #1215 the merge mutation collected
and deleted the absorbed node's relationships by Neo4j-only `elementId()`, so every merge failed on
Falkor. These tests run the same merge -> unmerge round trip on each engine and compare the result.

Values are limited to what both engines store natively (strings, numbers, lists); the Neo4j-only
temporal and spatial types stay covered by tests/test_unmerge_coordinator_live.py.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain import merge_delta as md
from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.unmerge_coordinator import UnmergeCoordinator


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "entity-merge.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def journal(tmp_path: Path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "saga.db")


@pytest.fixture
def pair(store: Any) -> Iterator[dict[str, str]]:
    """Survivor and a richer absorbed node with parallel and incoming Graphiti facts and provenance."""

    tag = f"test-merge-parity-{uuidlib.uuid4()}"
    ids = {
        "s": f"{tag}-s", "a": f"{tag}-a", "p": f"{tag}-p",
        "ep_s": f"{tag}-ep-s", "ep_a": f"{tag}-ep-a",
    }
    store.execute(
        """
        CREATE (s:Entity {uuid:$s, name:'survivor', test_tag:$t, namespace:'default',
                          freshness:'ACTIVE', scope:'PERSISTENT',
                          summary:'survivor summary', content:'survivor content',
                          source:'claude-code', source_confidence:0.6})
        CREATE (a:Entity:Extra {uuid:$a, name:'absorbed', test_tag:$t, namespace:'default',
                          freshness:'ACTIVE', scope:'PERSISTENT',
                          summary:'a much longer absorbed summary that is clearly richer than the survivor text',
                          content:'a much longer absorbed content body that clearly exceeds the survivor by well over twenty percent',
                          source:'codex', source_confidence:0.8, tags:['x','y'], num:42})
        CREATE (p:Entity {uuid:$p, name:'peer', test_tag:$t, namespace:'default'})
        CREATE (eps:Episodic {uuid:$ep_s, name:'survivor episode', test_tag:$t, group_id:'default'})
        CREATE (epa:Episodic {uuid:$ep_a, name:'absorbed episode', test_tag:$t, group_id:'default'})
        CREATE (eps)-[:MENTIONS]->(s)
        CREATE (epa)-[:MENTIONS {conf:0.7}]->(a)
        CREATE (eps)-[:RETENTION_SOURCE]->(s)
        CREATE (epa)-[:RETENTION_SOURCE]->(a)
        CREATE (a)-[:RELATES_TO {uuid:$t + '-f1', fact:'absorbed uses peer', weight:0.9, kind:'first'}]->(p)
        CREATE (a)-[:RELATES_TO {uuid:$t + '-f2', fact:'absorbed also uses peer', weight:0.3, kind:'parallel'}]->(p)
        CREATE (p)-[:RELATES_TO {uuid:$t + '-f3', fact:'peer feeds absorbed', weight:0.5, kind:'incoming'}]->(a)
        """,
        params={**ids, "t": tag},
    )
    yield ids
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _state(repo: CorrelationRepository, uuid: str) -> dict[str, Any] | None:
    state = repo.capture_node_state(uuid)
    return ms.decode_node(state) if state else None


def _rel_key(rels: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
    return {
        (
            r["type"], r["direction"], r["peer_uuid"],
            tuple(sorted((k, str(v)) for k, v in r["properties"].items())),
        )
        for r in rels
    }


def _count(store: Any, cypher: str, **params: Any) -> int:
    rows = store.execute(cypher, params=params)
    return int(rows[0]["c"]) if rows else 0


@pytest.mark.online
def test_merge_absorbs_the_node_and_moves_its_edges(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    merger = MergeCoordinator(graph_adapter=CorrelationRepository(store), journal=journal)

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)

    assert merged["merged"] == 1, merged
    assert journal.get(merged["op_id"])["state"] == "COMMITTED"
    assert _count(store, "MATCH (n:Entity {uuid:$u}) RETURN count(n) AS c", u=pair["a"]) == 0
    # Fact edges moved onto the survivor: two outgoing (parallel kept) and one incoming.
    assert _count(
        store, "MATCH (:Entity {uuid:$s})-[r:RELATES_TO]->(:Entity {uuid:$p}) "
        "WHERE r.kind IN ['first', 'parallel'] RETURN count(r) AS c", s=pair["s"], p=pair["p"],
    ) == 2
    assert _count(
        store, "MATCH (:Entity {uuid:$p})-[r:RELATES_TO {kind:'incoming'}]->(:Entity {uuid:$s}) "
        "RETURN count(r) AS c", s=pair["s"], p=pair["p"],
    ) == 1
    # Episode provenance and retention sources were rebound, not destroyed.
    for rel in ("MENTIONS", "RETENTION_SOURCE"):
        assert _count(
            store, f"MATCH (:Episodic {{uuid:$ep}})-[:{rel}]->(:Entity {{uuid:$s}}) "
            "RETURN count(*) AS c", ep=pair["ep_a"], s=pair["s"],
        ) == 1, rel
    survivor = store.execute(
        "MATCH (s:Entity {uuid:$s}) RETURN s.merged_from AS merged_from, s.summary AS summary",
        params={"s": pair["s"]},
    )[0]
    assert list(survivor["merged_from"]) == [pair["a"]]
    assert survivor["summary"].startswith("a much longer absorbed summary")


@pytest.mark.online
def test_merge_then_unmerge_restores_exactly(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    before_absorbed = _state(repo, pair["a"])
    before_survivor = _state(repo, pair["s"])

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)
    assert merged["merged"] == 1, merged

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res

    after_absorbed = _state(repo, pair["a"])
    after_survivor = _state(repo, pair["s"])
    assert after_absorbed is not None, "absorbed node was not restored"
    assert sorted(after_absorbed["labels"]) == sorted(before_absorbed["labels"])
    audit_keys = {"restored_from_merge", "restored_by_op", "restored_at"}
    before_props = {
        k: v for k, v in before_absorbed["properties"].items()
        if k not in ms.SYSTEM_MANAGED_PROPERTIES
    }
    after_props = {
        k: v for k, v in after_absorbed["properties"].items()
        if k not in audit_keys and k not in ms.SYSTEM_MANAGED_PROPERTIES
    }
    assert after_props == before_props
    assert _rel_key(after_absorbed["relationships"]) == _rel_key(before_absorbed["relationships"])
    for key in md.MERGE_OWNED_SURVIVOR_PROPERTIES:
        assert after_survivor["properties"].get(key) == before_survivor["properties"].get(key), key
    assert _rel_key(after_survivor["relationships"]) == _rel_key(before_survivor["relationships"])


@pytest.mark.online
def test_merge_abstains_without_mutation_when_facts_drift(
    store: Any, pair: dict[str, str]
) -> None:
    """The in-mutation fact guard fails closed on both engines: nothing is moved or deleted."""

    repo = CorrelationRepository(store)
    result = repo.merge_entity(
        pair["s"], pair["a"], similarity=0.97, expected_fact_uuids=["not-a-live-fact"],
        read_epoch=repo.read_merge_copy_epoch(pair["s"]) or 0,
    )

    assert result["merged"] == 0
    assert result["reason"] == "ELIGIBILITY_CHANGED_AT_MUTATION"
    assert _count(store, "MATCH (n:Entity {uuid:$u}) RETURN count(n) AS c", u=pair["a"]) == 1
    assert _count(
        store, "MATCH (:Entity {uuid:$s})-[r:RELATES_TO]-() RETURN count(r) AS c", s=pair["s"],
    ) == 0


# =========================================================================== MENTIONS surfaces
# MENHIR_AUTO_MERGE_MODE=on is set session-wide by tests/conftest.py for these tests, exactly as
# for the coordinator tests above; no per-test monkeypatching is needed (or wanted) here.


def _surf(text: str) -> str:
    return json.dumps({"k": "person", "s": text}, sort_keys=True, separators=(",", ":"))


def _new_episode(store: Any, tag: str, name: str) -> str:
    ep = f"{tag}-{name}"
    store.execute(
        "CREATE (e:Episodic {uuid:$ep, name:$name, test_tag:$t, group_id:'default'})",
        params={"ep": ep, "name": name, "t": tag},
    )
    return ep


def _mention(store: Any, ep: str, ent: str, surfaces: list[str] | None) -> None:
    """Create (:Episodic)-[:MENTIONS]->(:Entity); surfaces=None leaves the property absent."""
    if surfaces is None:
        store.execute(
            "MATCH (e:Episodic {uuid:$ep}), (n:Entity {uuid:$ent}) "
            "CREATE (e)-[:MENTIONS]->(n)",
            params={"ep": ep, "ent": ent},
        )
    else:
        store.execute(
            "MATCH (e:Episodic {uuid:$ep}), (n:Entity {uuid:$ent}) "
            "CREATE (e)-[:MENTIONS {surfaces:$surfaces}]->(n)",
            params={"ep": ep, "ent": ent, "surfaces": surfaces},
        )


def _surfaces(store: Any, ep: str, ent: str) -> list[list[str] | None]:
    """The m.surfaces value of each parallel ep->ent MENTIONS edge (None when absent), sorted."""
    rows = store.execute(
        "MATCH (e:Episodic {uuid:$ep})-[m:MENTIONS]->(n:Entity {uuid:$ent}) "
        "RETURN m.surfaces AS s",
        params={"ep": ep, "ent": ent},
    )
    values = [list(r["s"]) if r["s"] is not None else None for r in rows]
    return sorted(values, key=lambda v: str(v))


@pytest.mark.online
def test_absorbed_only_episode_surfaces_move_and_restore(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    """Fails if surfaces on an absorbed-only episode are lost on merge or not restored on unmerge."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    e1 = _new_episode(store, tag, "e1")
    _mention(store, e1, pair["a"], [_surf("A1"), _surf("A2")])

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)

    assert merged["merged"] == 1, merged
    assert _surfaces(store, e1, pair["s"]) == [[_surf("A1"), _surf("A2")]]
    assert _surfaces(store, e1, pair["a"]) == []

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res
    assert _surfaces(store, e1, pair["a"]) == [[_surf("A1"), _surf("A2")]]
    assert _surfaces(store, e1, pair["s"]) == []


@pytest.mark.online
def test_shared_episode_surfaces_union_survivor_first_and_restore(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    """Fails if a shared episode's absorbed surfaces are not appended after the survivor's own,
    or if unmerge does not subtract exactly the absorbed surfaces back off."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    e2 = _new_episode(store, tag, "e2")
    _mention(store, e2, pair["s"], [_surf("Sam")])
    _mention(store, e2, pair["a"], [_surf("my brother")])

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)

    assert merged["merged"] == 1, merged
    assert _surfaces(store, e2, pair["s"]) == [[_surf("Sam"), _surf("my brother")]]
    assert _surfaces(store, e2, pair["a"]) == []

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res
    assert _surfaces(store, e2, pair["s"]) == [[_surf("Sam")]]
    assert _surfaces(store, e2, pair["a"]) == [[_surf("my brother")]]


@pytest.mark.online
def test_shared_surface_deduped_on_merge_and_restored_on_unmerge(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    """Fails if a surface both nodes already had is duplicated by the merge or dropped by unmerge."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    e2 = _new_episode(store, tag, "e2")
    _mention(store, e2, pair["s"], [_surf("X"), _surf("Y")])
    _mention(store, e2, pair["a"], [_surf("Y"), _surf("Z")])

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)

    assert merged["merged"] == 1, merged
    assert _surfaces(store, e2, pair["s"]) == [[_surf("X"), _surf("Y"), _surf("Z")]]

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res
    assert _surfaces(store, e2, pair["s"]) == [[_surf("X"), _surf("Y")]]
    assert _surfaces(store, e2, pair["a"]) == [[_surf("Y"), _surf("Z")]]


@pytest.mark.online
def test_shared_episode_survivor_null_surfaces_merge_and_unmerge(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    """Fails if a null survivor surfaces property blocks the absorbed surfaces on merge, or if
    unmerge leaves [] behind instead of restoring null (property absent)."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    e2 = _new_episode(store, tag, "e2")
    _mention(store, e2, pair["s"], None)
    _mention(store, e2, pair["a"], [_surf("A")])

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)

    assert merged["merged"] == 1, merged
    assert _surfaces(store, e2, pair["s"]) == [[_surf("A")]]

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res
    survivor_surfaces = _surfaces(store, e2, pair["s"])
    assert survivor_surfaces == [None]
    assert survivor_surfaces[0] is None
    assert _surfaces(store, e2, pair["a"]) == [[_surf("A")]]


@pytest.mark.online
@pytest.mark.parametrize(
    ("parallel", "absorbed", "after_merge"),
    [
        ([["X"], ["Y"]], ["X", "Z"], [["X", "Z"], ["Y", "Z"]]),
        ([["X"], None], ["X"], [["X"], None]),
    ],
)
def test_parallel_survivor_edges_keep_their_own_surfaces_after_unmerge(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str],
    parallel: list[list[str] | None], absorbed: list[str], after_merge: list[list[str] | None],
) -> None:
    """Fails if a merge copies a surface one parallel edge already holds onto another: unmerge
    subtracts against the edges' union, so that copy would stay behind."""

    def encoded(names: list[str] | None) -> list[str] | None:
        return None if names is None else [_surf(name) for name in names]

    def edges(groups: list[list[str] | None]) -> list[list[str] | None]:
        return sorted((encoded(group) for group in groups), key=lambda v: str(v))

    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    episode = _new_episode(store, pair["s"][:-2], "parallel")
    for group in parallel:
        _mention(store, episode, pair["s"], encoded(group))
    _mention(store, episode, pair["a"], encoded(absorbed))

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)
    assert merged["merged"] == 1, merged
    assert _surfaces(store, episode, pair["s"]) == edges(after_merge)

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res
    assert _surfaces(store, episode, pair["s"]) == edges(parallel)
    assert _surfaces(store, episode, pair["a"]) == [encoded(absorbed)]


@pytest.mark.online
@pytest.mark.parametrize("order", ["b_first", "c_first"])
def test_chained_merges_unwind_surfaces_in_either_order(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str], order: str
) -> None:
    """Fails if an unmerge writes the snapshot's surfaces back instead of subtracting its own: C's
    snapshot holds B1, so after B is unmerged, unmerging C would resurrect it.

    The three entities have equal text and provenance, so neither merge changes the survivor's
    properties. Otherwise SURVIVOR_CHANGED_SINCE_MERGE refuses the second unmerge in b_first.
    """
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    base = {"source": "claude-code", "source_confidence": 0.6}
    props = {
        "namespace": "default", "freshness": "ACTIVE", "scope": "PERSISTENT",
        "summary": "same summary", "content": "same content",
        **md.derive_merged_provenance(base, base),
    }
    ids = {name: f"{tag}-chain-{name}" for name in ("s", "b", "c")}
    episode = _new_episode(store, tag, "chain")
    for name, surface in (("s", "S1"), ("b", "B1"), ("c", "C1")):
        store.execute(
            "CREATE (n:Entity {uuid:$u, name:$n, test_tag:$t}) SET n += $props",
            params={"u": ids[name], "n": f"chain {name}", "t": tag, "props": props},
        )
        _mention(store, episode, ids[name], [_surf(surface)])

    ops = {}
    for name in ("b", "c"):
        merged = merger.merge(survivor_uuid=ids["s"], absorbed_uuid=ids[name], similarity=0.97)
        assert merged["merged"] == 1, merged
        ops[name] = merged["op_id"]
    assert _surfaces(store, episode, ids["s"]) == [[_surf("S1"), _surf("B1"), _surf("C1")]]

    first, second = ("b", "c") if order == "b_first" else ("c", "b")
    res = unmerger.unmerge(ops[first])
    assert res["restored"] == 1, res
    assert _surfaces(store, episode, ids["s"]) == [[_surf("S1"), _surf(f"{second.upper()}1")]]

    res = unmerger.unmerge(ops[second])
    assert res["restored"] == 1, res
    assert _surfaces(store, episode, ids["s"]) == [[_surf("S1")]]
    assert _surfaces(store, episode, ids["b"]) == [[_surf("B1")]]
    assert _surfaces(store, episode, ids["c"]) == [[_surf("C1")]]


@pytest.mark.online
def test_later_surface_write_survives_unmerge(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    """Fails if unmerge overwrites the survivor edge from the snapshot instead of subtracting only
    the surfaces its merge added (a later write must be kept)."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    e2 = _new_episode(store, tag, "e2")
    _mention(store, e2, pair["s"], [_surf("Sam")])
    _mention(store, e2, pair["a"], [_surf("my brother")])

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)
    assert merged["merged"] == 1, merged
    store.execute(
        "MATCH (e:Episodic {uuid:$ep})-[m:MENTIONS]->(n:Entity {uuid:$ent}) "
        "SET m.surfaces = m.surfaces + [$new]",
        params={"ep": e2, "ent": pair["s"], "new": _surf("NEW")},
    )
    assert _surfaces(store, e2, pair["s"]) == [[_surf("Sam"), _surf("my brother"), _surf("NEW")]]

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res
    assert _surfaces(store, e2, pair["s"]) == [[_surf("Sam"), _surf("NEW")]]
    assert _surfaces(store, e2, pair["a"]) == [[_surf("my brother")]]


@pytest.mark.online
def test_drift_absorbed_surface_change_abstains(
    store: Any, pair: dict[str, str]
) -> None:
    """Fails if the in-mutation surface guard does not abstain when the absorbed edge's surfaces
    changed after the expected tokens were computed."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    e1 = _new_episode(store, tag, "e1")
    _mention(store, e1, pair["a"], [_surf("A1")])
    tokens = ms.mention_surface_tokens(_state(repo, pair["s"]), _state(repo, pair["a"]))
    assert tokens, "expected a non-empty token list for the drift guard"

    store.execute(
        "MATCH (e:Episodic {uuid:$ep})-[m:MENTIONS]->(n:Entity {uuid:$ent}) "
        "SET m.surfaces = [$new]",
        params={"ep": e1, "ent": pair["a"], "new": _surf("CHANGED")},
    )
    result = repo.merge_entity(
        pair["s"], pair["a"], similarity=0.97, expected_mention_surfaces=tokens,
        read_epoch=repo.read_merge_copy_epoch(pair["s"]) or 0,
    )

    assert result["merged"] == 0, result
    assert result["reason"] == "ELIGIBILITY_CHANGED_AT_MUTATION", result
    assert _count(store, "MATCH (n:Entity {uuid:$u}) RETURN count(n) AS c", u=pair["a"]) == 1
    assert _surfaces(store, e1, pair["a"]) == [[_surf("CHANGED")]]
    assert _surfaces(store, e1, pair["s"]) == []


@pytest.mark.online
def test_drift_surface_appearing_where_none_abstains(
    store: Any, pair: dict[str, str]
) -> None:
    """Fails if an expected token list of [] (not None) does not arm the guard: a surface appearing
    where there was none must abstain, not merge."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    e1 = _new_episode(store, tag, "e1")
    _mention(store, e1, pair["a"], None)
    tokens = ms.mention_surface_tokens(_state(repo, pair["s"]), _state(repo, pair["a"]))
    assert tokens == []

    store.execute(
        "MATCH (e:Episodic {uuid:$ep})-[m:MENTIONS]->(n:Entity {uuid:$ent}) "
        "SET m.surfaces = [$new]",
        params={"ep": e1, "ent": pair["a"], "new": _surf("NEW")},
    )
    result = repo.merge_entity(
        pair["s"], pair["a"], similarity=0.97, expected_mention_surfaces=tokens,
        read_epoch=repo.read_merge_copy_epoch(pair["s"]) or 0,
    )

    assert result["merged"] == 0, result
    assert result["reason"] == "ELIGIBILITY_CHANGED_AT_MUTATION", result
    assert _count(store, "MATCH (n:Entity {uuid:$u}) RETURN count(n) AS c", u=pair["a"]) == 1
    assert _surfaces(store, e1, pair["a"]) == [[_surf("NEW")]]


@pytest.mark.online
def test_drift_survivor_shared_surface_change_abstains(
    store: Any, pair: dict[str, str]
) -> None:
    """Fails if the guard covers only the absorbed side: a change to the survivor's surfaces on a
    shared episode must also abstain."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    e1 = _new_episode(store, tag, "e1")
    _mention(store, e1, pair["s"], [_surf("S1")])
    _mention(store, e1, pair["a"], [_surf("A1")])
    tokens = ms.mention_surface_tokens(_state(repo, pair["s"]), _state(repo, pair["a"]))
    assert len(tokens) == 2, tokens

    store.execute(
        "MATCH (e:Episodic {uuid:$ep})-[m:MENTIONS]->(n:Entity {uuid:$ent}) "
        "SET m.surfaces = [$new]",
        params={"ep": e1, "ent": pair["s"], "new": _surf("S_CHANGED")},
    )
    result = repo.merge_entity(
        pair["s"], pair["a"], similarity=0.97, expected_mention_surfaces=tokens,
        read_epoch=repo.read_merge_copy_epoch(pair["s"]) or 0,
    )

    assert result["merged"] == 0, result
    assert result["reason"] == "ELIGIBILITY_CHANGED_AT_MUTATION", result
    assert _count(store, "MATCH (n:Entity {uuid:$u}) RETURN count(n) AS c", u=pair["a"]) == 1
    assert _surfaces(store, e1, pair["s"]) == [[_surf("S_CHANGED")]]
    assert _surfaces(store, e1, pair["a"]) == [[_surf("A1")]]


@pytest.mark.online
def test_drift_positive_control_correct_tokens_merge(
    store: Any, pair: dict[str, str]
) -> None:
    """Fails if the surface guard abstains on a correct token list (the guard must not be
    fail-always), or if the merged surfaces do not land on the survivor."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    e1 = _new_episode(store, tag, "e1")
    e2 = _new_episode(store, tag, "e2")
    _mention(store, e1, pair["s"], [_surf("Sam")])
    _mention(store, e1, pair["a"], [_surf("my brother")])
    _mention(store, e2, pair["a"], [_surf("A1")])
    tokens = ms.mention_surface_tokens(_state(repo, pair["s"]), _state(repo, pair["a"]))
    assert tokens, "expected a non-empty token list for the positive control"

    result = repo.merge_entity(
        pair["s"], pair["a"], similarity=0.97, expected_mention_surfaces=tokens,
        read_epoch=repo.read_merge_copy_epoch(pair["s"]) or 0,
    )

    assert result["merged"] == 1, result
    assert _count(store, "MATCH (n:Entity {uuid:$u}) RETURN count(n) AS c", u=pair["a"]) == 0
    assert _surfaces(store, e1, pair["s"]) == [[_surf("Sam"), _surf("my brother")]]
    assert _surfaces(store, e2, pair["s"]) == [[_surf("A1")]]


@pytest.mark.online
def test_no_surfaces_anywhere_merge_unmerge_round_trip(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    """Fails if a merge with no surfaces anywhere invents a surfaces property on any MENTIONS
    edge, or if the plain round trip stops restoring."""
    tag = pair["s"][:-2]
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)
    assert merged["merged"] == 1, merged

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res
    assert _count(
        store,
        "MATCH (e:Episodic {test_tag:$t})-[m:MENTIONS]->() "
        "WHERE m.surfaces IS NOT NULL RETURN count(m) AS c",
        t=tag,
    ) == 0
    assert _surfaces(store, pair["ep_s"], pair["s"]) == [None]
    assert _surfaces(store, pair["ep_a"], pair["a"]) == [None]
