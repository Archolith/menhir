"""Entity listings on BOTH graph engines, through the production entry points.

``list_profile_entities`` reads the ordinary entities in one namespace, optionally of
one kind, in case-insensitive name order with keyset paging. These tests build the same
graph on Neo4j and FalkorDBLite and assert the exact listing each engine produces: the
kind filter, namespace isolation, retired / candidate / structural nodes hidden, a
mention count that ignores retired episodes, and identical paging order on both engines.

Dates are ISO strings on FalkorDB and native datetimes on Neo4j (the shape Graphiti
stores there). All names are invented.

Entry point driven here: ``list_profile_entities`` over a real
``MemoryGraphAdapter(neo4j=store)``.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.temporal import parse_iso8601
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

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

    repo = FalkorLiteRepository(tmp_path / "list-entities.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _is_falkor(store: Any) -> bool:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    return isinstance(store, FalkorLiteRepository)


def _native_datetimes(store: Any, tag: str) -> None:
    """Store dates as native datetimes on Neo4j; FalkorDB keeps ISO strings."""

    if _is_falkor(store):
        return
    store.execute(
        "MATCH (e:Episodic) WHERE e.test_tag = $t "
        "SET e.valid_at = datetime(e.valid_at), e.created_at = datetime(e.created_at)",
        params={"t": tag},
    )


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _list(
    store: Any,
    *,
    namespace: str = "default",
    kind: str | None = None,
    limit: int = 50,
    after: str | None = None,
) -> list[dict[str, Any]]:
    adapter = MemoryGraphAdapter(neo4j=store)
    return adapter.list_profile_entities(
        namespace=namespace, kind=kind, limit=limit, after=after
    )


def _entity_exists(store: Any, node_uuid: str, *, namespace: str = "default") -> bool:
    adapter = MemoryGraphAdapter(neo4j=store)
    return adapter.fetch_profile_entity(node_uuid=node_uuid, namespace=namespace) is not None


def _names(rows: list[dict[str, Any]]) -> list[str]:
    return [str(row["name"]) for row in rows]


@pytest.fixture
def mixed_graph(store: Any) -> Iterator[dict[str, str]]:
    """Ordinary, retired, candidate, structural, and other-namespace entities."""

    tag = f"test-list-entities-{uuidlib.uuid4()}"
    ids = {
        "a": f"{tag}-a", "b": f"{tag}-b", "c": f"{tag}-c",
        "retired": f"{tag}-retired", "candidate": f"{tag}-candidate",
        "structural": f"{tag}-structural", "gone": f"{tag}-gone",
        "other": f"{tag}-other",
        "ep_a": f"{tag}-ep-a", "ep_b": f"{tag}-ep-b",
        "ep_retired": f"{tag}-ep-retired",
        "p": f"{tag}-p", "other_ns": f"{tag}-ns",
    }
    store.execute(
        """
        CREATE (a:Entity {uuid:$a, name:'Apollo Service', entity_kind:'Service', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (b:Entity {uuid:$b, name:'beta thing', entity_kind:'Product', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT'})
        CREATE (c:Entity {uuid:$c, name:'Zephyr Peer', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (r:Entity {uuid:$retired, name:'Retired Row', entity_kind:'Service', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'ACTIVE',
                          scope:'PERSISTENT', memory_retired:true})
        CREATE (cd:Entity {uuid:$candidate, name:'Candidate Row', entity_kind:'Service',
                           test_tag:$t, namespace:'default', group_id:'default',
                           freshness:'ACTIVE', scope:'CANDIDATE'})
        CREATE (st:Entity {uuid:$structural, name:'Structural Row', test_tag:$t,
                           namespace:'default', group_id:'default', freshness:'ACTIVE',
                           scope:'PERSISTENT', structure_role:'file'})
        CREATE (g:Entity {uuid:$gone, name:'Gone Row', entity_kind:'Service', test_tag:$t,
                          namespace:'default', group_id:'default', freshness:'GONE',
                          scope:'PERSISTENT'})
        CREATE (o:Entity {uuid:$other, name:'Apollo Service', entity_kind:'Service', test_tag:$t,
                          namespace:$ns, group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p:Entity {uuid:$p, name:'Retired Peer', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (epa:Episodic {uuid:$ep_a, name:'ep a', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (epb:Episodic {uuid:$ep_b, name:'ep b', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t3, created_at:$t3})
        CREATE (epr:Episodic {uuid:$ep_retired, name:'ep retired', test_tag:$t,
                              group_id:'default', namespace:'default', valid_at:$t2,
                              created_at:$t2, memory_retired:true})
        CREATE (epa)-[:MENTIONS {surfaces:$surf}]->(a)
        CREATE (epb)-[:MENTIONS {surfaces:$surf}]->(a)
        CREATE (epr)-[:MENTIONS {surfaces:$surf}]->(a)
        CREATE (epa)-[:MENTIONS {surfaces:$surf}]->(c)
        CREATE (epr)-[:MENTIONS {surfaces:$surf}]->(p)
        """,
        params={
            **ids, "t": tag, "ns": ids["other_ns"], "t1": _T1, "t2": _T2, "t3": _T3,
            "surf": ['{"k":"ORG","s":"Apollo Service"}'],
        },
    )
    _native_datetimes(store, tag)
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_listing_hides_retired_candidate_gone_and_structural(
    store: Any, mixed_graph: dict[str, str]
) -> None:
    """Fails if a retired, candidate, gone, or structural entity is listed."""

    rows = _list(store)
    assert _names(rows) == ["Apollo Service", "beta thing", "Zephyr Peer"]
    shown = {str(row["uuid"]) for row in rows}
    assert mixed_graph["retired"] not in shown
    assert mixed_graph["candidate"] not in shown
    assert mixed_graph["structural"] not in shown
    assert mixed_graph["gone"] not in shown
    # ``p`` is only mentioned by the retired episode, so it is derived-retired and hidden.
    assert mixed_graph["p"] not in shown
    # The same-named entity in another namespace is not this namespace's row.
    assert all(str(row["uuid"]) != mixed_graph["other"] for row in rows)


@pytest.mark.online
def test_kind_filter_selects_one_kind_only(store: Any, mixed_graph: dict[str, str]) -> None:
    """Fails if the kind filter admits a different kind or drops an untyped match."""

    services = _list(store, kind="Service")
    assert _names(services) == ["Apollo Service"]
    assert all(row["entity_kind"] == "Service" for row in services)
    products = _list(store, kind="Product")
    assert _names(products) == ["beta thing"]


@pytest.mark.online
def test_namespace_isolation(store: Any, mixed_graph: dict[str, str]) -> None:
    """Fails if another namespace's entity leaks into the default listing."""

    default = _list(store, namespace="default")
    assert {str(row["uuid"]) for row in default} == {
        mixed_graph["a"], mixed_graph["b"], mixed_graph["c"],
    }
    other = _list(store, namespace=mixed_graph["other_ns"])
    assert _names(other) == ["Apollo Service"]
    assert {str(row["uuid"]) for row in other} == {mixed_graph["other"]}


@pytest.mark.online
def test_mention_count_and_last_seen_ignore_retired_episodes(
    store: Any, mixed_graph: dict[str, str]
) -> None:
    """Fails if a retired episode counts toward mention_count or dates last_seen."""

    rows = {str(row["uuid"]): row for row in _list(store)}
    apollo = rows[mixed_graph["a"]]
    # ep_a and ep_b mention Apollo; ep_retired is retired and must not count.
    assert apollo["mention_count"] == 2
    assert parse_iso8601(apollo["last_seen"]) == parse_iso8601(_T3)
    zephyr = rows[mixed_graph["c"]]
    assert zephyr["mention_count"] == 1
    assert parse_iso8601(zephyr["last_seen"]) == parse_iso8601(_T1)
    beta = rows[mixed_graph["b"]]
    assert beta["mention_count"] == 0
    assert beta["last_seen"] is None


@pytest.mark.online
def test_paging_order_is_identical_on_both_engines(
    store: Any, mixed_graph: dict[str, str]
) -> None:
    """Fails if the name-then-uuid order differs between pages or engines."""

    all_rows = _list(store)
    full_order = [(str(row["name"]).lower(), str(row["uuid"])) for row in all_rows]
    assert full_order == sorted(full_order)

    seen: list[str] = []
    after: str | None = None
    while True:
        page = _list(store, limit=1, after=after)
        if not page:
            break
        seen.append(str(page[0]["uuid"]))
        after = str(page[0]["uuid"])
    assert seen == [str(row["uuid"]) for row in all_rows]


@pytest.fixture
def case_and_non_ascii_graph(store: Any) -> Iterator[dict[str, str]]:
    """Names that differ only in case, plus non-ASCII names, in one namespace."""

    tag = f"test-list-entities-case-{uuidlib.uuid4()}"
    ids = {
        "zoe_lower": f"{tag}-zoe-lower", "zoe_upper": f"{tag}-zoe-upper",
        "olaf": f"{tag}-olaf", "angstrom": f"{tag}-angstrom",
        "zzz": f"{tag}-zzz", "aaa": f"{tag}-aaa",
    }
    store.execute(
        """
        CREATE (:Entity {uuid:$zoe_lower, name:'zoe', entity_kind:'Person', test_tag:$t,
                         namespace:'default', group_id:'default', freshness:'ACTIVE',
                         scope:'PERSISTENT'})
        CREATE (:Entity {uuid:$zoe_upper, name:'Zoe', entity_kind:'Person', test_tag:$t,
                         namespace:'default', group_id:'default', freshness:'ACTIVE',
                         scope:'PERSISTENT'})
        CREATE (:Entity {uuid:$olaf, name:'Ölaf', entity_kind:'Person', test_tag:$t,
                         namespace:'default', group_id:'default', freshness:'ACTIVE',
                         scope:'PERSISTENT'})
        CREATE (:Entity {uuid:$angstrom, name:'Ångström', entity_kind:'Person', test_tag:$t,
                         namespace:'default', group_id:'default', freshness:'ACTIVE',
                         scope:'PERSISTENT'})
        CREATE (:Entity {uuid:$zzz, name:'zzz', entity_kind:'Person', test_tag:$t,
                         namespace:'default', group_id:'default', freshness:'ACTIVE',
                         scope:'PERSISTENT'})
        CREATE (:Entity {uuid:$aaa, name:'aaa', entity_kind:'Person', test_tag:$t,
                         namespace:'default', group_id:'default', freshness:'ACTIVE',
                         scope:'PERSISTENT'})
        """,
        params={**ids, "t": tag},
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_paging_over_case_only_and_non_ascii_names_is_identical_on_both_engines(
    store: Any, case_and_non_ascii_graph: dict[str, str]
) -> None:
    """Pages of one row over case-only and non-ASCII names: the same full sequence, once each."""

    all_rows = _list(store, kind="Person")
    expected_uuids = [str(row["uuid"]) for row in all_rows]
    # The exact expected order on the shared sort key: toLower(name) then uuid. Case-only names
    # collapse to the same key, so their order is decided by uuid alone.
    expected_keys = [(str(row["name"]).lower(), str(row["uuid"])) for row in all_rows]
    assert expected_keys == sorted(expected_keys)

    seen: list[str] = []
    after: str | None = None
    while True:
        page = _list(store, kind="Person", limit=1, after=after)
        if not page:
            break
        seen.append(str(page[0]["uuid"]))
        after = str(page[0]["uuid"])
    assert seen == expected_uuids
    assert len(seen) == len(set(seen))
    assert set(seen) == set(case_and_non_ascii_graph.values())
    # The cursor never carries a name; the read resolved the anchor to its own sort key.
    assert "sort_name" not in all_rows[0]


@pytest.mark.online
def test_expired_anchor_behaves_identically_on_both_engines(
    store: Any, case_and_non_ascii_graph: dict[str, str]
) -> None:
    """A cursor whose anchor was deleted raises ``ListCursorExpired`` on both engines.

    The adapter's anchor read turns a vanished anchor into the expired-cursor error; here we assert
    the two engines agree, so the service sees identical inputs.
    """

    from menhir.infrastructure.memory_queries_provenance import ListCursorExpired

    first_page = _list(store, kind="Person", limit=1)
    anchor = str(first_page[0]["uuid"])
    assert _entity_exists(store, anchor)

    store.execute(
        "MATCH (n:Entity {uuid:$u}) DETACH DELETE n", params={"u": anchor}
    )

    # The anchor is gone: the listing read raises the expired-cursor error.
    with pytest.raises(ListCursorExpired, match="cursor expired"):
        _list(store, kind="Person", limit=1, after=anchor)
    assert not _entity_exists(store, anchor)
