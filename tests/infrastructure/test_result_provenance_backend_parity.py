"""Result provenance on BOTH graph engines, through the production backend op.

``GraphBackend.fetch_result_provenance`` answers, in ONE batched query, what each recalled id was
said by: the distinct ``sources`` of its contributing episodes, the earliest ``first_seen_at``, and
up to five ``turn_evidence_ids``. An id resolves as exactly one of an Entity (its ``MENTIONS``
episodes), a ``RELATES_TO`` fact edge (the episodes its ``episodes`` list names) or a pending
anchor. FalkorDB runs the native branch, whose fact-edge arm ``UNWIND``s ``r.episodes`` inside the
correlated ``UNION`` subquery, so an id list holding several ids exercises that branch per id.

These tests seed the same graph on Neo4j and FalkorDBLite -- two entities, each mentioned by two
episodes through ``:MENTIONS``, joined by two ``RELATES_TO`` edges whose ``episodes`` properties name
all four -- and assert the exact rows each engine returns for BOTH entity ids in one list, then for
the two fact-edge ids. All names are invented.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_queries import MemoryQueryRepository

pytestmark = [pytest.mark.online]

_T_A1 = "2024-01-01T00:00:00Z"
_T_A2 = "2024-02-01T00:00:00Z"
_T_B1 = "2024-03-01T00:00:00Z"
_T_B2 = "2024-04-01T00:00:00Z"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "result-provenance.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def provenance_graph(store: Any) -> Iterator[dict[str, str]]:
    """Two entities with two mentioning episodes each, plus two fact edges naming all four."""

    tag = f"test-result-provenance-{uuidlib.uuid4()}"
    ns = f"prov-{uuidlib.uuid4().hex[:8]}"
    ids = {
        "e1": f"{tag}-e1", "e2": f"{tag}-e2",
        "ep_a1": f"{tag}-ep-a1", "ep_a2": f"{tag}-ep-a2",
        "ep_b1": f"{tag}-ep-b1", "ep_b2": f"{tag}-ep-b2",
        "rc_a1": f"{tag}-rc-a1", "rc_a2": f"{tag}-rc-a2",
        "rc_b1": f"{tag}-rc-b1", "rc_b2": f"{tag}-rc-b2",
        "edge_ab": f"{tag}-edge-ab", "edge_ba": f"{tag}-edge-ba",
    }
    store.execute(
        """
        CREATE (e1:Entity {uuid:$e1, name:'Nora North', test_tag:$t, namespace:$ns, group_id:$ns})
        CREATE (e2:Entity {uuid:$e2, name:'Owen South', test_tag:$t, namespace:$ns, group_id:$ns})
        CREATE (epa1:Episodic {uuid:$ep_a1, content:'north first', source:'user', test_tag:$t,
                               namespace:$ns, group_id:$ns})
        CREATE (epa2:Episodic {uuid:$ep_a2, content:'north second', source:'claude-code',
                               test_tag:$t, namespace:$ns, group_id:$ns})
        CREATE (epb1:Episodic {uuid:$ep_b1, content:'south first', source:'user', test_tag:$t,
                               namespace:$ns, group_id:$ns})
        CREATE (epb2:Episodic {uuid:$ep_b2, content:'south second', source:'claude-code',
                               test_tag:$t, namespace:$ns, group_id:$ns})
        CREATE (rca1:Episodic {uuid:$rc_a1, content:'receipt north first', source:'user',
                               test_tag:$t, namespace:$ns, group_id:$ns,
                               resolved_episode_uuid:$ep_a1, reference_time:$t_a1})
        CREATE (rca2:Episodic {uuid:$rc_a2, content:'receipt north second', source:'claude-code',
                               test_tag:$t, namespace:$ns, group_id:$ns,
                               resolved_episode_uuid:$ep_a2, reference_time:$t_a2})
        CREATE (rcb1:Episodic {uuid:$rc_b1, content:'receipt south first', source:'user',
                               test_tag:$t, namespace:$ns, group_id:$ns,
                               resolved_episode_uuid:$ep_b1, reference_time:$t_b1})
        CREATE (rcb2:Episodic {uuid:$rc_b2, content:'receipt south second', source:'claude-code',
                               test_tag:$t, namespace:$ns, group_id:$ns,
                               resolved_episode_uuid:$ep_b2, reference_time:$t_b2})
        CREATE (rca1)-[:ADMITTED_ON]->(:TurnEvidence {turn_id:'ta1', test_tag:$t, namespace:$ns})
        CREATE (rca2)-[:ADMITTED_ON]->(:TurnEvidence {turn_id:'ta2', test_tag:$t, namespace:$ns})
        CREATE (rcb1)-[:ADMITTED_ON]->(:TurnEvidence {turn_id:'tb1', test_tag:$t, namespace:$ns})
        CREATE (rcb2)-[:ADMITTED_ON]->(:TurnEvidence {turn_id:'tb2', test_tag:$t, namespace:$ns})
        CREATE (epa1)-[:MENTIONS]->(e1)
        CREATE (epa2)-[:MENTIONS]->(e1)
        CREATE (epb1)-[:MENTIONS]->(e2)
        CREATE (epb2)-[:MENTIONS]->(e2)
        CREATE (e1)-[:RELATES_TO {uuid:$edge_ab, fact:'Nora knows Owen', test_tag:$t,
                                  namespace:$ns, group_id:$ns,
                                  episodes:[$ep_a1, $ep_b1]}]->(e2)
        CREATE (e2)-[:RELATES_TO {uuid:$edge_ba, fact:'Owen knows Nora', test_tag:$t,
                                  namespace:$ns, group_id:$ns,
                                  episodes:[$ep_a2, $ep_b2]}]->(e1)
        """,
        params={
            **ids, "t": tag, "ns": ns,
            "t_a1": _T_A1, "t_a2": _T_A2, "t_b1": _T_B1, "t_b2": _T_B2,
        },
    )
    yield {**ids, "tag": tag, "ns": ns}
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _instant(value: object) -> str:
    """The instant written ``...Z`` so both engines' UTC spelling compares equal."""
    text = str(value).removesuffix("[UTC]")
    return f"{text[:-6]}Z" if text.endswith("+00:00") else text


