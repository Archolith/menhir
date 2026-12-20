"""Identity-evidence reads on BOTH graph engines, through the production backend op.

``GraphBackend.fetch_identity_evidence`` returns the raw surface strings of a node's NEWEST
``edge_limit`` MENTIONS edges, for the identity-match candidate scorer. The LIMIT applies to the
(newest-first) edges BEFORE the ``UNWIND`` of ``m.surfaces``, so a node with many mentions never
expands more than ``edge_limit`` edges' worth of surfaces. Retired and out-of-tenant edges are
filtered exactly as ``fetch_profile_mentions``.

These tests build the same graph on Neo4j and FalkorDBLite and assert the exact surfaces each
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

    repo = FalkorLiteRepository(tmp_path / "identity-evidence.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _surface(name: str, role: str | None = None, kind: str = "person") -> str:
    payload: dict[str, str] = {"k": kind, "s": name}
    if role is not None:
        payload["r"] = role
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _evidence(store: Any, node_uuid: str, namespace: str = "default", edge_limit: int = 200):
    return build_graph_backend(store).fetch_identity_evidence(
        node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit
    )


@pytest.fixture
def evidence_graph(store: Any) -> Iterator[dict[str, str]]:
    """One entity mentioned by three episodes (newest carries the newest surface) in two namespaces."""

    tag = f"test-identity-evidence-{uuidlib.uuid4()}"
    ids = {
        "e": f"{tag}-e", "other_e": f"{tag}-other-e",
        "ep1": f"{tag}-ep1", "ep2": f"{tag}-ep2", "ep3": f"{tag}-ep3",
        "ep_retired": f"{tag}-ep-retired", "ep_other": f"{tag}-ep-other",
    }
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Hank Person', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (oe:Entity {uuid:$other_e, name:'Hank Person', test_tag:$t, namespace:'other-ns',
                           group_id:'other-ns', freshness:'ACTIVE', scope:'PERSISTENT'})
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
            "s1": [_surface("Hank")],
            "s2": [_surface("Hank Person"), _surface("my brother", role="brother")],
            "s3": [_surface("Hank P.")],
            "s_retired": [_surface("Retired Alias")],
            "s_other": [_surface("Hank Other")],
        },
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_returns_all_live_edges_surfaces(store: Any, evidence_graph: dict[str, str]) -> None:
    """Fails if a live edge's surfaces are missing or a retired/other-namespace surface leaks in."""

    surfaces = _evidence(store, evidence_graph["e"], edge_limit=200)
    assert sorted(surfaces) == sorted([
        _surface("Hank"),
        _surface("Hank Person"),
        _surface("my brother", role="brother"),
        _surface("Hank P."),
    ])
    assert _surface("Retired Alias") not in surfaces


@pytest.mark.online
def test_namespace_isolation(store: Any, evidence_graph: dict[str, str]) -> None:
    """Fails if another namespace's surfaces leak into the default read."""

    assert _evidence(store, evidence_graph["e"], namespace="other-ns") == []
    assert _evidence(store, evidence_graph["other_e"], namespace="other-ns") == [
        _surface("Hank Other")
    ]


@pytest.mark.online
def test_edge_limit_applies_before_unwind(store: Any, evidence_graph: dict[str, str]) -> None:
    """Fails if LIMIT is applied to surfaces rather than to the newest-first edges."""

    # The newest edge (ep3, T3) alone: LIMIT 1 keeps only its surface.
    surfaces = _evidence(store, evidence_graph["e"], edge_limit=1)
    assert surfaces == [_surface("Hank P.")]


@pytest.mark.online
def test_public_repository_method_delegates(store: Any, evidence_graph: dict[str, str]) -> None:
    """Fails if the public entry points (repository, adapter) diverge from the backend op."""

    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    expected = _evidence(store, evidence_graph["e"])
    repo = MemoryQueryRepository(store)
    assert repo.fetch_identity_evidence(
        node_uuid=evidence_graph["e"], namespace="default"
    ) == expected
    adapter = MemoryGraphAdapter(neo4j=store)
    assert adapter.fetch_identity_evidence(
        node_uuid=evidence_graph["e"], namespace="default"
    ) == expected


@pytest.mark.online
def test_scale_10000_edges_is_bounded_and_fast(store: Any) -> None:
    """Fails if a 10,000-mention node expands past ``edge_limit`` edges or reads slowly."""

    tag = f"test-identity-evidence-scale-{uuidlib.uuid4()}"
    node = f"{tag}-e"
    store.execute(
        """
        CREATE (e:Entity {uuid:$e, name:'Many Mentions', test_tag:$t, namespace:'default',
                          group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        """,
        params={"e": node, "t": tag},
    )
    # Batched UNWIND seed: 10,000 episodes, each MENTIONSing the node, newest last.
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
    surfaces = _evidence(store, node, edge_limit=200)
    elapsed = time.perf_counter() - started
    try:
        # At most 200 edges' worth of surfaces (one surface each here).
        assert len(surfaces) == 200
        assert _surface("Name 9999") in surfaces
        assert elapsed < 1.0, f"bounded evidence read took {elapsed:.3f}s"
    finally:
        _cleanup(store, tag)
