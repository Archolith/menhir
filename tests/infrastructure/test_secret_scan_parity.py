"""The credential scan pages every scanned label, skips erased nodes, and stays scoped (both engines)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.services.secret_scan import scan_namespace

AWS = "AKIAIOSFODNN7EXAMPLE"


@pytest.fixture(params=["neo4j", "falkor"])
def scan_repo(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(tmp_path / "secret-scan.rdb")
        try:
            yield repo
        finally:
            repo.close()


@pytest.mark.online
def test_scan_covers_every_label_skips_erased_and_foreign(scan_repo) -> None:
    ns = f"scan-{uuid4().hex[:8]}"
    ids = {name: uuid4().hex for name in (
        "turn", "marked_turn", "live", "erased", "marked", "foreign", "art", "assertion",
        "marked_assertion", "owner", "evidence", "edge", "other_end", "foreign_edge",
        "owner2", "shared_evidence",
    )}
    secret = f"key {AWS}"
    scan_repo.execute(
        """
        CREATE (:TurnEvidence {turn_id: $turn, namespace: $ns, text: $s})
        CREATE (:TurnEvidence {turn_id: $marked_turn, namespace: $ns, text: $s})
        CREATE (:ErasureMarker {subject_uuid: $marked_turn})
        CREATE (:Entity {uuid: $live, namespace: $ns, name: 'live', content: $s})
        CREATE (:Entity {uuid: $erased, namespace: $ns, name: 'gone', content: $s,
                         erased_at: '2026-01-01T00:00:00'})
        CREATE (:Entity {uuid: $marked, namespace: $ns, name: 'marked', content: $s})
        CREATE (:ErasureMarker {subject_uuid: $marked})
        CREATE (:Entity {uuid: $foreign, namespace: 'other-ns', name: 'f', content: $s})
        CREATE (:WorkArtifact {artifact_uuid: $art, namespace: $ns, name: 'a', body: $s})
        CREATE (:TypedAssertion {assertion_id: $assertion, assertion_key: $assertion,
                                 namespace: $ns, stated_span: $s})
        CREATE (:TypedAssertion {assertion_id: $marked_assertion, assertion_key: $marked_assertion,
                                 namespace: $ns, stated_span: $s})
        CREATE (:ErasureMarker {subject_uuid: $marked_assertion})
        CREATE (o:Entity {uuid: $owner, namespace: $ns, name: 'owner', content: 'clean'})
        CREATE (o)-[:SUPPORTED_BY]->(:Evidence {uuid: $evidence, artifact_id: 'x', note: $s})
        CREATE (o2:Entity {uuid: $owner2, namespace: $ns, name: 'owner2', content: 'clean'})
        CREATE (se:Evidence {uuid: $shared_evidence, artifact_id: 'y', note: $s})
        CREATE (o)-[:SUPPORTED_BY]->(se)
        CREATE (o2)-[:SUPPORTED_BY]->(se)
        CREATE (a:Entity {uuid: $other_end, namespace: $ns, name: 'end', content: 'clean'})
        CREATE (o)-[:RELATES_TO {uuid: $edge, group_id: $ns, namespace: $ns, fact: $s}]->(a)
        CREATE (o)-[:RELATES_TO {uuid: $foreign_edge, group_id: 'other-ns', namespace: 'other-ns',
                                 fact: $s}]->(a)
        """,
        {**ids, "ns": ns, "s": secret},
    )
    try:
        backend = build_graph_backend(scan_repo)
        report = scan_namespace(backend, ns)
        # Six rows hold the secret (turn, live entity, work artifact, typed assertion, evidence
        # note, edge fact) plus an Evidence shared by two live owners, counted once; the clean
        # owner, second owner and edge-end entities are scanned too.
        assert (report.nodes_scanned, report.nodes_with_hits) == (10, 7)
        listed = [str(r["uuid"]) for r in backend.secret_scan_page(ns, after="", limit=50)]
        keys = set(listed)
        assert len(listed) == len(keys)  # the shared Evidence is one row, not one per owner
        assert keys == {
            ids[k] for k in ("turn", "live", "art", "assertion", "evidence", "edge", "owner", "other_end",
                "owner2", "shared_evidence")
        }
        # Paging by the merged key visits each row exactly once.
        seen: list[str] = []
        after = ""
        while page := backend.secret_scan_page(ns, after=after, limit=1):
            seen.extend(str(r["uuid"]) for r in page)
            after = str(page[-1]["cursor"])
        assert sorted(seen) == sorted(keys) and len(seen) == len(set(seen))
        # A caller passing no namespace is scoped to the default silo, never unscoped.
        assert not keys & {str(r["uuid"]) for r in backend.secret_scan_page(None, after="", limit=500)}
    finally:
        scan_repo.execute(
            "MATCH (n) WHERE n.namespace IN [$ns, 'other-ns'] OR n.subject_uuid IN $subjects "
            "OR n.uuid IN $evid DETACH DELETE n",
            {"ns": ns, "subjects": [ids["marked"], ids["marked_turn"], ids["marked_assertion"]],
             "evid": [ids["evidence"], ids["shared_evidence"]]},
        )


@pytest.mark.online
def test_scan_handles_duplicate_keys_straddling_page_boundary(
    scan_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.services import secret_scan

    ns = f"scan-tie-{uuid4().hex[:8]}"
    tied_key = f"dup-{uuid4().hex[:8]}"
    owner_id = f"aaa-{uuid4().hex[:8]}"
    tail_id = f"zzz-{uuid4().hex[:8]}"
    secret = f"key {AWS}"
    scan_repo.execute(
        """
        CREATE (o:Entity {uuid: $owner, namespace: $ns, name: 'owner', content: 'clean'})
        CREATE (:Entity {uuid: $tied, namespace: $ns, name: 'ent1', content: $s})
        CREATE (:WorkArtifact {artifact_uuid: $tied, namespace: $ns, name: 'art1', body: $s})
        CREATE (o)-[:SUPPORTED_BY]->(:Evidence {uuid: $tied, artifact_id: 'x', note: $s})
        CREATE (t:Entity {uuid: $tail, namespace: $ns, name: 'tail', content: 'clean'})
        CREATE (o)-[:RELATES_TO {uuid: $tied, group_id: $ns, namespace: $ns, fact: $s}]->(t)
        """,
        {"ns": ns, "tied": tied_key, "owner": owner_id, "tail": tail_id, "s": secret},
    )
    try:
        backend = build_graph_backend(scan_repo)
        # 6 eligible records total: owner, 4 tied records (Entity, WorkArtifact, Evidence,
        # RELATES_TO) all sharing `tied_key`, and tail. With BATCH=2, the tied records
        # straddle multiple page boundaries.
        monkeypatch.setattr(secret_scan, "BATCH", 2)
        report = scan_namespace(backend, ns)
        assert (report.nodes_scanned, report.nodes_with_hits) == (6, 4)

        # Page size 1 must also visit every tied record exactly once.
        visited: list[str] = []
        after = ""
        while page := backend.secret_scan_page(ns, after=after, limit=1):
            visited.extend(str(r["cursor"]) for r in page)
            after = str(page[-1]["cursor"])
        assert len(visited) == 6 and len(set(visited)) == 6
    finally:
        scan_repo.execute(
            "MATCH (n) WHERE n.namespace = $ns OR n.uuid = $tied DETACH DELETE n",
            {"ns": ns, "tied": tied_key},
        )


@pytest.mark.online
def test_scan_covers_secret_in_evidence_kind_and_entity_type(scan_repo) -> None:
    ns = f"scan-kind-type-{uuid4().hex[:8]}"
    ids = {"owner": uuid4().hex, "evidence": uuid4().hex, "entity": uuid4().hex}
    secret = f"key {AWS}"
    scan_repo.execute(
        """
        CREATE (o:Entity {uuid: $owner, namespace: $ns, name: 'owner', content: 'clean'})
        CREATE (o)-[:SUPPORTED_BY]->(:Evidence {uuid: $evidence, artifact_id: 'x', kind: $s})
        CREATE (:Entity {uuid: $entity, namespace: $ns, name: 'typed', content: 'clean', type: $s})
        """,
        {**ids, "ns": ns, "s": secret},
    )
    try:
        backend = build_graph_backend(scan_repo)
        report = scan_namespace(backend, ns)
        # The clean owner is scanned too; the Evidence and Entity rows hold the secret in kind
        # and type only.
        assert (report.nodes_scanned, report.nodes_with_hits) == (3, 2)
        matches = {m["memory_type"]: m["nodes"] for m in report.to_dict()["matches"]}
        assert matches == {"Evidence": 1, "Entity": 1}
        assert AWS not in str(report.to_dict())
    finally:
        scan_repo.execute(
            "MATCH (n) WHERE n.namespace = $ns OR n.uuid = $evidence DETACH DELETE n",
            {"ns": ns, "evidence": ids["evidence"]},
        )
