"""Profile-fact reads on BOTH graph engines, through the production entry points.

``fetch_profile_facts`` (by touching node) and ``fetch_profile_facts_by_uuid`` (by edge) serve
the fact rows of one entity profile. Both run the same ``_profile_fact_query`` predicate: the
fact text must be present, the edge must not be rederive-pending, the edge must belong to the
caller's namespace, and NEITHER endpoint may be retired -- where "retired" is the derived rule
(``memory_retired_cypher``): the stored ``memory_retired`` bit, or an ordinary Entity whose
every mentioning Episodic is itself retired.

These tests build the same graph on Neo4j and FalkorDBLite and assert the exact rows each
engine returns, so a difference between the two backends fails here. They pin TODAY'S query
behaviour; the query itself lives in
``src/menhir/infrastructure/memory_queries_provenance.py`` (``_profile_fact_query``).

All names are invented.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

_NS = f"profile-facts-parity-{uuidlib.uuid4()}"
_OTHER_NS = f"profile-facts-parity-other-{uuidlib.uuid4()}"
_BATCH = 500

_S = "2026-01-01T00:00:00+00:00"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "profile-facts-parity.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _is_falkor(store: Any) -> bool:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    return isinstance(store, FalkorLiteRepository)


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _native_datetimes(store: Any, tag: str) -> None:
    """Store dates as native datetimes on Neo4j; FalkorDB keeps ISO strings (as graphiti does)."""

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


def _create_nodes(store: Any, tag: str, rows: list[dict[str, Any]]) -> None:
    """Create the test's entities, namespaced so both spellings of the silo match."""

    store.execute(
        """
        UNWIND $rows AS row
        CREATE (:Entity {uuid: row.uuid, name: row.name, test_tag: $t,
                         namespace: row.namespace, group_id: row.namespace,
                         freshness: 'ACTIVE', scope: 'PERSISTENT',
                         user_flagged: coalesce(row.user_flagged, false),
                         memory_retired: coalesce(row.memory_retired, false)})
        """,
        params={"rows": rows, "t": tag},
    )


def _seed_mentions(store: Any, tag: str, entity_uuid: str, episodes: list[dict[str, Any]]) -> None:
    """Attach mentioning Episodic nodes to one entity, in batches."""

    for start in range(0, len(episodes), _BATCH):
        batch = episodes[start:start + _BATCH]
        store.execute(
            """
            MATCH (e:Entity {uuid:$e})
            UNWIND $rows AS row
            CREATE (ep:Episodic {uuid: row.uuid, test_tag: $t, group_id: $ns,
                                 namespace: $ns, created_at: row.created_at,
                                 valid_at: row.created_at,
                                 memory_retired: coalesce(row.memory_retired, false)})
            CREATE (ep)-[:MENTIONS {surfaces: []}]->(e)
            """,
            params={"rows": batch, "t": tag, "e": entity_uuid, "ns": _NS},
        )


def _seed_facts(store: Any, tag: str, rows: list[dict[str, Any]]) -> None:
    """Create RELATES_TO fact edges ``(source)-[r]->(target)`` in batches."""

    for start in range(0, len(rows), _BATCH):
        batch = rows[start:start + _BATCH]
        store.execute(
            """
            UNWIND $rows AS row
            MATCH (a:Entity {uuid: row.source})
            MATCH (b:Entity {uuid: row.target})
            CREATE (a)-[:RELATES_TO {uuid: row.uuid, fact: row.fact, name: row.name,
                                     valid_at: row.valid_at, invalid_at: row.invalid_at,
                                     expired_at: row.expired_at, created_at: row.created_at,
                                     episodes: row.episodes, group_id: row.namespace,
                                     namespace: row.namespace, test_tag: $t,
                                     rederive_pending: coalesce(row.rederive_pending, false)}]->(b)
            """,
            params={"rows": batch, "t": tag},
        )


