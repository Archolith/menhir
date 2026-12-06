"""Online counterexamples for ``detach_ready_episode`` (#469 in-place re-extraction).

The graph is seeded with plain Cypher in the shape Graphiti writes; no LLM runs. Each test uses
its own group_id. Refusal tests compare a full dump of the database before and after.
"""

from __future__ import annotations

import uuid as uuidlib
from typing import Any

import pytest

from menhir.infrastructure.episode_reextract_detach import DetachRefused, detach_ready_episode

pytestmark = [pytest.mark.online]


@pytest.fixture
def g() -> str:
    return f"rxd-{uuidlib.uuid4().hex[:8]}"


# ------------------------------------------------------------------ helpers
def _pair(repo: Any, g: str, n: str = "1", *, state: str = "READY") -> tuple[str, str]:
    """Queue node + linked twin (publish seq 7). Returns (q_uuid, twin_uuid)."""
    q, t = f"{g}-q{n}", f"{g}-t{n}"
    repo.execute(
        "CREATE (:Episodic {uuid: $q, group_id: $g, processing_state: $state, "
        "resolved_episode_uuid: $t, content: 'queue text'}) "
        "CREATE (:Episodic {uuid: $t, group_id: $g, menhir_memory_uuid: $q, "
        "ingest_graphiti_publish_seq: 7, content: 'twin text'})",
        params={"q": q, "t": t, "g": g, "state": state},
    )
    return q, t


def _entity(repo: Any, g: str, name: str, mentioned_by: list[str], summary: str = "") -> str:
    u = f"{g}-ent-{name}"
    repo.execute(
        "CREATE (e:Entity {uuid: $u, name: $name, group_id: $g, summary: $summary}) "
        "WITH e UNWIND $twins AS tu MATCH (t:Episodic {uuid: tu}) "
        "CREATE (t)-[:MENTIONS {uuid: $u + '-' + tu, group_id: $g}]->(e)",
        params={"u": u, "name": name, "g": g, "summary": summary or f"summary of {name}",
                "twins": mentioned_by},
    )
    return u


def _edge(repo: Any, g: str, name: str, a: str, b: str, episodes: list[str],
          fact: str | None = None) -> str:
    u = f"{g}-edge-{name}"
    repo.execute(
        "MATCH (a:Entity {uuid: $a}), (b:Entity {uuid: $b}) "
        "CREATE (a)-[:RELATES_TO {uuid: $u, name: 'REL', fact: $fact, episodes: $eps, "
        "group_id: $g}]->(b)",
        params={"a": a, "b": b, "u": u, "g": g, "eps": episodes,
                "fact": fact or f"fact {name}"},
    )
    return u


def _single_source(repo: Any, g: str) -> dict[str, str]:
    q, t = _pair(repo, g)
    e1 = _entity(repo, g, "a", [t])
    e2 = _entity(repo, g, "b", [t])
    edge = _edge(repo, g, "ab", e1, e2, [t])
    return {"q": q, "t": t, "e1": e1, "e2": e2, "edge": edge}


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
    rows = _one(repo, "MATCH (f:EvidenceNamespaceFence {namespace_key: $g}) "
                      "RETURN f.erasure_epoch AS e", g=g)
    return rows[0]["e"] if rows else None


