"""Online counterexamples for ``erase_namespace_for_rebuild`` (#469 in-place re-extraction).

The graph is seeded with plain Cypher in the shape Graphiti writes; no LLM runs. Each test uses
its own group_id. Refusal tests compare a full dump of the database before and after.
"""

from __future__ import annotations

import uuid as uuidlib
from typing import Any

import pytest

from menhir.infrastructure.namespace_rebuild_erase import (
    EraseRefused,
    erase_namespace_for_rebuild,
)

pytestmark = [pytest.mark.online]


@pytest.fixture
def g() -> str:
    return f"rxd-{uuidlib.uuid4().hex[:8]}"


def _pair(
    repo: Any, g: str, n: str = "1", *, seq: int = 7, state: str = "READY"
) -> tuple[str, str]:
    """Queue node plus its linked twin, each pair with its own publish seq. Returns (q, twin)."""
    q, t = f"{g}-q{n}", f"{g}-t{n}"
    repo.execute(
        "CREATE (:Episodic {uuid: $q, group_id: $g, processing_state: $state, "
        "resolved_episode_uuid: $t, content: 'queue text'}) "
        "CREATE (:Episodic {uuid: $t, group_id: $g, menhir_memory_uuid: $q, "
        "ingest_graphiti_publish_seq: $seq, content: 'twin text'})",
        params={"q": q, "t": t, "g": g, "state": state, "seq": seq},
    )
    return q, t


def _entity(repo: Any, g: str, name: str, mentioned_by: list[str]) -> str:
    u = f"{g}-ent-{name}"
    repo.execute(
        "CREATE (e:Entity {uuid: $u, name: $name, group_id: $g, summary: $summary}) "
        "WITH e UNWIND $twins AS tu MATCH (t:Episodic {uuid: tu}) "
        "CREATE (t)-[:MENTIONS {uuid: $u + '-' + tu, group_id: $g}]->(e)",
        params={
            "u": u,
            "name": name,
            "g": g,
            "summary": f"summary of {name}",
            "twins": mentioned_by,
        },
    )
    return u


def _edge(
    repo: Any, g: str, name: str, a: str, b: str, episodes: list[str], fact: str | None = None
) -> str:
    u = f"{g}-edge-{name}"
    repo.execute(
        "MATCH (a:Entity {uuid: $a}), (b:Entity {uuid: $b}) "
        "CREATE (a)-[:RELATES_TO {uuid: $u, name: 'REL', fact: $fact, episodes: $eps, "
        "group_id: $g}]->(b)",
        params={
            "a": a,
            "b": b,
            "u": u,
            "g": g,
            "eps": episodes,
            "fact": fact or f"fact {name}",
        },
    )
    return u


def _erase(repo: Any, g: str, pairs: list[tuple[str, str]], **kwargs: Any) -> Any:
    return erase_namespace_for_rebuild(repo, g, pairs, run_id="run-1", **kwargs)


def _dump(repo: Any) -> tuple[list[str], list[str]]:
    nodes = repo.execute(
        "MATCH (n) RETURN elementId(n) AS id, labels(n) AS l, properties(n) AS p")
    rels = repo.execute(
        "MATCH (a)-[r]->(b) RETURN elementId(r) AS id, elementId(a) AS a, elementId(b) AS b, "
        "type(r) AS t, properties(r) AS p")
    return (
        sorted(repr((r["id"], sorted(r["l"]), sorted(dict(r["p"]).items()))) for r in nodes),
        sorted(repr((r["id"], r["a"], r["b"], r["t"], sorted(dict(r["p"]).items()))) for r in rels),
    )


def _one(repo: Any, query: str, **params: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in repo.execute(query, params=params)]


def _exists(repo: Any, label: str, uuid: str) -> bool:
    return bool(_one(repo, f"MATCH (n:{label} {{uuid: $u}}) RETURN n.uuid AS u", u=uuid))


def _epoch(repo: Any, g: str) -> int | None:
    rows = _one(
        repo,
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $g}) RETURN f.erasure_epoch AS e",
        g=g,
    )
    return rows[0]["e"] if rows else None


def _props(repo: Any, label: str, uuid: str) -> dict[str, Any] | None:
    rows = _one(repo, f"MATCH (n:{label} {{uuid: $u}}) RETURN properties(n) AS p", u=uuid)
    return dict(rows[0]["p"]) if rows else None


def _snapshot(repo: Any, label: str, uuid: str) -> str | None:
    props = _props(repo, label, uuid)
    return None if props is None else repr(sorted(props.items()))