def _fact(
    uuid: str,
    *,
    source: str,
    target: str,
    namespace: str = _NS,
    created_at: str = _S,
    fact: str | None = "A fact",
    invalid_at: str | None = None,
    expired_at: str | None = None,
    rederive_pending: bool | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "uuid": uuid, "source": source, "target": target, "namespace": namespace,
        "fact": fact, "name": "REL", "valid_at": created_at, "invalid_at": invalid_at,
        "expired_at": expired_at, "created_at": created_at, "episodes": [],
        "rederive_pending": rederive_pending,
    }
    if fact is None:
        row.pop("fact")
    return row


def _uuids(rows: list[dict[str, object]]) -> list[str]:
    return [str(row["uuid"]) for row in rows]


def _fetch(store: Any, node_uuids: list[str], *, limit: int = 500) -> list[dict[str, object]]:
    return MemoryGraphAdapter(neo4j=store).fetch_profile_facts(
        node_uuids=node_uuids, namespace=_NS, limit=limit
    )


@pytest.mark.online
async def test_endpoint_retirement_rules_exclude_and_include_the_right_facts(
    store: Any,
) -> None:
    """Fails if derived-retired, stored-retired, flagged, or unmentioned endpoints diverge."""

    tag = f"test-profile-facts-retire-{uuidlib.uuid4()}"

    def ep(name: str, *, retired: bool = False, day: int = 1) -> dict[str, Any]:
        return {
            "uuid": f"{tag}-{name}", "created_at": f"2026-01-{day:02d}T00:00:00.{day:06d}Z",
            "memory_retired": retired,
        }

    nodes = [
        {"uuid": f"{tag}-s", "name": "Subject", "namespace": _NS},
        {"uuid": f"{tag}-derived", "name": "Derived Retired", "namespace": _NS},
        {"uuid": f"{tag}-mixed", "name": "Mixed Mentions", "namespace": _NS},
        {"uuid": f"{tag}-silent", "name": "No Mentions", "namespace": _NS},
        {"uuid": f"{tag}-stored", "name": "Stored Retired", "namespace": _NS,
         "memory_retired": True},
        {"uuid": f"{tag}-flagged", "name": "User Flagged", "namespace": _NS,
         "user_flagged": True},
    ]
    _create_nodes(store, tag, nodes)
    # (1) every mentioning episode retired -> derived retired.
    _seed_mentions(store, tag, f"{tag}-derived", [ep("der-derived", retired=True)])
    # (2) one non-retired mentioning episode -> live.
    _seed_mentions(
        store, tag, f"{tag}-mixed",
        [ep("mixed-retired", retired=True), ep("mixed-live", day=2)],
    )
    # (3) silent: no mentioning episode at all. (4) stored marker. (5) flagged, all retired.
    _seed_mentions(store, tag, f"{tag}-flagged", [ep("flagder", retired=True)])
    facts = [
        _fact(f"{tag}-f-derived", source=f"{tag}-s", target=f"{tag}-derived"),
        _fact(f"{tag}-f-mixed", source=f"{tag}-s", target=f"{tag}-mixed"),
        _fact(f"{tag}-f-silent", source=f"{tag}-s", target=f"{tag}-silent"),
        _fact(f"{tag}-f-stored", source=f"{tag}-s", target=f"{tag}-stored"),
        _fact(f"{tag}-f-flagged", source=f"{tag}-s", target=f"{tag}-flagged"),
    ]
    _seed_facts(store, tag, facts)
    _native_datetimes(store, tag)
    try:
        rows = _fetch(store, [f"{tag}-s"])
        assert _uuids(rows) == [
            f"{tag}-f-flagged", f"{tag}-f-mixed", f"{tag}-f-silent",
        ]
        by_uuid = MemoryGraphAdapter(neo4j=store).fetch_profile_facts_by_uuid(
            edge_uuids=[
                f"{tag}-f-derived", f"{tag}-f-mixed", f"{tag}-f-silent",
                f"{tag}-f-stored", f"{tag}-f-flagged",
            ],
            namespace=_NS,
        )
        # by-uuid is ordered by edge uuid and applies the same endpoint filters.
        assert sorted(_uuids(by_uuid)) == sorted(
            [f"{tag}-f-flagged", f"{tag}-f-mixed", f"{tag}-f-silent"]
        )
    finally:
        _cleanup(store, tag)


