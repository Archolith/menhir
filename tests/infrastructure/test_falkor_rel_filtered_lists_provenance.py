"""FalkorDBLite: relationship-filtered pattern lists in candidate provenance (E4 unit 4a).

A pattern comprehension whose filter reads the relationship (`WHERE type(about_rel) = $about_type`)
came back empty once another pattern list followed it in the same projection. Every list of the
projection is populated here so the returned row proves each one still reads its own pattern.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_backend import FalkorBackend

pytestmark = [pytest.mark.online]


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[FalkorLiteRepository]:
    pytest.importorskip("redislite.falkordb_client")
    opened = FalkorLiteRepository(tmp_path / "rel-filtered-lists.rdb")
    try:
        yield opened
    finally:
        opened.close()


def test_every_projection_list_reads_its_own_pattern(repo: FalkorLiteRepository) -> None:
    ns = f"ns-rel-{uuid4().hex[:8]}"
    entity, quiet = f"ent-{uuid4().hex}", f"qui-{uuid4().hex}"
    peer, episode, evidence, anchor = (f"x-{uuid4().hex}" for _ in range(4))
    artifact, replacement, fact, ended_fact = (f"x-{uuid4().hex}" for _ in range(4))
    start, end = "2026-06-05T14:00:00+00:00", "2026-06-06T14:00:00+00:00"

    repo.execute(
        """
        CREATE (a:Entity {uuid: $entity, name: 'Router', summary: 'edge router',
                          is_artifact: true, artifact_id: $entity,
                          namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                          freshness: 'ACTIVE'})
        CREATE (b:Entity {uuid: $peer, name: 'Gateway', namespace: $ns, group_id: $ns,
                          scope: 'PERSISTENT', freshness: 'ACTIVE'})
        CREATE (e:Episodic {uuid: $episode, content: 'chat', source: 'chat', namespace: $ns,
                            group_id: $ns, scope: 'SESSION', processing_state: 'READY'})
        CREATE (st:Entity {uuid: $anchor, name: 'router.py', structure_role: 'file',
                           structure_project: 'net', structure_path: 'src/router.py'})
        CREATE (ev:Evidence {uuid: $evidence, artifact_id: $entity, kind: 'doc',
                             ref: 'docs/net.md'})
        CREATE (wa:WorkArtifact {artifact_uuid: $artifact, namespace: $ns, status: 'superseded',
                                 artifact_type: 'spec'})
        CREATE (rep:WorkArtifact {artifact_uuid: $replacement, namespace: $ns, status: 'active',
                                  artifact_type: 'spec'})
        CREATE (q:Entity {uuid: $quiet, name: 'Quiet', namespace: $ns, group_id: $ns,
                          scope: 'PERSISTENT', freshness: 'ACTIVE'})
        CREATE (e)-[:MENTIONS]->(a)
        CREATE (a)-[:SUPPORTED_BY]->(ev)
        CREATE (a)-[:ANCHORED_TO]->(st)
        CREATE (wa)-[:ABOUT]->(a)
        CREATE (rep)-[:SUPERSEDES]->(wa)
        CREATE (a)-[:RELATES_TO {uuid: $fact, fact: 'Router forwards to Gateway',
                                 namespace: $ns, group_id: $ns,
                                 valid_at: $start, created_at: $start}]->(b)
        CREATE (q)-[:RELATES_TO {uuid: $ended_fact, fact: 'Quiet was linked to Router',
                                 namespace: $ns, group_id: $ns, valid_at: $start,
                                 invalid_at: $end, created_at: $start}]->(b)
        """,
        {
            "ns": ns,
            "entity": entity,
            "quiet": quiet,
            "peer": peer,
            "episode": episode,
            "evidence": evidence,
            "anchor": anchor,
            "artifact": artifact,
            "replacement": replacement,
            "fact": fact,
            "ended_fact": ended_fact,
            "start": start,
            "end": end,
        },
    )

    rows = FalkorBackend(repo).fetch_candidate_provenance([entity, quiet], namespace=ns)

    assert sorted(rows, key=lambda row: str(row["uuid"])) == [
        {
            "uuid": entity,
            "evidence_node_kinds": ["doc"],
            "anchor_projects": ["net"],
            "anchor_paths": ["src/router.py"],
            "episode_sources": ["chat"],
            "work_artifacts": [
                {"status": "superseded", "artifact_type": "spec", "superseded_by": replacement}
            ],
            "fact_temporal": {
                "total": 1, "active": 1, "expired": 0, "ends_later": [],
                "valid_ats": [start], "invalid_ats": [],
                "all_valid_ats": [], "all_invalid_ats": [],
            },
        },
        {
            "uuid": quiet,
            "evidence_node_kinds": [],
            "anchor_projects": [],
            "anchor_paths": [],
            "episode_sources": [],
            "work_artifacts": [],
            "fact_temporal": {
                "total": 1, "active": 1, "expired": 0, "ends_later": [],
                "valid_ats": [start], "invalid_ats": [end],
                "all_valid_ats": [], "all_invalid_ats": [],
            },
        },
    ]
