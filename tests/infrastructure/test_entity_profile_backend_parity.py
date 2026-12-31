"""Entity profiles on BOTH graph engines, through the production entry points.

``run_entity_profile`` reads one entity's names, current and past facts,
disputes, and typed scalar values. These tests build the same graph on Neo4j
and FalkorDBLite and assert the exact profile each engine produces: surfaces
counted into names, a replaced fact linked from its replacer, own-end and
unlinked past facts, an unresolved edge-invalidation dispute, a changed
typed scalar, namespace isolation, hidden facts, erasure of a replacing
episode, and merge/unmerge round-tripping.

Dates are ISO strings on FalkorDB and native datetimes on Neo4j (the shape
Graphiti stores there), except typed assertions, which the repository stores
in each engine's native shape itself. All names are invented.

Entry points driven here: ``run_entity_profile`` over a real
``MemoryGraphAdapter(neo4j=store)``, ``record_typed_assertion`` on that
adapter, ``MemoryQueryRepository.delete_memory_with_scalar_cascade`` (the
cascade the erasure coordinator runs), and ``MergeCoordinator.merge`` /
``UnmergeCoordinator.unmerge``.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.entity_profile import EntityProfile, Fact, NameCount, PastFact
from menhir.domain.temporal import parse_iso8601
from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.entity_profile_service import run_entity_profile
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.unmerge_coordinator import UnmergeCoordinator

_T1 = "2023-01-01T00:00:00+00:00"
_T2 = "2023-05-20T00:00:00+00:00"
_T3 = "2023-09-01T00:00:00+00:00"
_T4 = "2023-11-01T00:00:00+00:00"
_EXPIRED = "2024-01-01T00:00:00+00:00"
_NOW = datetime(2024, 6, 1, tzinfo=timezone.utc)


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "entity-profile.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _is_falkor(store: Any) -> bool:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    return isinstance(store, FalkorLiteRepository)


@pytest.fixture
def journal(tmp_path: Path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "saga.db")


def _count(store: Any, cypher: str, **params: Any) -> int:
    rows = store.execute(cypher, params=params)
    return int(rows[0]["c"]) if rows else 0


def _native_datetimes(store: Any, tag: str) -> None:
    """Store dates as native datetimes on Neo4j; FalkorDB keeps ISO strings."""

    if _is_falkor(store):
        return
    store.execute(
        "MATCH ()-[r:RELATES_TO]->() WHERE r.test_tag = $t "
        "SET r.valid_at = datetime(r.valid_at), r.invalid_at = datetime(r.invalid_at), "
        "r.expired_at = datetime(r.expired_at), r.created_at = datetime(r.created_at)",
        params={"t": tag},
    )
    store.execute(
        "MATCH (e:Episodic) WHERE e.test_tag = $t "
        "SET e.valid_at = datetime(e.valid_at), e.created_at = datetime(e.created_at)",
        params={"t": tag},
    )
    store.execute(
        "MATCH (c:EdgeInvalidationConflict) WHERE c.test_tag = $t "
        "SET c.created_at = datetime(c.created_at)",
        params={"t": tag},
    )


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


async def _profile(
    store: Any, subject_uuid: str, namespace: str = "default"
) -> EntityProfile:
    adapter = MemoryGraphAdapter(neo4j=store)
    return await run_entity_profile(
        adapter, subject=subject_uuid, namespace=namespace, changes="latest", now=_NOW
    )


def _fact(profile: EntityProfile, fact_uuid: str) -> Fact:
    for fact in profile.facts:
        if fact.uuid == fact_uuid:
            return fact
    raise AssertionError(f"fact {fact_uuid} not in profile facts: {profile.facts!r}")


def _past(profile: EntityProfile, fact_uuid: str) -> PastFact:
    for past in profile.past_facts:
        if past.uuid == fact_uuid:
            return past
    for fact in profile.facts:
        for past in fact.replaces:
            if past.uuid == fact_uuid:
                return past
    raise AssertionError(f"past fact {fact_uuid} not in profile: {profile!r}")


def _record_seats(adapter: MemoryGraphAdapter, ids: dict[str, str]) -> None:
    """Two absolute typed assertions on one slot: seats 5 at _T1, then 6 at _T2."""

    adapter.activate_scalar_state()
    for episode_key, value, span in (
        ("ep1", 5, "Apollo Service seats 5"),
        ("ep2", 6, "Apollo Service seats 6"),
    ):
        adapter.record_typed_assertion(
            TypedAssertion(
                subject_uuid=ids["e"],
                subject_display="Apollo Service",
                attribute="seats",
                scope="",
                value_kind="count",
                unit="",
                operation="absolute",
                value=value,
                stated_span=span,
                span_start=0,
                span_end=len(span),
                episode_uuid=ids[episode_key],
                time_basis="explicit",
                valid_at=_T1 if value == 5 else _T2,
                learned_at=_T1 if value == 5 else _T2,
                evidence_tier="user",
                perceiver_version="v1",
                namespace="default",
            ), read_epoch=0
        )


@pytest.fixture
def full_graph(store: Any) -> Iterator[dict[str, str]]:
    """One entity with mentions, live/replaced/ended/past/disputed facts, and a conflict."""

    tag = f"test-entity-profile-full-{uuidlib.uuid4()}"
    ids = {
        "e": f"{tag}-e", "p": f"{tag}-p",
        "ep1": f"{tag}-ep1", "ep2": f"{tag}-ep2", "ep_old": f"{tag}-ep-old",
        "ep_d1": f"{tag}-ep-d1", "ep_d2": f"{tag}-ep-d2",
        "f1": f"{tag}-f1", "f2": f"{tag}-f2", "f3": f"{tag}-f3", "f4": f"{tag}-f4",
        "replaced": f"{tag}-replaced", "own_end": f"{tag}-own-end",
        "unlinked": f"{tag}-unlinked", "conflict": f"{tag}-conflict",
    }
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Apollo Service', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p:Entity {uuid:$p, name:'Zephyr Peer', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (ep1:Episodic {uuid:$ep1, name:'first episode', test_tag:$t, group_id:'default',
                               namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (ep2:Episodic {uuid:$ep2, name:'second episode', test_tag:$t, group_id:'default',
                               namespace:'default', valid_at:$t2, created_at:$t2})
        CREATE (epo:Episodic {uuid:$ep_old, name:'old episode', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (epd1:Episodic {uuid:$ep_d1, name:'dispute episode one', test_tag:$t,
                               group_id:'default', namespace:'default',
                               valid_at:$t3, created_at:$t3})
        CREATE (epd2:Episodic {uuid:$ep_d2, name:'dispute episode two', test_tag:$t,
                               group_id:'default', namespace:'default',
                               valid_at:$t4, created_at:$t4})
        CREATE (ep1)-[:MENTIONS {surfaces:$surf1}]->(e)
        CREATE (ep2)-[:MENTIONS {surfaces:$surf2}]->(e)
        CREATE (e)-[:RELATES_TO {uuid:$f1, fact:'Apollo Service depends on Zephyr Peer',
                          name:'uses', valid_at:$t1, created_at:$t1, episodes:[$ep1],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$replaced, fact:'Apollo Service used Zephyr Peer',
                          name:'uses', valid_at:$t1, invalid_at:$t2, expired_at:$exp,
                          created_at:$t1, episodes:[$ep_old], group_id:'default',
                          namespace:'default', test_tag:$t,
                          ended_by_reason:'newer_candidate', ended_by_episode:$ep2,
                          ended_by_edge:$f2}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$f2, fact:'Apollo Service hosts Zephyr Peer',
                          name:'uses', valid_at:$t2, created_at:$t2, episodes:[$ep2],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$own_end, fact:'Apollo Service visited Zephyr Peer',
                          name:'uses', valid_at:$t1, invalid_at:$t3, expired_at:$exp,
                          created_at:$t1, episodes:[$ep_old], group_id:'default',
                          namespace:'default', test_tag:$t,
                          ended_by_reason:'own_end'}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$unlinked, fact:'Apollo Service knew Zephyr Peer',
                          name:'uses', valid_at:$t1, invalid_at:$t4, expired_at:$exp,
                          created_at:$t1, episodes:[$ep_old], group_id:'default',
                          namespace:'default', test_tag:$t}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$f3, fact:'Apollo Service partners with Zephyr Peer',
                          name:'uses', valid_at:$t3, created_at:$t3, episodes:[$ep_d1],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$f4, fact:'Apollo Service supplies Zephyr Peer',
                          name:'uses', valid_at:$t4, created_at:$t4, episodes:[$ep_d2],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (c:EdgeInvalidationConflict {uuid:$conflict, kept_edge_uuid:$f3,
                          cause_edge_uuid:$f4, kept_fact:'Apollo Service partners with Zephyr Peer',
                          cause_fact:'Apollo Service supplies Zephyr Peer',
                          kept_by:'authority', status:'unresolved', group_id:'default',
                          created_at:$t1, test_tag:$t})
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2, "t3": _T3, "t4": _T4, "exp": _EXPIRED,
            "surf1": ['{"k":"PERSON","s":"Apollo"}', '{"k":"ORG","s":"Apollo Service"}'],
            "surf2": ['{"k":"PERSON","s":"Apollo"}'],
        },
    )
    _native_datetimes(store, tag)
    yield ids
    _cleanup(store, tag)
    store.execute(
        "MATCH (n) WHERE n.subject_uuid = $e OR n.episode_uuid IN $eps DETACH DELETE n",
        params={"e": ids["e"], "eps": [ids["ep1"], ids["ep2"]]},
    )


@pytest.fixture
def namespace_graph(store: Any) -> Iterator[dict[str, str]]:
    """The same-named entity and facts in the default silo and in another namespace."""

    tag = f"test-entity-profile-ns-{uuidlib.uuid4()}"
    ids = {
        "e": f"{tag}-e", "p": f"{tag}-p",
        "other_e": f"{tag}-other-e", "other_p": f"{tag}-other-p",
        "ep": f"{tag}-ep", "ep_other": f"{tag}-ep-other",
        "f_default": f"{tag}-f-default", "f_foreign_edge": f"{tag}-f-foreign-edge",
        "f_other": f"{tag}-f-other", "other_ns": f"{tag}-other",
    }
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Apollo Service', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p:Entity {uuid:$p, name:'Zephyr Peer', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (oe:Entity {uuid:$other_e, name:'Apollo Service', test_tag:$t, namespace:$ns,
                            group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (op:Entity {uuid:$other_p, name:'Zephyr Peer', test_tag:$t, namespace:$ns,
                            group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (ep:Episodic {uuid:$ep, name:'default episode', test_tag:$t, group_id:'default',
                             namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (epo:Episodic {uuid:$ep_other, name:'other episode', test_tag:$t, group_id:$ns,
                              namespace:$ns, valid_at:$t1, created_at:$t1})
        CREATE (ep)-[:MENTIONS {surfaces:$surf}]->(e)
        CREATE (e)-[:RELATES_TO {uuid:$f_default, fact:'Apollo Service depends on Zephyr Peer',
                          name:'uses', valid_at:$t1, created_at:$t1, episodes:[$ep],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$f_foreign_edge, fact:'Apollo Service foreign fact',
                          name:'uses', valid_at:$t2, created_at:$t2, episodes:[$ep_other],
                          group_id:$ns, namespace:$ns, test_tag:$t}]->(p)
        CREATE (oe)-[:RELATES_TO {uuid:$f_other, fact:'Apollo Service other namespace fact',
                          name:'uses', valid_at:$t1, created_at:$t1, episodes:[$ep_other],
                          group_id:$ns, namespace:$ns, test_tag:$t}]->(op)
        """,
        params={
            **ids, "t": tag, "ns": ids["other_ns"], "t1": _T1, "t2": _T2,
            "surf": ['{"k":"ORG","s":"Apollo Service"}'],
        },
    )
    _native_datetimes(store, tag)
    yield ids
    _cleanup(store, tag)