@pytest.mark.online
async def test_derived_retired_subject_hides_its_facts_in_both_directions(
    store: Any,
) -> None:
    """Fails if a derived-retired subject still surfaces facts it is either endpoint of."""

    tag = f"test-profile-facts-subject-{uuidlib.uuid4()}"
    nodes = [
        {"uuid": f"{tag}-s", "name": "Retired Subject", "namespace": _NS},
        {"uuid": f"{tag}-p", "name": "Peer", "namespace": _NS},
    ]
    _create_nodes(store, tag, nodes)
    # The subject's only mentioning episode is retired -> the subject itself is derived retired.
    _seed_mentions(
        store, tag, f"{tag}-s",
        [{"uuid": f"{tag}-ep", "created_at": "2026-01-01T00:00:00.000001Z",
          "memory_retired": True}],
    )
    edge_uuids = [f"{tag}-out", f"{tag}-in"]
    _seed_facts(store, tag, [
        _fact(f"{tag}-out", source=f"{tag}-s", target=f"{tag}-p"),
        _fact(f"{tag}-in", source=f"{tag}-p", target=f"{tag}-s"),
    ])
    _native_datetimes(store, tag)
    try:
        assert _fetch(store, [f"{tag}-s"]) == []
        # Matching the retired subject as either endpoint yields no fact.
        assert _fetch(store, [f"{tag}-p"]) == []
        assert MemoryGraphAdapter(neo4j=store).fetch_profile_facts_by_uuid(
            edge_uuids=edge_uuids, namespace=_NS
        ) == []
    finally:
        _cleanup(store, tag)


@pytest.mark.online
async def test_namespace_pending_and_textless_facts_are_excluded(store: Any) -> None:
    """Fails if a foreign-namespace, rederive-pending, or textless fact reaches a profile."""

    tag = f"test-profile-facts-filter-{uuidlib.uuid4()}"
    nodes = [
        {"uuid": f"{tag}-s", "name": "Subject", "namespace": _NS},
        {"uuid": f"{tag}-p", "name": "Peer", "namespace": _NS},
        {"uuid": f"{tag}-foreign", "name": "Foreign", "namespace": _OTHER_NS},
    ]
    _create_nodes(store, tag, nodes)
    _seed_facts(store, tag, [
        _fact(f"{tag}-ok", source=f"{tag}-s", target=f"{tag}-p"),
        # A fact edge in another namespace is invisible even with a same-silo source.
        _fact(f"{tag}-foreign", source=f"{tag}-s", target=f"{tag}-p", namespace=_OTHER_NS),
        # A rederive-pending edge is withheld until the re-derive job rewrites it.
        _fact(f"{tag}-pending", source=f"{tag}-s", target=f"{tag}-p", rederive_pending=True),
        # A missing fact text fails the "fact text is present" predicate.
        _fact(f"{tag}-textless", source=f"{tag}-s", target=f"{tag}-p", fact=None),
    ])
    _native_datetimes(store, tag)
    try:
        assert _uuids(_fetch(store, [f"{tag}-s"])) == [f"{tag}-ok"]
        assert _uuids(_fetch(store, [f"{tag}-p"])) == [f"{tag}-ok"]
    finally:
        _cleanup(store, tag)


