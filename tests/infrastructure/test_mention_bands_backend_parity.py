"""Mention bands + grouped names on BOTH graph engines, through the production backend op.

``GraphBackend.fetch_mention_bands`` returns the raw surface strings of a node's NEWEST
``edge_limit`` MENTIONS edges, grouped per episode (newest first), plus the existence of the
``p`` proposal uuids found on those surfaces. The LIMIT applies to the (newest-first) edges
BEFORE the ``UNWIND`` of ``m.surfaces``, so a node with many mentions never expands more than
``edge_limit`` edges' worth of surfaces. Retired and out-of-tenant edges are filtered exactly
as ``fetch_profile_mentions``.

The profile read (``run_entity_profile``) groups those per-(episode, surface) rows by the
parsed ``s`` name in Python, so one name whose surfaces differ per episode is one name, not a
row per episode. A node with more than the newest-500 row cap reports ``names_sampled: true``
with the exact ``mention_count`` still coming from the totals query.

These tests build the same graph on Neo4j and FalkorDBLite and assert the exact rows each
engine returns, then seed 10,000 MENTIONS edges and assert the newest edge's surface is present
while the read stays bounded and fast. All names are invented.
"""

from __future__ import annotations

import json
import time
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.entity_profile_service import run_entity_profile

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

    repo = FalkorLiteRepository(tmp_path / "mention-bands.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _surface(name: str, band: str | None = None, proposed: str | None = None,
             kind: str = "person") -> str:
    payload: dict[str, Any] = {"k": kind, "s": name}
    if band is not None:
        payload["b"] = band
    if proposed is not None:
        payload["p"] = proposed
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _bands(store: Any, node_uuid: str, namespace: str = "default", edge_limit: int = 500):
    return build_graph_backend(store).fetch_mention_bands(
        node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit
    )


