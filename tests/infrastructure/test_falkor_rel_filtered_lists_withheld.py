"""FalkorDBLite: relationship-filtered pattern lists in receipts (E4 unit 4b).

A pattern comprehension whose filter reads the relationship (`type(supported_by) = $supported_by_type`)
came back empty once another pattern list followed it in the same projection. Every list of the
projection is populated here so the returned row proves each one still reads its own pattern.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.withheld_memory import fetch_receipts_row

pytestmark = [pytest.mark.online]


@pytest.fixture
def graph(request, tmp_path: Path):
    uri = os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688")
    # Disposable instances only: loopback locally and on GitHub, the `neo4j` service container on
    # the Forgejo runner (job containers reach services by name, not localhost; one service per
    # xdist worker, so neo4j, neo4j2 and neo4j3).
    assert urlparse(uri).hostname in {"127.0.0.1", "localhost", "neo4j", "neo4j2", "neo4j3"}, uri
    if getattr(request, "param", "neo4j") == "falkor":
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo = FalkorLiteRepository(tmp_path / "rel-filtered-lists.rdb")
    else:
        repo = Neo4jRepository(
            uri=uri, database="neo4j", user="neo4j",
            password=os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        )
    try:
        yield repo
    finally:
        repo.close()


@pytest.mark.parametrize("graph", ["neo4j", "falkor"], indirect=True)
def test_every_receipt_projection_list_reads_its_own_pattern(graph) -> None:
    repo = graph
    ns = f"ns-rel-{uuid4().hex[:8]}"
    entity, evidence, anchor, episode, receipt = (f"x-{uuid4().hex}" for _ in range(5))
    created_at = "2026-06-05T14:00:00+00:00"
    try:
        repo.execute(
            """
            CREATE (n:Entity {uuid: $entity, name: 'Router', view_name: 'Router view',
                              view_kind: 'summary', namespace: $ns, group_id: $ns})
            CREATE (ev:Evidence {uuid: $evidence, kind: 'doc', ref: 'docs/net.md'})
            CREATE (st:Entity {uuid: $anchor, name: 'router.py', structure_role: 'file',
                               structure_project: 'net', structure_path: 'src/router.py'})
            CREATE (epi:Episodic {uuid: $episode, content: 'router chat', source: 'chat',
                                  created_at: $created_at, namespace: $ns, group_id: $ns})
            CREATE (rep:Episodic {uuid: $receipt, resolved_episode_uuid: $episode,
                                  namespace: $ns, group_id: $ns})
            CREATE (n)-[:SUPPORTED_BY]->(ev)
            CREATE (n)-[:ANCHORED_TO]->(st)
            CREATE (epi)-[:MENTIONS]->(n)
            """,
            {
                "ns": ns,
                "entity": entity,
                "evidence": evidence,
                "anchor": anchor,
                "episode": episode,
                "receipt": receipt,
                "created_at": created_at,
            },
        )

        assert fetch_receipts_row(repo, entity, ns) == {
            "uuid": entity,
            "name": "Router view",
            "view_kind": "summary",
            "evidence": [{"kind": "doc", "ref": "docs/net.md"}],
            "anchor_paths": ["src/router.py"],
            "withheld": None,
            "episodes": [
                {
                    "uuid": episode,
                    "source": "chat",
                    "content": "router chat",
                    "created_at": created_at,
                    "episode_id": receipt,
                }
            ],
        }
    finally:
        repo.execute(
            "MATCH (x) WHERE x.uuid IN $uuids DETACH DELETE x",
            {"uuids": [entity, evidence, anchor, episode, receipt]},
        )
