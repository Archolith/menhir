"""E4 unit 4c: relationship-filtered pattern lists in ``linked_twin_artifact``.

FalkorDB 6.4 drops a pattern comprehension whose filter reads the relationship when another
pattern list follows it in the same projection. ``linked_twin_artifact`` projects three lists:
the unfiltered MENTIONS edge uuids, the unfiltered MENTIONS entities, and the RELATES_TO edges
filtered on ``r.episodes``. This seeds data for all three and asserts the exact artifact on
Neo4j and FalkorDBLite.
"""

from __future__ import annotations

import uuid

import pytest

from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository

pytestmark = [pytest.mark.online]


@pytest.fixture
def graph(request, tmp_path):
    if getattr(request, "param", "falkor") == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "episode-claim.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_linked_twin_artifact_keeps_the_relationship_filtered_list(graph) -> None:
    tag = f"e4c-{uuid.uuid4().hex[:10]}"
    ns = f"{tag}-ns"
    q, twin = f"{tag}-q", f"{tag}-twin"
    alice, acme = f"{tag}-alice", f"{tag}-acme"
    mention, edge = f"{tag}-mention", f"{tag}-relates"
    other_edge, other_twin = f"{tag}-other-edge", f"{tag}-other-twin"
    graph.execute(
        """
        CREATE (q:Episodic {uuid: $q, namespace: $ns, name: $q,
                            resolved_episode_uuid: $twin,
                            resolved_policy_empty_reason: 'claimless_question',
                            resolved_self_bound: true})
        CREATE (g:Episodic {uuid: $twin, namespace: $ns, group_id: $ns})
        CREATE (a:Entity {uuid: $alice, namespace: $ns, name: 'Alice', content: 'Alice content'})
        CREATE (b:Entity {uuid: $acme, namespace: $ns, name: 'Acme', content: 'Acme content'})
        CREATE (g)-[:MENTIONS {uuid: $mention}]->(a)
        CREATE (a)-[:RELATES_TO {uuid: $edge, name: 'WORKS_AT',
                                 fact: 'Alice works at Acme', fact_source: 'extraction',
                                 episodes: [$twin]}]->(b)
        CREATE (b)-[:RELATES_TO {uuid: $other_edge, name: 'OWNS',
                                 fact: 'Acme owns Alice', fact_source: 'extraction',
                                 episodes: [$other_twin]}]->(a)
        """,
        params={
            "q": q,
            "twin": twin,
            "ns": ns,
            "alice": alice,
            "acme": acme,
            "mention": mention,
            "edge": edge,
            "other_edge": other_edge,
            "other_twin": other_twin,
        },
    )
    repo = EpisodeLifecycleRepository()
    repo.neo4j = graph
    assert repo.linked_twin_artifact(q) == {
        "resolved_episode_uuid": twin,
        "entity_uuids": [alice],
        "edge_uuids": [edge],
        "episodic_edge_uuids": [mention],
        "namespace": ns,
        "fence_namespace_key": ns,
        "extraction_outcome": None,
        "policy_empty_reason": "claimless_question",
        "self_bound": True,
        "completed": True,
        "entity_details": {
            alice: {"uuid": alice, "name": "Alice", "content": "Alice content"},
        },
        "edge_details": {
            edge: {
                "uuid": edge,
                "name": "WORKS_AT",
                "fact": "Alice works at Acme",
                "fact_source": "extraction",
                "source_node_uuid": alice,
                "target_node_uuid": acme,
            },
        },
    }