def test_erase_removes_planned_layer_and_resets_queue(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q1, t1 = _pair(repo, g, "1", seq=7)
    q2, t2 = _pair(repo, g, "2", seq=8)
    q3, t3 = _pair(repo, g, "3", seq=9)
    e_a = _entity(repo, g, "a", [t1])
    e_b = _entity(repo, g, "b", [t1, t2])
    e_c = _entity(repo, g, "c", [t3])
    e_d = _entity(repo, g, "d", [t3])
    dead_edge = _edge(repo, g, "dead", e_a, e_c, [t1, t3])
    repo.execute(
        "CREATE (:EdgeInvalidationConflict {uuid: $u, group_id: $g, kept_edge_uuid: $k})",
        params={"u": f"{g}-conflict", "g": g, "k": dead_edge},
    )
    repo.execute(
        "MATCH (n:Episodic {uuid: $q}) SET n.retry_after = datetime() + duration('PT1H')",
        params={"q": q1},
    )
    repo.execute(
        "MATCH (n:Episodic {uuid: $q}) SET n.ingest_graphiti_cov_outcome = 'old'",
        params={"q": q2},
    )
    repo.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key: $g, generation: 0, erasure_epoch: 3})",
        params={"g": g},
    )

    res = _erase(repo, g, [(q1, t1), (q2, t2), (q3, t3)])

    for uuid in (e_a, e_b, e_c, e_d):
        assert not _exists(repo, "Entity", uuid)
    assert not _one(repo, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r", u=dead_edge)
    assert not _exists(repo, "EdgeInvalidationConflict", f"{g}-conflict")
    for t in (t1, t2, t3):
        assert not _exists(repo, "Episodic", t)
    for q, t, seq in ((q1, t1, 7), (q2, t2, 8), (q3, t3, 9)):
        p = _props(repo, "Episodic", q)
        assert p["processing_state"] == "PENDING"
        assert p.get("resolved_episode_uuid") is None
        assert p["reextract_run_id"] == "run-1"
        assert p.get("retry_after") is None
        assert not [k for k in p if k.startswith("ingest_graphiti_")]
        assert list(p["reextracted_from"]) == [f"{t}:{seq}"]
        assert p["content"] == "queue text"
    assert _epoch(repo, g) == 4
    assert res.namespace_key == g
    assert res.queues_reset == 3
    assert res.twins_deleted == 3
    assert res.edges_deleted == 1
    assert res.edges_stripped == 1
    assert res.conflicts_deleted == 1
    assert res.entities_deleted == 4
    assert res.entities_kept == 0
    assert res.unknown == 0
    assert res.epoch == 4


def test_survivors_are_untouched(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    other_g = g + "-other"
    q, t = _pair(repo, g, "1", seq=7)
    e_keep = _entity(repo, g, "keep", [t])
    repo.execute(
        "MATCH (e:Entity {uuid: $e}) CREATE (:Episodic {uuid: $s, group_id: $g, "
        "processing_state: 'COMPLETED'})-[:MENTIONS {uuid: $m, group_id: $g}]->(e)",
        params={"e": e_keep, "s": f"{g}-solo-src", "g": g, "m": f"{g}-keep-mention"},
    )
    repo.execute(
        "CREATE (:Episodic {uuid: $u, group_id: $g, processing_state: 'READY'})",
        params={"u": f"{g}-solo", "g": g},
    )
    repo.execute(
        "MATCH (n:Episodic {uuid: $q}) CREATE (n)-[:ADMITTED_ON]->(:TurnEvidence {uuid: $t})",
        params={"q": q, "t": f"{g}-turn"},
    )
    repo.execute(
        "CREATE (:ErasureMarker {uuid: $u, subject_uuid: $s})",
        params={"u": f"{g}-marker", "s": f"{g}-unrelated"},
    )
    repo.execute(
        "CREATE (:Episodic {uuid: $u, group_id: $g2, processing_state: 'READY'}) "
        "CREATE (:Entity {uuid: $e, group_id: $g2, name: 'other'})",
        params={"u": f"{other_g}-ep", "e": f"{other_g}-ent", "g2": other_g},
    )

    survivors = [
        ("Episodic", f"{g}-solo"),
        ("Episodic", f"{g}-solo-src"),
        ("TurnEvidence", f"{g}-turn"),
        ("ErasureMarker", f"{g}-marker"),
        ("Episodic", f"{other_g}-ep"),
        ("Entity", f"{other_g}-ent"),
        ("Entity", e_keep),
    ]
    before = {(label, uuid): _snapshot(repo, label, uuid) for label, uuid in survivors}

    res = _erase(repo, g, [(q, t)])

    for label, uuid in survivors:
        assert _snapshot(repo, label, uuid) == before[(label, uuid)]
    assert _one(
        repo,
        "MATCH (:Episodic {uuid: $s})-[:MENTIONS]->(:Entity {uuid: $e}) RETURN 1 AS x",
        s=f"{g}-solo-src",
        e=e_keep,
    )
    assert not _one(
        repo, "MATCH (:Episodic {uuid: $t})-[r:MENTIONS]->() RETURN r", t=t)
    assert _one(
        repo,
        "MATCH (:Episodic {uuid: $q})-[:ADMITTED_ON]->(:TurnEvidence {uuid: $t}) RETURN 1 AS x",
        q=q,
        t=f"{g}-turn",
    )
    assert not _exists(repo, "Episodic", t)
    assert res.entities_deleted == 0


def test_queue_retention_source_does_not_keep_entities(test_neo4j_repo, g) -> None:
    """Enrichment records RETENTION_SOURCE on the queue node, which survives the erase. An entity
    held only by planned queues and twins goes; one an unplanned episode also holds stays, and
    the planned queue loses its edge to it either way (the rebuild records it again)."""
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1", seq=7)
    e_only = _entity(repo, g, "only", [t])
    e_shared = _entity(repo, g, "shared", [t])
    repo.execute(
        "MATCH (q:Episodic {uuid: $q}), (a:Entity {uuid: $a}), (b:Entity {uuid: $b}) "
        "CREATE (q)-[:RETENTION_SOURCE {direct: true}]->(a) "
        "CREATE (q)-[:RETENTION_SOURCE {direct: true}]->(b) "
        "CREATE (:Episodic {uuid: $o, group_id: $g, processing_state: 'READY'})"
        "-[:RETENTION_SOURCE {direct: true}]->(b)",
        params={"q": q, "a": e_only, "b": e_shared, "o": f"{g}-other-q", "g": g},
    )

    res = _erase(repo, g, [(q, t)])

    assert not _exists(repo, "Entity", e_only)
    assert _exists(repo, "Entity", e_shared)
    assert not _one(
        repo, "MATCH (:Episodic {uuid: $q})-[r:RETENTION_SOURCE]->() RETURN r", q=q)
    assert _one(
        repo,
        "MATCH (:Episodic {uuid: $o})-[:RETENTION_SOURCE]->(:Entity {uuid: $b}) RETURN 1 AS x",
        o=f"{g}-other-q",
        b=e_shared,
    )
    assert res.entities_deleted == 1


def test_reset_revokes_verbatim_skip(test_neo4j_repo, g) -> None:
    """A planned queue was extracted at capture; the rebuild must not verbatim-skip it."""
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1", seq=7)

    _erase(repo, g, [(q, t)])

    assert _props(repo, "Episodic", q)["verbatim_skip_revoked"] is True


def test_read_context_edge_to_queue_is_gone(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1", seq=7)
    repo.execute(
        "MATCH (t:Episodic {uuid: $t}), (q:Episodic {uuid: $q}) CREATE (t)-[:READ_CONTEXT]->(q)",
        params={"q": q, "t": t},
    )

    _erase(repo, g, [(q, t)])

    assert not _one(
        repo,
        "MATCH (:Episodic {uuid: $t})-[r:READ_CONTEXT]->(:Episodic {uuid: $q}) RETURN r",
        q=q,
        t=t,
    )
    assert _exists(repo, "Episodic", q)


def _refuse_unplanned(repo: Any, g: str, q: str, t: str) -> None:
    repo.execute(
        "CREATE (:Episodic {uuid: $u, group_id: $g, menhir_memory_uuid: $q, "
        "ingest_graphiti_publish_seq: 99})",
        params={"u": f"{g}-extra-twin", "g": g, "q": f"{g}-extra-q"},
    )


def _refuse_unplanned_legacy(repo: Any, g: str, q: str, t: str) -> None:
    """Legacy twin: queue owner present, publish_seq NULL (property absent)."""
    repo.execute(
        "CREATE (:Episodic {uuid: $u, group_id: $g, menhir_memory_uuid: $q})",
        params={"u": f"{g}-extra-legacy-twin", "g": g, "q": f"{g}-extra-q"},
    )


def _refuse_unplanned_seq_only(repo: Any, g: str, q: str, t: str) -> None:
    """Seq-only twin: publish_seq present, queue owner NULL (property absent)."""
    repo.execute(
        "CREATE (:Episodic {uuid: $u, group_id: $g, ingest_graphiti_publish_seq: 99})",
        params={"u": f"{g}-extra-seq-twin", "g": g},
    )


def _refuse_not_ready(repo: Any, g: str, q: str, t: str) -> None:
    repo.execute(
        "MATCH (n:Episodic {uuid: $q}) SET n.processing_state = 'PENDING'", params={"q": q})


def _refuse_twin_changed(repo: Any, g: str, q: str, t: str) -> None:
    repo.execute(
        "MATCH (n:Episodic {uuid: $q}) SET n.resolved_episode_uuid = 'elsewhere'",
        params={"q": q},
    )


def _refuse_assertion(repo: Any, g: str, q: str, t: str) -> None:
    repo.execute(
        "CREATE (:TypedAssertion {uuid: $u, episode_uuid: $t, group_id: $g})",
        params={"u": f"{g}-ta", "t": t, "g": g},
    )


def _refuse_erased(repo: Any, g: str, q: str, t: str) -> None:
    repo.execute(
        "MATCH (n:Episodic {uuid: $q}) SET n.erased_at = datetime()", params={"q": q})


def _refuse_marker(repo: Any, g: str, q: str, t: str) -> None:
    repo.execute("CREATE (:ErasureMarker {subject_uuid: $q})", params={"q": q})


def _refuse_erasing_ops(repo: Any, g: str, q: str, t: str) -> None:
    repo.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key: $g, generation: 0, erasure_epoch: 3, "
        "erasing_ops: ['op']})",
        params={"g": g},
    )


@pytest.mark.parametrize(
    ("seed", "reason"),
    [
        (_refuse_unplanned, "unplanned_twins:"),
        (_refuse_unplanned_legacy, "unplanned_twins:"),
        (_refuse_unplanned_seq_only, "unplanned_twins:"),
        (_refuse_not_ready, "not_ready:"),
        (_refuse_twin_changed, "twin_changed:"),
        (_refuse_assertion, "twin_anchored_assertions:"),
        (_refuse_erased, "erased:"),
        (_refuse_marker, "erasure_marker:"),
        (_refuse_erasing_ops, "erasing_ops"),
    ],
)
def test_refusal_writes_nothing(test_neo4j_repo, g, seed, reason) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1", seq=7)
    seed(repo, g, q, t)
    before = _dump(repo)

    with pytest.raises(EraseRefused) as info:
        _erase(repo, g, [(q, t)])

    if reason.endswith(":"):
        assert info.value.reason.startswith(reason)
    else:
        assert info.value.reason == reason
    assert _dump(repo) == before


def test_empty_plan_refused(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    before = _dump(repo)

    with pytest.raises(EraseRefused) as info:
        _erase(repo, g, [])

    assert info.value.reason == "empty_plan"
    assert _dump(repo) == before


def test_duplicate_queue_refused(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1", seq=7)
    _q2, t2 = _pair(repo, g, "2", seq=8)
    before = _dump(repo)

    with pytest.raises(EraseRefused) as info:
        _erase(repo, g, [(q, t), (q, t2)])

    assert info.value.reason == "duplicate_queue"
    assert _dump(repo) == before


def test_unknown_provenance_refused_then_allowed(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1", seq=7)
    e = _entity(repo, g, "e", [t])
    other = _entity(repo, g, "other", [])
    edge = _edge(repo, g, "unk", e, other, [], fact="no provenance")
    before = _dump(repo)

    with pytest.raises(EraseRefused) as info:
        _erase(repo, g, [(q, t)], max_unknown=0)
    assert info.value.reason == "unknown_provenance:1"
    assert _dump(repo) == before

    _erase(repo, g, [(q, t)], max_unknown=1)

    assert _exists(repo, "Entity", e)
    assert _one(repo, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r", u=edge)
    assert not _exists(repo, "Episodic", t)
    assert _props(repo, "Episodic", q)["processing_state"] == "PENDING"


def test_all_or_nothing_second_not_ready(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q1, t1 = _pair(repo, g, "1", seq=7)
    e1 = _entity(repo, g, "e1", [t1])
    q2, t2 = _pair(repo, g, "2", seq=8, state="PENDING")
    before = _dump(repo)

    with pytest.raises(EraseRefused) as info:
        _erase(repo, g, [(q1, t1), (q2, t2)])

    assert info.value.reason == f"not_ready:{q2}"
    assert _dump(repo) == before
    assert _exists(repo, "Episodic", t1)
    assert _exists(repo, "Entity", e1)
    assert _props(repo, "Episodic", q1)["resolved_episode_uuid"] == t1