# ------------------------------------------------------------------ 1
def test_single_source_entity_and_edge_are_deleted(test_neo4j_repo, g) -> None:
    ids = _single_source(test_neo4j_repo, g)
    res = detach_ready_episode(test_neo4j_repo, ids["q"])

    assert not _exists(test_neo4j_repo, "Entity", ids["e1"])
    assert not _exists(test_neo4j_repo, "Entity", ids["e2"])
    assert not _one(test_neo4j_repo, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r", u=ids["edge"])
    assert not _exists(test_neo4j_repo, "Episodic", ids["t"])
    q = _one(test_neo4j_repo, "MATCH (n:Episodic {uuid: $q}) RETURN properties(n) AS p", q=ids["q"])[0]["p"]
    assert q["processing_state"] == "PENDING"
    assert q.get("resolved_episode_uuid") is None
    assert list(q["reextracted_from"]) == [ids["t"] + ":7"]
    assert res.twin_uuid == ids["t"] and res.publish_seq == 7
    assert res.edges_deleted == 1 and res.entities_deleted == 2


# ------------------------------------------------------------------ 2
def test_shared_entity_survives_with_wording_and_other_mention(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1")
    _q2, t2 = _pair(repo, g, "2")
    shared = _entity(repo, g, "shared", [t, t2], summary="original shared wording")
    only = _entity(repo, g, "only", [t])

    detach_ready_episode(repo, q)

    assert not _exists(repo, "Entity", only)
    rows = _one(repo, "MATCH (e:Entity {uuid: $u}) RETURN properties(e) AS p", u=shared)
    assert len(rows) == 1
    assert rows[0]["p"]["summary"] == "original shared wording"
    assert not rows[0]["p"].get("rederive_pending")
    assert "rederive_reason" not in rows[0]["p"]
    kept = _one(repo, "MATCH (:Episodic {uuid: $t2})-[m:MENTIONS]->(:Entity {uuid: $u}) RETURN m",
                t2=t2, u=shared)
    assert len(kept) == 1
    assert _exists(repo, "Episodic", t2)


# ------------------------------------------------------------------ 3
def test_shared_edge_is_stripped_not_deleted(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1")
    _q2, t2 = _pair(repo, g, "2")
    a = _entity(repo, g, "a", [t, t2])
    b = _entity(repo, g, "b", [t, t2])
    edge = _edge(repo, g, "ab", a, b, [t, t2], fact="the shared fact")

    res = detach_ready_episode(repo, q)

    rows = _one(repo, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN properties(r) AS p", u=edge)
    assert len(rows) == 1
    assert list(rows[0]["p"]["episodes"]) == [t2]
    assert rows[0]["p"]["fact"] == "the shared fact"
    assert res.edges_stripped == 1 and res.edges_deleted == 0
    assert _exists(repo, "Entity", a) and _exists(repo, "Entity", b)


# ------------------------------------------------------------------ 4
def _case_marker(repo: Any, g: str, ids: dict[str, str]) -> None:
    repo.execute("CREATE (:ErasureMarker {subject_uuid: $q})", params={"q": ids["q"]})


def _case_erased_at(repo: Any, g: str, ids: dict[str, str]) -> None:
    repo.execute("MATCH (n:Episodic {uuid: $q}) SET n.erased_at = datetime()", params={"q": ids["q"]})


def _case_erasing_ops(repo: Any, g: str, ids: dict[str, str]) -> None:
    repo.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key: $g, generation: 0, erasure_epoch: 3, "
        "erasing_ops: ['op1']})", params={"g": g})


def _case_pending(repo: Any, g: str, ids: dict[str, str]) -> None:
    repo.execute("MATCH (n:Episodic {uuid: $q}) SET n.processing_state = 'PENDING'",
                 params={"q": ids["q"]})


def _case_owner(repo: Any, g: str, ids: dict[str, str]) -> None:
    repo.execute("MATCH (t:Episodic {uuid: $t}) SET t.menhir_memory_uuid = 'someone-else'",
                 params={"t": ids["t"]})


def _case_assertion(repo: Any, g: str, ids: dict[str, str]) -> None:
    repo.execute("CREATE (:TypedAssertion {uuid: $u, episode_uuid: $t, group_id: $g})",
                 params={"u": f"{g}-ta", "t": ids["t"], "g": g})


def _case_view(repo: Any, g: str, ids: dict[str, str]) -> None:
    repo.execute("CREATE (:Entity {uuid: $u, name: 'view', group_id: $g, episode_uuids: [$t]})",
                 params={"u": f"{g}-view", "t": ids["t"], "g": g})


def _case_turn(repo: Any, g: str, ids: dict[str, str]) -> None:
    repo.execute(
        "MATCH (t:Episodic {uuid: $t}) CREATE (t)-[:ADMITTED_ON]->(:TurnEvidence {uuid: $u})",
        params={"t": ids["t"], "u": f"{g}-turn"})


@pytest.mark.parametrize(
    ("seed", "reason"),
    [
        (_case_marker, "erasure_marker"),
        (_case_erased_at, "erased"),
        (_case_erasing_ops, "erasing_ops"),
        (_case_pending, "not_ready"),
        (_case_owner, "twin_owner_mismatch"),
        (_case_assertion, "twin_anchored_assertions"),
        (_case_view, "twin_anchored_views"),
        (_case_turn, "twin_anchored_turns"),
    ],
)
def test_refusal_writes_nothing(test_neo4j_repo, g, seed, reason) -> None:
    repo = test_neo4j_repo
    ids = _single_source(repo, g)
    seed(repo, g, ids)
    before = _dump(repo)

    with pytest.raises(DetachRefused) as info:
        detach_ready_episode(repo, ids["q"])

    assert info.value.reason == reason
    assert _dump(repo) == before  # includes the fence: absent, or the same epoch
    q = _one(repo, "MATCH (n:Episodic {uuid: $q}) RETURN n.processing_state AS s, "
                   "n.resolved_episode_uuid AS r", q=ids["q"])[0]
    assert q["r"] == ids["t"]
    assert _exists(repo, "Episodic", ids["t"])
    assert _exists(repo, "Entity", ids["e1"])


# ------------------------------------------------------------------ 5
def test_unknown_provenance_refused_then_allowed(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g)
    e = _entity(repo, g, "e", [t])
    other = _entity(repo, g, "other", [])
    edge = _edge(repo, g, "unk", e, other, [], fact="fact with no provenance")
    before = _dump(repo)

    with pytest.raises(DetachRefused) as info:
        detach_ready_episode(repo, q, max_unknown=0)
    assert info.value.reason == "unknown_provenance:1"
    assert _dump(repo) == before

    detach_ready_episode(repo, q, max_unknown=1)

    assert _exists(repo, "Entity", e)
    assert _one(repo, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r", u=edge)
    assert not _exists(repo, "Episodic", t)
    state = _one(repo, "MATCH (n:Episodic {uuid: $q}) RETURN n.processing_state AS s", q=q)[0]["s"]
    assert state == "PENDING"


# ------------------------------------------------------------------ 6
def test_epoch_bumped_by_one(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    ids = _single_source(repo, g)
    repo.execute("CREATE (:EvidenceNamespaceFence {namespace_key: $g, generation: 0, "
                 "erasure_epoch: 3})", params={"g": g})

    res = detach_ready_episode(repo, ids["q"])

    assert _epoch(repo, g) == 4
    assert res.epoch == 4


# ------------------------------------------------------------------ 7
def test_second_detach_is_refused_and_changes_nothing(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    ids = _single_source(repo, g)
    detach_ready_episode(repo, ids["q"])
    after_first = _dump(repo)

    with pytest.raises(DetachRefused) as info:
        detach_ready_episode(repo, ids["q"])

    assert info.value.reason == "not_ready"
    assert _dump(repo) == after_first


# ------------------------------------------------------------------ 8
def test_other_namespace_untouched_and_mismatch_refused(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    other_g = g + "-other"
    ids = _single_source(repo, g)
    other = _single_source(repo, other_g)

    before = _dump(repo)
    with pytest.raises(DetachRefused) as info:
        detach_ready_episode(repo, ids["q"], namespace_key=other_g)
    assert info.value.reason == "namespace_mismatch"
    assert _dump(repo) == before

    other_before = _one(
        repo, "MATCH (n) WHERE n.group_id = $g RETURN elementId(n) AS id, properties(n) AS p "
              "ORDER BY id", g=other_g)
    detach_ready_episode(repo, ids["q"], namespace_key=g)

    assert not _exists(repo, "Episodic", ids["t"])
    other_after = _one(
        repo, "MATCH (n) WHERE n.group_id = $g RETURN elementId(n) AS id, properties(n) AS p "
              "ORDER BY id", g=other_g)
    assert other_after == other_before
    assert _exists(repo, "Entity", other["e1"]) and _exists(repo, "Entity", other["e2"])
    assert _one(repo, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r", u=other["edge"])
    assert _epoch(repo, other_g) is None


# ------------------------------------------------------------------ 9
def test_conflict_records_deleted_only_when_tied_to_twin(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g, "1")
    _q2, t2 = _pair(repo, g, "2")
    a = _entity(repo, g, "a", [t, t2])
    b = _entity(repo, g, "b", [t, t2])
    shared = _edge(repo, g, "shared", a, b, [t, t2])
    solo = _edge(repo, g, "solo", a, b, [t])
    for name, kept, causes in [
        ("caused", f"{g}-unrelated", [t]),          # twin caused it: goes
        ("deadedge", solo, [t2]),                   # its kept edge is deleted: goes
        ("survivor", shared, [t2]),                 # kept edge survives, twin not a cause: stays
    ]:
        repo.execute(
            "CREATE (:EdgeInvalidationConflict {uuid: $u, group_id: $g, kept_edge_uuid: $k, "
            "cause_episode_uuids: $c})",
            params={"u": f"{g}-c-{name}", "g": g, "k": kept, "c": causes})

    res = detach_ready_episode(repo, q)

    assert not _exists(repo, "EdgeInvalidationConflict", f"{g}-c-caused")
    assert not _exists(repo, "EdgeInvalidationConflict", f"{g}-c-deadedge")
    assert _exists(repo, "EdgeInvalidationConflict", f"{g}-c-survivor")
    assert res.conflicts_deleted == 2
    assert _one(repo, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r", u=shared)
    assert not _one(repo, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r", u=solo)


# ------------------------------------------------------------------ source receipts / run id
def _props(repo: Any, uuid: str) -> dict[str, Any]:
    return _one(repo, "MATCH (n:Episodic {uuid: $u}) RETURN properties(n) AS p", u=uuid)[0]["p"]


def test_run_id_and_twin_receipts_move_to_queue_node(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g)
    repo.execute(
        "MATCH (t:Episodic {uuid: $t}) SET t.ingest_graphiti_observation_sha256 = 'abc123', "
        "t.ingest_graphiti_cov_note = 'twin-note', t.unrelated_prop = 'nope' "
        "WITH t MATCH (n:Episodic {uuid: $q}) "
        "SET n.ingest_graphiti_cov_outcome = 'old-outcome', "
        "n.reextract_src_ingest_graphiti_stale = 'x'",
        params={"t": t, "q": q})
    twin_receipts = {k: v for k, v in _props(repo, t).items() if k.startswith("ingest_graphiti_")}
    assert len(twin_receipts) >= 3  # publish_seq (from _pair) plus the two above

    detach_ready_episode(repo, q, run_id="run-1")

    p = _props(repo, q)
    assert p["reextract_run_id"] == "run-1"
    for k, v in twin_receipts.items():
        assert p["reextract_src_" + k] == v
    assert p["reextract_src_ingest_graphiti_publish_seq"] == 7
    assert not [k for k in p if k.startswith("ingest_graphiti_")]
    assert "reextract_src_ingest_graphiti_stale" not in p
    assert "reextract_src_unrelated_prop" not in p
    # exactly the twin's receipts are carried, nothing from the queue node's own old ones
    assert "reextract_src_ingest_graphiti_cov_outcome" not in p
    assert {k for k in p if k.startswith("reextract_src_")} == {
        "reextract_src_" + k for k in twin_receipts}


def test_refusal_leaves_receipt_keys_and_run_id_untouched(test_neo4j_repo, g) -> None:
    repo = test_neo4j_repo
    q, t = _pair(repo, g, state="PENDING")
    repo.execute(
        "MATCH (n:Episodic {uuid: $q}) SET n.reextract_run_id = 'run-0', "
        "n.reextract_src_ingest_graphiti_publish_seq = 3, n.ingest_graphiti_cov_outcome = 'o'",
        params={"q": q})
    before = _props(repo, q)

    with pytest.raises(DetachRefused):
        detach_ready_episode(repo, q, run_id="run-2")

    assert _props(repo, q) == before