@pytest.mark.online
async def test_ordering_follows_profile_fact_order_and_limit_applies_after_retirement(
    store: Any,
) -> None:
    """Fails if rows are not live-first (created_at DESC, uuid) or the limit counts retired rows."""

    tag = f"test-profile-facts-order-{uuidlib.uuid4()}"
    nodes = [
        {"uuid": f"{tag}-s", "name": "Subject", "namespace": _NS},
        {"uuid": f"{tag}-p", "name": "Peer", "namespace": _NS},
    ]
    _create_nodes(store, tag, nodes)
    # Live rows sort newest first; the two ended rows come after every live row.
    live = [
        _fact(f"{tag}-live-a", source=f"{tag}-s", target=f"{tag}-p",
              created_at="2026-03-01T00:00:00.000001Z"),
        _fact(f"{tag}-live-b", source=f"{tag}-s", target=f"{tag}-p",
              created_at="2026-03-02T00:00:00.000001Z"),
        _fact(f"{tag}-live-c", source=f"{tag}-s", target=f"{tag}-p",
              created_at="2026-03-03T00:00:00.000001Z"),
    ]
    ended = [
        _fact(f"{tag}-ended-a", source=f"{tag}-s", target=f"{tag}-p",
              created_at="2026-02-01T00:00:00.000001Z",
              invalid_at="2026-04-01T00:00:00.000001Z"),
        _fact(f"{tag}-ended-b", source=f"{tag}-s", target=f"{tag}-p",
              created_at="2026-02-05T00:00:00.000001Z",
              expired_at="2026-04-05T00:00:00.000001Z"),
    ]
    _seed_facts(store, tag, live + ended)
    _native_datetimes(store, tag)
    try:
        assert _uuids(_fetch(store, [f"{tag}-s"])) == [
            f"{tag}-live-c", f"{tag}-live-b", f"{tag}-live-a",
            f"{tag}-ended-b", f"{tag}-ended-a",
        ]
        # The limit is taken AFTER the retired filter, so the 3 newest live rows survive.
        assert _uuids(_fetch(store, [f"{tag}-s"], limit=3)) == [
            f"{tag}-live-c", f"{tag}-live-b", f"{tag}-live-a",
        ]
    finally:
        _cleanup(store, tag)


@pytest.mark.online
async def test_retired_rows_sorting_ahead_of_live_ones_do_not_consume_the_limit(
    store: Any,
) -> None:
    """Fails if retired rows are filtered after the limit, letting them crowd out live rows."""

    tag = f"test-profile-facts-limit-{uuidlib.uuid4()}"
    nodes = [
        {"uuid": f"{tag}-s", "name": "Subject", "namespace": _NS},
        {"uuid": f"{tag}-p", "name": "Peer", "namespace": _NS},
        {"uuid": f"{tag}-dead", "name": "Stored Retired Peer", "namespace": _NS,
         "memory_retired": True},
    ]
    _create_nodes(store, tag, nodes)
    # Three retired-target rows sort ahead of the two live ones (newer created_at).
    retired_rows = [
        _fact(f"{tag}-r{i}", source=f"{tag}-s", target=f"{tag}-dead",
              created_at=f"2026-05-0{i}T00:00:00.000001Z")
        for i in (1, 2, 3)
    ]
    live_rows = [
        _fact(f"{tag}-l{i}", source=f"{tag}-s", target=f"{tag}-p",
              created_at=f"2026-04-0{i}T00:00:00.000001Z")
        for i in (1, 2)
    ]
    _seed_facts(store, tag, retired_rows + live_rows)
    _native_datetimes(store, tag)
    try:
        assert _uuids(_fetch(store, [f"{tag}-s"], limit=2)) == [
            f"{tag}-l2", f"{tag}-l1",
        ]
    finally:
        _cleanup(store, tag)


@pytest.mark.online
async def test_hub_endpoint_with_many_mentions_returns_all_its_facts(store: Any) -> None:
    """Fails if a heavily-mentioned endpoint's facts are dropped, capped, or slow to read."""

    tag = f"test-profile-facts-hub-{uuidlib.uuid4()}"
    nodes = [
        {"uuid": f"{tag}-s", "name": "Subject", "namespace": _NS},
        {"uuid": f"{tag}-hub", "name": "Hub", "namespace": _NS},
    ]
    _create_nodes(store, tag, nodes)
    mentions = [
        {"uuid": f"{tag}-ep-{i}", "created_at": f"2026-01-01T00:00:00.{i:06d}Z",
         "memory_retired": False}
        for i in range(2_000)
    ]
    _seed_mentions(store, tag, f"{tag}-hub", mentions)
    facts = [
        _fact(f"{tag}-fact-{i}", source=f"{tag}-s", target=f"{tag}-hub",
              created_at=f"2026-06-01T00:00:00.{i:06d}Z")
        for i in range(50)
    ]
    _seed_facts(store, tag, facts)
    _native_datetimes(store, tag)
    try:
        rows = _fetch(store, [f"{tag}-s"], limit=100)
        assert len(rows) == 50
        assert sorted(_uuids(rows)) == sorted(f"{tag}-fact-{i}" for i in range(50))
    finally:
        _cleanup(store, tag)