@pytest.fixture
def hidden_graph(store: Any) -> Iterator[dict[str, str]]:
    """One visible live fact and past fact, plus retired, pending, and textless links."""

    tag = f"test-entity-profile-hidden-{uuidlib.uuid4()}"
    ids = {
        "e": f"{tag}-e", "p": f"{tag}-p", "p_retired": f"{tag}-p-retired",
        "p_pending": f"{tag}-p-pending", "p_similar": f"{tag}-p-similar",
        "ep": f"{tag}-ep", "ep_retired": f"{tag}-ep-retired",
        "live": f"{tag}-live", "past": f"{tag}-past",
        "retired": f"{tag}-retired", "pending": f"{tag}-pending",
        "similar": f"{tag}-similar",
    }
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Apollo Service', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p:Entity {uuid:$p, name:'Zephyr Peer', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (pr:Entity {uuid:$p_retired, name:'Retired Peer', test_tag:$t,
                           namespace:'default', group_id:'default', freshness:'ACTIVE',
                           scope:'PERSISTENT', memory_retired:true})
        CREATE (pp:Entity {uuid:$p_pending, name:'Pending Peer', test_tag:$t,
                           namespace:'default', group_id:'default', freshness:'ACTIVE',
                           scope:'PERSISTENT', rederive_pending:true})
        CREATE (ps:Entity {uuid:$p_similar, name:'Similar Peer', test_tag:$t,
                           namespace:'default', group_id:'default', freshness:'ACTIVE',
                           scope:'PERSISTENT'})
        CREATE (ep:Episodic {uuid:$ep, name:'main episode', test_tag:$t, group_id:'default',
                             namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (epr:Episodic {uuid:$ep_retired, name:'retired episode', test_tag:$t,
                              group_id:'default', namespace:'default', valid_at:$t2,
                              created_at:$t2, memory_retired:true})
        CREATE (ep)-[:MENTIONS {surfaces:$surf}]->(e)
        CREATE (epr)-[:MENTIONS {surfaces:$surf_retired}]->(e)
        CREATE (e)-[:RELATES_TO {uuid:$live, fact:'Apollo Service depends on Zephyr Peer',
                          name:'uses', valid_at:$t1, created_at:$t1, episodes:[$ep],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$past, fact:'Apollo Service knew Zephyr Peer',
                          name:'uses', valid_at:$t1, invalid_at:$t3, expired_at:$exp,
                          created_at:$t1, episodes:[$ep], group_id:'default',
                          namespace:'default', test_tag:$t}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$retired, fact:'Apollo Service retired hidden fact',
                          name:'uses', valid_at:$t2, created_at:$t2, episodes:[$ep_retired],
                          group_id:'default', namespace:'default', test_tag:$t,
                          memory_retired:true}]->(pr)
        CREATE (e)-[:RELATES_TO {uuid:$pending, fact:'Apollo Service pending hidden fact',
                          name:'uses', valid_at:$t2, created_at:$t2, episodes:[$ep],
                          group_id:'default', namespace:'default', test_tag:$t,
                          rederive_pending:true}]->(pp)
        CREATE (e)-[:RELATES_TO {uuid:$similar, name:'similar_to', weight:0.9,
                          valid_at:$t2, created_at:$t2, episodes:[$ep],
                          group_id:'default', namespace:'default', test_tag:$t}]->(ps)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2, "t3": _T3, "exp": _EXPIRED,
            "surf": ['{"k":"ORG","s":"Apollo Service"}'],
            "surf_retired": ['{"k":"ORG","s":"Retired Alias"}'],
        },
    )
    _native_datetimes(store, tag)
    yield ids
    _cleanup(store, tag)


