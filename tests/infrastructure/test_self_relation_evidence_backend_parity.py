"""Self-relation evidence on BOTH graph engines, through the production backend op.

``GraphBackend.fetch_self_relation_evidence`` runs two capped reads: the newest live MENTIONS
edges of visible ``person`` entities whose surfaces carry an ``r`` role, and the newest profile
fact rows between a self entity (``is_self`` true) and a non-self ``person`` in either direction.
Each mention becomes a row ``{entity_uuid, namespace, episode_uuid, role}`` parsed in Python; a
surface whose JSON is bad, is not an object, or whose ``r`` is not a non-empty string drops only
itself. ``sampled`` is True when either read exceeded the cap. ``entity_uuids`` restricts both
reads, and an empty list returns no rows without issuing a query.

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
_T4 = "2024-01-15T00:00:00+00:00"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "self-relation-evidence.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _surface(name: str, role: str | None = None, kind: str = "person") -> str:
    payload: dict[str, Any] = {"k": kind, "s": name}
    if role is not None:
        payload["r"] = role
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _evidence(store: Any, namespace: str | None = "default", limit: int = 50,
              entity_uuids: list[str] | None = None):
    return build_graph_backend(store).fetch_self_relation_evidence(
        namespace=namespace, limit=limit, entity_uuids=entity_uuids
    )


@pytest.fixture
def evidence_graph(store: Any) -> Iterator[dict[str, str]]:
    """A visible person with an ``r`` mention and a self/person fact, plus every excluded shape."""

    tag = f"test-self-relation-evidence-{uuidlib.uuid4()}"
    ids = {
        "me": f"{tag}-self", "person": f"{tag}-person", "org": f"{tag}-org",
        "withheld": f"{tag}-withheld", "candidate": f"{tag}-candidate", "gone": f"{tag}-gone",
        "foreign_person": f"{tag}-foreign-person", "foreign_me": f"{tag}-foreign-self",
        "ep1": f"{tag}-ep1", "ep_retired": f"{tag}-ep-retired",
        "ep_withheld": f"{tag}-ep-withheld", "ep_candidate": f"{tag}-ep-candidate",
        "ep_gone": f"{tag}-ep-gone", "ep_org": f"{tag}-ep-org",
        "ep_foreign": f"{tag}-ep-foreign",
        "fact": f"{tag}-fact", "fact_org": f"{tag}-fact-org",
        "fact_foreign": f"{tag}-fact-foreign",
    }
    store.execute(
        """
        CREATE (s:Entity {uuid:$me, name:'Dana Self', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT', is_self:true})
        CREATE (p:Entity {uuid:$person, name:'Dana Person', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (o:Entity {uuid:$org, name:'Acme Org', entity_kind:'organization', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (w:Entity {uuid:$withheld, name:'Wren Withheld', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT', rederive_pending:true})
        CREATE (c:Entity {uuid:$candidate, name:'Cam Candidate', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'CANDIDATE'})
        CREATE (g:Entity {uuid:$gone, name:'Gale Gone', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'GONE',
                          scope:'PERSISTENT'})
        CREATE (fp:Entity {uuid:$foreign_person, name:'Foreign Person', entity_kind:'person',
                           test_tag:$t, namespace:'other-ns', group_id:'other-ns',
                           freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (fs:Entity {uuid:$foreign_me, name:'Other Self', entity_kind:'person',
                           test_tag:$t, namespace:'other-ns', group_id:'other-ns',
                           freshness:'ACTIVE', scope:'PERSISTENT', is_self:true})
        CREATE (ep1:Episodic {uuid:$ep1, name:'first', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (epr:Episodic {uuid:$ep_retired, name:'retired', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2,
                              memory_retired:true})
        CREATE (epw:Episodic {uuid:$ep_withheld, name:'withheld', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2,
                              rederive_pending:true})
        CREATE (epc:Episodic {uuid:$ep_candidate, name:'candidate', test_tag:$t,
                              group_id:'default', namespace:'default', valid_at:$t2,
                              created_at:$t2, scope:'CANDIDATE'})
        CREATE (epg:Episodic {uuid:$ep_gone, name:'gone', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2,
                              freshness:'GONE'})
        CREATE (epo:Episodic {uuid:$ep_org, name:'org', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2})
        CREATE (epf:Episodic {uuid:$ep_foreign, name:'foreign', test_tag:$t, group_id:'other-ns',
                              namespace:'other-ns', valid_at:$t3, created_at:$t3})
        CREATE (ep1)-[:MENTIONS {surfaces:$s1}]->(p)
        CREATE (epr)-[:MENTIONS {surfaces:$s_retired}]->(p)
        CREATE (epw)-[:MENTIONS {surfaces:$s_withheld}]->(w)
        CREATE (epc)-[:MENTIONS {surfaces:$s_candidate}]->(c)
        CREATE (epg)-[:MENTIONS {surfaces:$s_gone}]->(g)
        CREATE (epo)-[:MENTIONS {surfaces:$s_org}]->(o)
        CREATE (epf)-[:MENTIONS {surfaces:$s_foreign}]->(fp)
        CREATE (s)-[:RELATES_TO {uuid:$fact, name:'KNOWS', fact:'Dana knows Dana Person',
                                 namespace:'default', group_id:'default', valid_at:$t1,
                                 created_at:$t1, episodes:[$ep1], test_tag:$t}]->(p)
        CREATE (s)-[:RELATES_TO {uuid:$fact_org, name:'WORKS_AT', fact:'Dana works at Acme Org',
                                 namespace:'default', group_id:'default', valid_at:$t1,
                                 created_at:$t1, episodes:[$ep1], test_tag:$t}]->(o)
        CREATE (fs)-[:RELATES_TO {uuid:$fact_foreign, name:'KNOWS',
                                 fact:'Dana knows Foreign Person', namespace:'other-ns',
                                 group_id:'other-ns', valid_at:$t3, created_at:$t3,
                                 episodes:[$ep_foreign], test_tag:$t}]->(fp)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2, "t3": _T3,
            "s1": [_surface("Dana Person", role="brother")],
            "s_retired": [_surface("Dana Person", role="cousin")],
            "s_withheld": [_surface("Wren Withheld", role="sister")],
            "s_candidate": [_surface("Cam Candidate", role="uncle")],
            "s_gone": [_surface("Gale Gone", role="aunt")],
            "s_org": [_surface("Acme Org", role="employer", kind="organization")],
            "s_foreign": [_surface("Foreign Person", role="neighbour")],
        },
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_both_sources_returned_for_a_visible_person(
    store: Any, evidence_graph: dict[str, str]
) -> None:
    """Fails if the ``r`` mention or the self/person fact is missing from the read."""

    ids = evidence_graph
    result = _evidence(store, namespace="default")
    assert result["mentions"] == [{
        "entity_uuid": ids["person"],
        "namespace": "default",
        "episode_uuid": ids["ep1"],
        "role": "brother",
    }]
    assert [row["uuid"] for row in result["facts"]] == [ids["fact"]]
    assert result["sampled"] is False


@pytest.mark.online
def test_namespace_isolation(store: Any, evidence_graph: dict[str, str]) -> None:
    """Fails if another silo's person, episode or fact leaks into the default read."""

    ids = evidence_graph
    result = _evidence(store, namespace="default")
    assert ids["foreign_person"] not in {row["entity_uuid"] for row in result["mentions"]}
    assert ids["ep_foreign"] not in {row["episode_uuid"] for row in result["mentions"]}
    assert ids["fact_foreign"] not in {row["uuid"] for row in result["facts"]}
    other = _evidence(store, namespace="other-ns")
    assert other["mentions"] == [{
        "entity_uuid": ids["foreign_person"],
        "namespace": "other-ns",
        "episode_uuid": ids["ep_foreign"],
        "role": "neighbour",
    }]
    assert [row["uuid"] for row in other["facts"]] == [ids["fact_foreign"]]


@pytest.mark.online
def test_namespace_none_returns_both_silos_separately(
    store: Any, evidence_graph: dict[str, str]
) -> None:
    """Fails if an unscoped read merges the silos or mislabels a row's namespace."""

    ids = evidence_graph
    result = _evidence(store, namespace=None)
    by_entity = {row["entity_uuid"]: row["namespace"] for row in result["mentions"]}
    assert by_entity[ids["person"]] == "default"
    assert by_entity[ids["foreign_person"]] == "other-ns"
    assert {row["uuid"] for row in result["facts"]} == {ids["fact"], ids["fact_foreign"]}


@pytest.mark.online
def test_retired_episode_is_excluded(store: Any, evidence_graph: dict[str, str]) -> None:
    """Fails if a retired mentioning episode still contributes its ``r`` role."""

    roles = {row["role"] for row in _evidence(store, namespace="default")["mentions"]}
    assert "cousin" not in roles
    assert "brother" in roles


@pytest.mark.online
def test_withheld_candidate_and_gone_people_are_excluded(
    store: Any, evidence_graph: dict[str, str]
) -> None:
    """Fails if a withheld, candidate-scoped or gone person is served as a mentioned person."""

    ids = evidence_graph
    mentioned = {row["entity_uuid"] for row in _evidence(store, namespace="default")["mentions"]}
    assert ids["withheld"] not in mentioned
    assert ids["candidate"] not in mentioned
    assert ids["gone"] not in mentioned


@pytest.mark.online
def test_non_person_is_excluded(store: Any, evidence_graph: dict[str, str]) -> None:
    """Fails if an organization mention or a self/organization fact is served."""

    ids = evidence_graph
    result = _evidence(store, namespace="default")
    assert ids["org"] not in {row["entity_uuid"] for row in result["mentions"]}
    assert ids["fact_org"] not in {row["uuid"] for row in result["facts"]}


@pytest.mark.online
def test_the_self_entity_is_never_a_mentioned_person(
    store: Any, evidence_graph: dict[str, str]
) -> None:
    """Fails if the self entity itself appears as a mentioned person."""

    ids = evidence_graph
    assert ids["me"] not in {
        row["entity_uuid"] for row in _evidence(store, namespace="default")["mentions"]
    }


@pytest.mark.online
def test_a_malformed_surface_drops_only_itself(store: Any) -> None:
    """Fails if bad JSON, a non-object, or a non-string/empty ``r`` drops a sibling surface."""

    tag = f"test-self-relation-surface-{uuidlib.uuid4()}"
    ids = {"person": f"{tag}-person", "ep": f"{tag}-ep"}
    store.execute(
        """
        CREATE (p:Entity {uuid:$person, name:'Dana Person', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (ep:Episodic {uuid:$ep, name:'first', test_tag:$t, group_id:'default',
                             namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (ep)-[:MENTIONS {surfaces:$surfaces}]->(p)
        """,
        params={
            **ids, "t": tag, "t1": _T1,
            "surfaces": [
                "{not json",
                "[1, 2]",
                json.dumps({"k": "person", "r": 7, "s": "Dana Person"},
                           sort_keys=True, separators=(",", ":")),
                json.dumps({"k": "person", "r": "", "s": "Dana Person"},
                           sort_keys=True, separators=(",", ":")),
                _surface("Dana Person", role="brother"),
            ],
        },
    )
    try:
        assert _evidence(store, namespace="default")["mentions"] == [{
            "entity_uuid": ids["person"],
            "namespace": "default",
            "episode_uuid": ids["ep"],
            "role": "brother",
        }]
    finally:
        _cleanup(store, tag)


@pytest.mark.online
def test_limit_caps_both_reads_and_reports_sampled(store: Any) -> None:
    """Fails if the cap is not applied to either read, or if ``sampled`` is not reported."""

    tag = f"test-self-relation-cap-{uuidlib.uuid4()}"
    ids = {
        "me": f"{tag}-self", "person": f"{tag}-person",
        "ep1": f"{tag}-ep1", "ep2": f"{tag}-ep2",
        "fact1": f"{tag}-fact1", "fact2": f"{tag}-fact2",
    }
    store.execute(
        """
        CREATE (s:Entity {uuid:$me, name:'Dana Self', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT', is_self:true})
        CREATE (p:Entity {uuid:$person, name:'Dana Person', entity_kind:'person', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (ep1:Episodic {uuid:$ep1, name:'first', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (ep2:Episodic {uuid:$ep2, name:'second', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2})
        CREATE (ep1)-[:MENTIONS {surfaces:$s1}]->(p)
        CREATE (ep2)-[:MENTIONS {surfaces:$s2}]->(p)
        CREATE (s)-[:RELATES_TO {uuid:$fact1, name:'KNOWS', fact:'Dana knows Dana Person',
                                 namespace:'default', group_id:'default', valid_at:$t1,
                                 created_at:$t1, episodes:[$ep1], test_tag:$t}]->(p)
        CREATE (s)-[:RELATES_TO {uuid:$fact2, name:'KNOWS', fact:'Dana knows Dana Person again',
                                 namespace:'default', group_id:'default', valid_at:$t2,
                                 created_at:$t2, episodes:[$ep2], test_tag:$t}]->(p)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2,
            "s1": [_surface("Dana Person", role="brother")],
            "s2": [_surface("Dana Person", role="sister")],
        },
    )
    try:
        result = _evidence(store, namespace="default", limit=1)
        assert result["sampled"] is True
        assert len(result["mentions"]) == 1
        assert len(result["facts"]) == 1
    finally:
        _cleanup(store, tag)


@pytest.mark.online
def test_entity_uuids_filter_restricts_both_reads(
    store: Any, evidence_graph: dict[str, str]
) -> None:
    """Fails if ``entity_uuids`` is ignored, widens the read, or an empty list still queries."""

    ids = evidence_graph
    only_person = _evidence(store, namespace="default", entity_uuids=[ids["person"]])
    assert only_person["mentions"] == [{
        "entity_uuid": ids["person"],
        "namespace": "default",
        "episode_uuid": ids["ep1"],
        "role": "brother",
    }]
    assert [row["uuid"] for row in only_person["facts"]] == [ids["fact"]]
    # Naming only a foreign entity returns nothing in the ``default`` silo.
    default_only_foreign = _evidence(
        store, namespace="default", entity_uuids=[ids["foreign_person"]]
    )
    assert default_only_foreign["mentions"] == []
    assert default_only_foreign["facts"] == []
    # The empty filter matches nothing at all.
    assert _evidence(store, namespace="default", entity_uuids=[]) == {
        "mentions": [], "facts": [], "sampled": False,
    }


@pytest.mark.online
def test_public_repository_method_delegates(store: Any, evidence_graph: dict[str, str]) -> None:
    """Fails if the public entry points (repository, adapter) diverge from the backend op."""

    expected = _evidence(store, namespace="default")
    assert MemoryQueryRepository(store).fetch_self_relation_evidence(
        namespace="default", limit=50
    ) == expected
    assert MemoryGraphAdapter(neo4j=store).fetch_self_relation_evidence(
        namespace="default", limit=50
    ) == expected