@pytest.fixture
def bands_graph(store: Any) -> Iterator[dict[str, str]]:
    """One entity mentioned by three episodes (newest carries the newest surface) in two namespaces."""

    tag = f"test-mention-bands-{uuidlib.uuid4()}"
    ids = {
        "e": f"{tag}-e", "other_e": f"{tag}-other-e", "proposal": f"{tag}-proposal",
        "ep1": f"{tag}-ep1", "ep2": f"{tag}-ep2", "ep3": f"{tag}-ep3",
        "ep_retired": f"{tag}-ep-retired", "ep_other": f"{tag}-ep-other",
    }
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Hank Person', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (oe:Entity {uuid:$other_e, name:'Hank Person', test_tag:$t, namespace:'other-ns',
                           group_id:'other-ns', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (proposal:Entity {uuid:$proposal, name:'Proposed Peer', test_tag:$t,
                                 namespace:'default', group_id:'default', freshness:'ACTIVE',
                                 scope:'PERSISTENT'})
        CREATE (ep1:Episodic {uuid:$ep1, name:'first', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (ep2:Episodic {uuid:$ep2, name:'second', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t2, created_at:$t2})
        CREATE (ep3:Episodic {uuid:$ep3, name:'third', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t3, created_at:$t3})
        CREATE (epr:Episodic {uuid:$ep_retired, name:'retired', test_tag:$t, group_id:'default',
                              namespace:'default', valid_at:$t3, created_at:$t3,
                              memory_retired:true})
        CREATE (epo:Episodic {uuid:$ep_other, name:'other ns', test_tag:$t, group_id:'other-ns',
                              namespace:'other-ns', valid_at:$t3, created_at:$t3})
        CREATE (ep1)-[:MENTIONS {surfaces:$s1}]->(e)
        CREATE (ep2)-[:MENTIONS {surfaces:$s2}]->(e)
        CREATE (ep3)-[:MENTIONS {surfaces:$s3}]->(e)
        CREATE (epr)-[:MENTIONS {surfaces:$s_retired}]->(e)
        CREATE (epo)-[:MENTIONS {surfaces:$s_other}]->(oe)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2, "t3": _T3,
            "s1": [_surface("Hank", band="high")],
            "s2": [_surface("Hank Person", band="medium"), _surface("my brother")],
            "s3": [_surface("Hank P.", band="low", proposed=ids["proposal"])],
            "s_retired": [_surface("Retired Alias", band="low")],
            "s_other": [_surface("Hank Other", band="low")],
        },
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_returns_per_episode_rows_newest_first(store: Any, bands_graph: dict[str, str]) -> None:
    """Fails if a live edge's surfaces are missing, unordered, or a retired/other-ns row leaks in."""

    result = _bands(store, bands_graph["e"], edge_limit=500)
    rows = result["mentions"]
    # Newest episode first (ep3 T3, ep2 T2, ep1 T1); one row per episode with its surfaces.
    assert [row["episode_uuid"] for row in rows] == [
        bands_graph["ep3"], bands_graph["ep2"], bands_graph["ep1"],
    ]
    assert rows[0]["surfaces"] == [_surface("Hank P.", band="low",
                                            proposed=bands_graph["proposal"])]
    assert rows[1]["surfaces"] == [_surface("Hank Person", band="medium"),
                                   _surface("my brother")]
    assert rows[2]["surfaces"] == [_surface("Hank", band="high")]
    # The retired edge's surface never appears.
    flat = [surface for row in rows for surface in row["surfaces"]]
    assert _surface("Retired Alias", band="low") not in flat


@pytest.mark.online
def test_namespace_isolation(store: Any, bands_graph: dict[str, str]) -> None:
    """Fails if another namespace's rows leak into the default read."""

    assert _bands(store, bands_graph["e"], namespace="other-ns")["mentions"] == []
    other = _bands(store, bands_graph["other_e"], namespace="other-ns")
    assert [row["episode_uuid"] for row in other["mentions"]] == [bands_graph["ep_other"]]


@pytest.mark.online
def test_edge_limit_applies_before_expansion(store: Any, bands_graph: dict[str, str]) -> None:
    """Fails if LIMIT is applied to surfaces rather than to the newest-first edges."""

    result = _bands(store, bands_graph["e"], edge_limit=1)
    assert [row["episode_uuid"] for row in result["mentions"]] == [bands_graph["ep3"]]
    assert result["sampled"] is True  # more edges existed than the cap


@pytest.mark.online
def test_proposed_uuid_existence_is_one_bounded_read(store: Any, bands_graph: dict[str, str]) -> None:
    """Fails if a still-existing ``p`` is missing, or the read drops it unnecessarily."""

    result = _bands(store, bands_graph["e"])
    assert result["existing_uuids"] == [bands_graph["proposal"]]


@pytest.mark.online
def test_public_repository_method_delegates(store: Any, bands_graph: dict[str, str]) -> None:
    """Fails if the public entry points (repository, adapter) diverge from the backend op."""

    expected = _bands(store, bands_graph["e"])
    assert MemoryQueryRepository(store).fetch_mention_bands(
        node_uuid=bands_graph["e"], namespace="default"
    ) == expected
    assert MemoryGraphAdapter(neo4j=store).fetch_mention_bands(
        node_uuid=bands_graph["e"], namespace="default"
    ) == expected


@pytest.mark.online
async def test_profile_groups_names_by_parsed_name(store: Any, bands_graph: dict[str, str]) -> None:
    """Fails if a name whose surfaces differ per episode splits into more than one row."""

    profile = await run_entity_profile(
        MemoryGraphAdapter(neo4j=store), subject=bands_graph["e"], namespace="default"
    )
    names = {n.name: n.count for n in profile.names}
    # "Hank" appeared in ep1 only; "Hank Person" in ep2; "Hank P." in ep3 -> one count each.
    assert names["Hank"] == 1 and names["Hank Person"] == 1 and names["Hank P."] == 1
    assert profile.mention_count == 3
    assert profile.identity is not None
    assert (profile.identity.high, profile.identity.medium, profile.identity.low) == (1, 1, 1)
    assert profile.identity.proposed_merges == (bands_graph["proposal"],)


@pytest.mark.online
def test_scale_10000_edges_is_bounded_and_fast(store: Any) -> None:
    """Fails if a 10,000-mention node expands past the cap or reads slowly."""

    tag = f"test-mention-bands-scale-{uuidlib.uuid4()}"
    node = f"{tag}-e"
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Many Mentions', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        """,
        params={"e": node, "t": tag},
    )
    batch = 1000
    for start in range(0, 10_000, batch):
        rows = [
            {
                "ep": f"{tag}-ep-{i}",
                "surf": [_surface(f"Name {i}")],
                "valid_at": f"2026-01-01T00:00:00.{i:06d}Z",
            }
            for i in range(start, start + batch)
        ]
        store.execute(
            """
            MATCH (e:Entity {uuid:$e})
            UNWIND $rows AS row
            CREATE (ep:Episodic {uuid: row.ep, test_tag: $t, group_id: 'default',
                                 namespace: 'default', created_at: row.ep,
                                 valid_at: row.valid_at})
            CREATE (ep)-[:MENTIONS {surfaces: row.surf}]->(e)
            """,
            params={"rows": rows, "t": tag, "e": node},
        )
    started = time.perf_counter()
    result = _bands(store, node, edge_limit=500)
    elapsed = time.perf_counter() - started
    try:
        assert len(result["mentions"]) == 500
        assert result["sampled"] is True
        assert _surface("Name 9999") in result["mentions"][0]["surfaces"]
        assert elapsed < 2.0, f"bounded bands read took {elapsed:.3f}s"
    finally:
        _cleanup(store, tag)


@pytest.mark.online
async def test_profile_scale_reports_sampled_and_exact_total(store: Any) -> None:
    """Fails if a >500-row profile is not ``names_sampled`` or loses the exact ``mention_count``."""

    tag = f"test-profile-scale-{uuidlib.uuid4()}"
    node = f"{tag}-e"
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Many Mentions', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        """,
        params={"e": node, "t": tag},
    )
    batch = 1000
    for start in range(0, 10_000, batch):
        rows = [
            {
                "ep": f"{tag}-ep-{i}",
                "surf": [_surface(f"Name {i}")],
                "valid_at": f"2026-01-01T00:00:00.{i:06d}Z",
            }
            for i in range(start, start + batch)
        ]
        store.execute(
            """
            MATCH (e:Entity {uuid:$e})
            UNWIND $rows AS row
            CREATE (ep:Episodic {uuid: row.ep, test_tag: $t, group_id: 'default',
                                 namespace: 'default', created_at: row.ep,
                                 valid_at: row.valid_at})
            CREATE (ep)-[:MENTIONS {surfaces: row.surf}]->(e)
            """,
            params={"rows": rows, "t": tag, "e": node},
        )
    adapter = MemoryGraphAdapter(neo4j=store)
    # The first read also plans every query (seconds on a busy runner), so time the second one.
    await run_entity_profile(adapter, subject=node, namespace="default")
    started = time.perf_counter()
    profile = await run_entity_profile(
        adapter, subject=node, namespace="default"
    )
    elapsed = time.perf_counter() - started
    try:
        assert profile.names_sampled is True
        assert profile.mention_count == 10000  # exact total, from the totals query
        assert elapsed < 2.0, f"profile read took {elapsed:.3f}s"
    finally:
        _cleanup(store, tag)