@pytest.fixture
def erase_graph(store: Any) -> Iterator[dict[str, str]]:
    """A replaced fact, its replacing fact, and an unrelated live fact."""

    tag = f"test-entity-profile-erase-{uuidlib.uuid4()}"
    ids = {
        "e": f"{tag}-e", "p": f"{tag}-p",
        "ep_old": f"{tag}-ep-old", "ep_replace": f"{tag}-ep-replace",
        "replaced": f"{tag}-replaced", "replacing": f"{tag}-replacing",
        "live": f"{tag}-live",
    }
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Apollo Service', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p:Entity {uuid:$p, name:'Zephyr Peer', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (epo:Episodic {uuid:$ep_old, name:'old episode', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (epr:Episodic {uuid:$ep_replace, name:'replacing episode', test_tag:$t,
                              group_id:'default', namespace:'default', valid_at:$t2,
                              created_at:$t2})
        CREATE (e)-[:RELATES_TO {uuid:$replaced, fact:'Apollo Service used Zephyr Peer',
                          name:'uses', valid_at:$t1, invalid_at:$t2, expired_at:$exp,
                          created_at:$t1, episodes:[$ep_old], group_id:'default',
                          namespace:'default', test_tag:$t,
                          ended_by_reason:'newer_candidate', ended_by_episode:$ep_replace,
                          ended_by_edge:$replacing}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$replacing, fact:'Apollo Service replaced marker fact',
                          name:'uses', valid_at:$t2, created_at:$t2, episodes:[$ep_replace],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (e)-[:RELATES_TO {uuid:$live, fact:'Apollo Service keeps Zephyr Peer',
                          name:'uses', valid_at:$t3, created_at:$t3, episodes:[$ep_old],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2, "t3": _T3, "exp": _EXPIRED,
        },
    )
    _native_datetimes(store, tag)
    yield ids
    _cleanup(store, tag)


@pytest.fixture
def merge_graph(store: Any) -> Iterator[dict[str, str]]:
    """Absorbed A and survivor B, each mentioned once and each with one live fact."""

    tag = f"test-entity-profile-merge-{uuidlib.uuid4()}"
    ids = {
        "a": f"{tag}-a", "b": f"{tag}-b", "p": f"{tag}-p",
        "ep_a": f"{tag}-ep-a", "ep_b": f"{tag}-ep-b",
        "f_a": f"{tag}-f1", "f_b": f"{tag}-f2",
    }
    store.execute(
        """
        CREATE (a:Entity {uuid:$a, name:'Apollo Alpha', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (b:Entity {uuid:$b, name:'Apollo Beta', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p:Entity {uuid:$p, name:'Zephyr Peer', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (epa:Episodic {uuid:$ep_a, name:'alpha episode', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (epb:Episodic {uuid:$ep_b, name:'beta episode', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2})
        CREATE (epa)-[:MENTIONS {surfaces:$surf_a}]->(a)
        CREATE (epb)-[:MENTIONS {surfaces:$surf_b}]->(b)
        CREATE (a)-[:RELATES_TO {uuid:$f_a, fact:'Apollo Alpha depends on Zephyr Peer',
                          name:'uses', valid_at:$t1, created_at:$t1, episodes:[$ep_a],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (b)-[:RELATES_TO {uuid:$f_b, fact:'Apollo Beta depends on Zephyr Peer',
                          name:'uses', valid_at:$t2, created_at:$t2, episodes:[$ep_b],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2,
            "surf_a": ['{"k":"ORG","s":"Apollo Alpha"}', '{"k":"ORG","s":"Alpha Nickname"}'],
            "surf_b": ['{"k":"ORG","s":"Apollo Beta"}'],
        },
    )
    _native_datetimes(store, tag)
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
async def test_full_profile_names_facts_dispute_and_typed_value(
    store: Any, full_graph: dict[str, str]
) -> None:
    """Fails if names, mention span, fact classification, dispute, or the scalar change differ."""

    adapter = MemoryGraphAdapter(neo4j=store)
    _record_seats(adapter, full_graph)

    profile = await run_entity_profile(
        adapter, subject=full_graph["e"], namespace="default", changes="latest", now=_NOW
    )

    assert profile.uuid == full_graph["e"]
    assert profile.name == "Apollo Service"
    assert profile.names == (NameCount(name="Apollo", count=2),
                             NameCount(name="Apollo Service", count=1))
    assert profile.mention_count == 2
    assert parse_iso8601(profile.first_seen) == parse_iso8601(_T1)
    assert parse_iso8601(profile.last_seen) == parse_iso8601(_T2)
    assert profile.state_incomplete is False
    assert profile.truncated == ()

    # Live facts, created_at newest first: f4 (T4), f3 (T3), f2 (T2), f1 (T1).
    assert tuple(fact.uuid for fact in profile.facts) == (
        full_graph["f4"], full_graph["f3"], full_graph["f2"], full_graph["f1"],
    )
    assert tuple(fact.text for fact in profile.facts) == (
        "Apollo Service supplies Zephyr Peer",
        "Apollo Service partners with Zephyr Peer",
        "Apollo Service hosts Zephyr Peer",
        "Apollo Service depends on Zephyr Peer",
    )
    assert tuple(fact.disputed for fact in profile.facts) == (True, True, False, False)
    assert tuple(fact.source_uuid for fact in profile.facts) == (full_graph["e"],) * 4
    assert tuple(fact.target_uuid for fact in profile.facts) == (full_graph["p"],) * 4
    assert tuple(fact.target_name for fact in profile.facts) == ("Zephyr Peer",) * 4
    assert parse_iso8601(_fact(profile, full_graph["f1"]).valid_at) == parse_iso8601(_T1)
    assert parse_iso8601(_fact(profile, full_graph["f2"]).valid_at) == parse_iso8601(_T2)

    replacing = _fact(profile, full_graph["f2"])
    assert tuple(past.uuid for past in replacing.replaces) == (full_graph["replaced"],)
    replaced = replacing.replaces[0]
    assert replaced.kind == "replaced"
    assert replaced.by_uuid == full_graph["f2"]
    assert replaced.by_text == "Apollo Service hosts Zephyr Peer"
    assert replaced.text == "Apollo Service used Zephyr Peer"
    assert parse_iso8601(replaced.changed_at) == parse_iso8601(_T2)
    assert replaced.said_at is None
    assert parse_iso8601(replaced.learned_at) == parse_iso8601(_EXPIRED)
    assert _fact(profile, full_graph["f1"]).replaces == ()
    assert _fact(profile, full_graph["f3"]).replaces == ()
    assert _fact(profile, full_graph["f4"]).replaces == ()

    assert tuple(past.uuid for past in profile.past_facts) == (
        full_graph["unlinked"], full_graph["own_end"],
    )
    unlinked = _past(profile, full_graph["unlinked"])
    assert unlinked.kind == "not_current"
    assert unlinked.by_uuid is None
    assert unlinked.by_text is None
    assert parse_iso8601(unlinked.changed_at) == parse_iso8601(_T4)
    own_end = _past(profile, full_graph["own_end"])
    assert own_end.kind == "ended"
    assert own_end.by_uuid is None
    assert own_end.by_text is None
    assert parse_iso8601(own_end.changed_at) == parse_iso8601(_T3)
    assert parse_iso8601(own_end.learned_at) == parse_iso8601(_EXPIRED)

    assert len(profile.disputed_facts) == 1
    dispute = profile.disputed_facts[0]
    assert dispute.kept_uuid == full_graph["f3"]
    assert dispute.kept_text == "Apollo Service partners with Zephyr Peer"
    assert dispute.cause_uuid == full_graph["f4"]
    assert dispute.cause_text == "Apollo Service supplies Zephyr Peer"
    assert dispute.kept_by == "authority"

    assert len(profile.values) == 1
    value = profile.values[0]
    assert value.attribute == "seats"
    assert value.scope == ""
    assert value.value_kind == "count"
    assert value.unit == ""
    assert value.value == 6
    assert parse_iso8601(value.since) == parse_iso8601(_T2)
    assert len(value.changes) == 1
    assert value.changes[0].kind == "changed"
    assert value.changes[0].previous_value == 5
    assert parse_iso8601(value.changes[0].changed_at) == parse_iso8601(_T2)
    assert profile.ended_values == ()
    assert profile.disputed_values == ()


@pytest.mark.online
async def test_namespace_isolation_hides_other_silo(
    store: Any, namespace_graph: dict[str, str]
) -> None:
    """Fails if another namespace's entity or fact edge leaks into the default profile."""

    profile = await _profile(store, namespace_graph["e"])
    assert tuple(fact.uuid for fact in profile.facts) == (namespace_graph["f_default"],)
    assert profile.past_facts == ()
    assert "foreign fact" not in repr(profile)
    assert "other namespace fact" not in repr(profile)

    other = await _profile(store, namespace_graph["other_e"], namespace_graph["other_ns"])
    assert tuple(fact.uuid for fact in other.facts) == (namespace_graph["f_other"],)

    adapter = MemoryGraphAdapter(neo4j=store)
    with pytest.raises(ValueError, match="unknown subject"):
        await run_entity_profile(
            adapter,
            subject=namespace_graph["e"],
            namespace=namespace_graph["other_ns"],
            changes="latest",
            now=_NOW,
        )


@pytest.mark.online
async def test_hidden_facts_never_appear(store: Any, hidden_graph: dict[str, str]) -> None:
    """Fails if a retired-peer, rederive-pending, or textless similarity fact is shown."""

    profile = await _profile(store, hidden_graph["e"])

    assert {fact.uuid for fact in profile.facts} == {hidden_graph["live"]}
    assert {past.uuid for past in profile.past_facts} == {hidden_graph["past"]}
    assert tuple(fact.uuid for fact in profile.facts) == (hidden_graph["live"],)
    assert tuple(past.uuid for past in profile.past_facts) == (hidden_graph["past"],)
    assert "retired hidden fact" not in repr(profile)
    assert "pending hidden fact" not in repr(profile)
    assert "Retired Peer" not in repr(profile)
    assert "Pending Peer" not in repr(profile)
    assert "Similar Peer" not in repr(profile)
    # The retired episode mentions the entity too (valid_at _T2) but is left out entirely.
    assert "Retired Alias" not in repr(profile)
    assert profile.names == (NameCount(name="Apollo Service", count=1),)
    assert profile.mention_count == 1
    assert parse_iso8601(profile.last_seen) == parse_iso8601(_T1)
    assert parse_iso8601(profile.first_seen) == parse_iso8601(_T1)


@pytest.mark.online
async def test_erasing_replacing_episode_unlinks_replaced_fact(
    store: Any, erase_graph: dict[str, str]
) -> None:
    """Fails if the erased replacer's text or ended-by link survives in the profile."""

    before = await _profile(store, erase_graph["e"])
    replacing = _fact(before, erase_graph["replacing"])
    assert tuple(past.uuid for past in replacing.replaces) == (erase_graph["replaced"],)
    assert replacing.replaces[0].kind == "replaced"
    assert replacing.replaces[0].by_uuid == erase_graph["replacing"]

    result = MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        erase_graph["ep_replace"],
        operation_id=uuidlib.uuid4().hex,
        erased_uuids=[erase_graph["ep_replace"]],
        deletable_entity_uuids=[],
    )

    assert result["derived_edges_deleted_uuids"] == [erase_graph["replacing"]]
    assert result["derived_edges_flagged_uuids"] == []
    assert result["memory_touched"] == 1
    assert _count(
        store, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN count(r) AS c",
        u=erase_graph["replacing"],
    ) == 0
    assert _count(
        store, "MATCH (n:Episodic {uuid: $u}) RETURN count(n) AS c", u=erase_graph["ep_replace"],
    ) == 0

    profile = await _profile(store, erase_graph["e"])
    assert "Apollo Service replaced marker fact" not in repr(profile)
    assert tuple(fact.uuid for fact in profile.facts) == (erase_graph["live"],)
    assert tuple(past.uuid for past in profile.past_facts) == (erase_graph["replaced"],)
    past = profile.past_facts[0]
    assert past.kind == "not_current"
    assert past.by_uuid is None
    assert past.by_text is None
    assert past.text == "Apollo Service used Zephyr Peer"


@pytest.mark.online
async def test_merge_then_unmerge_restores_both_profiles(
    store: Any, journal: GraphOperationsJournal, merge_graph: dict[str, str]
) -> None:
    """Fails if B does not gain A's names and facts on merge, or unmerge does not restore."""

    before_a = await _profile(store, merge_graph["a"])
    before_b = await _profile(store, merge_graph["b"])
    assert tuple(fact.uuid for fact in before_a.facts) == (merge_graph["f_a"],)
    assert tuple(fact.uuid for fact in before_b.facts) == (merge_graph["f_b"],)

    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)

    merged = merger.merge(
        survivor_uuid=merge_graph["b"], absorbed_uuid=merge_graph["a"], similarity=0.97
    )
    assert merged["merged"] == 1, merged
    assert journal.get(merged["op_id"])["state"] == "COMMITTED"

    merged_b = await _profile(store, merge_graph["b"])
    # created_at newest first: f_b (T2) before f_a (T1).
    assert tuple(fact.uuid for fact in merged_b.facts) == (
        merge_graph["f_b"], merge_graph["f_a"],
    )
    assert merged_b.names == (
        NameCount(name="Alpha Nickname", count=1),
        NameCount(name="Apollo Alpha", count=1),
        NameCount(name="Apollo Beta", count=1),
    )
    assert merged_b.mention_count == 2
    assert parse_iso8601(merged_b.first_seen) == parse_iso8601(_T1)
    assert parse_iso8601(merged_b.last_seen) == parse_iso8601(_T2)

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res

    after_a = await _profile(store, merge_graph["a"])
    after_b = await _profile(store, merge_graph["b"])
    assert after_a == before_a
    assert after_b == before_b


@pytest.mark.online
async def test_facts_that_start_later_are_upcoming(store: Any, full_graph: dict[str, str]) -> None:
    """Read before the change dates: replaced facts are still current, with or without a recorded reason."""

    early = datetime(2023, 3, 1, tzinfo=timezone.utc)
    result = await run_entity_profile(
        MemoryGraphAdapter(neo4j=store), subject=full_graph["e"], namespace="default",
        changes="latest", now=early,
    )
    assert {fact.uuid for fact in result.facts} == {
        full_graph["f1"], full_graph["replaced"], full_graph["unlinked"],
    }
    assert [fact.uuid for fact in result.upcoming_facts] == [
        full_graph["f2"], full_graph["f3"], full_graph["f4"],
    ]
    assert [fact.disputed for fact in result.upcoming_facts] == [False, True, True]
    assert {past.uuid for past in result.past_facts} == {
        full_graph["own_end"],
    }

    later = await _profile(store, full_graph["e"])
    assert later.upcoming_facts == ()