def _expected(sources: list[str], first_seen_at: str, turns: list[str]) -> dict[str, Any]:
    return {"sources": sources, "first_seen_at": first_seen_at, "turn_evidence_ids": turns}


def _rows(store: Any, uuids: list[str], namespace: str | None) -> dict[str, dict[str, Any]]:
    """The backend op's rows keyed by queried uuid, in a view-independent shape."""
    rows = build_graph_backend(store).fetch_result_provenance(uuids, namespace)
    by_uuid = {
        str(row["uuid"]): _expected(
            sorted(str(source) for source in row["sources"] if source is not None),
            _instant(row["first_seen_at"]),
            [str(turn) for turn in row["turn_evidence_ids"]],
        )
        for row in rows
    }
    assert len(by_uuid) == len(rows), f"one id returned more than one row: {rows}"
    return by_uuid


def test_both_entity_ids_report_all_four_episodes(
    store: Any, provenance_graph: dict[str, str]
) -> None:
    """Fails if a correlated UNION drops an id's row, or one of its episodes, on either engine."""
    expected = {
        provenance_graph["e1"]: _expected(["claude-code", "user"], _T_A1, ["ta1", "ta2"]),
        provenance_graph["e2"]: _expected(["claude-code", "user"], _T_B1, ["tb1", "tb2"]),
    }
    uuids = [provenance_graph["e1"], provenance_graph["e2"]]

    got = _rows(store, uuids, provenance_graph["ns"])

    assert got == expected


def test_fact_edge_ids_report_the_episodes_their_episodes_list_names(
    store: Any, provenance_graph: dict[str, str]
) -> None:
    """Fails if the native RELATES_TO branch's UNWIND over ``r.episodes`` loses an episode."""
    expected = {
        # edge_ab names the two "user" episodes, edge_ba the two "claude-code" ones.
        provenance_graph["edge_ab"]: _expected(["user"], _T_A1, ["ta1", "tb1"]),
        provenance_graph["edge_ba"]: _expected(["claude-code"], _T_A2, ["ta2", "tb2"]),
    }
    uuids = [provenance_graph["edge_ab"], provenance_graph["edge_ba"]]

    got = _rows(store, uuids, provenance_graph["ns"])

    assert got == expected


def test_public_repository_method_delegates(
    store: Any, provenance_graph: dict[str, str]
) -> None:
    """Fails if the repository entry point diverges from the engine's backend op."""
    uuids = [provenance_graph["e1"], provenance_graph["e2"]]
    ns = provenance_graph["ns"]

    from_repository = MemoryQueryRepository(store).fetch_result_provenance(uuids, ns)
    from_backend = build_graph_backend(store).fetch_result_provenance(uuids, ns)

    def _normal(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # ``sources`` comes from collect(DISTINCT ...), whose order is not defined.
        return sorted(
            ({**row, "sources": sorted(str(s) for s in row["sources"])} for row in rows),
            key=lambda row: str(row["uuid"]),
        )

    assert _normal(from_repository) == _normal(from_backend)
