"""Entity split and undo on BOTH graph engines, through the production repository.

``split_entity`` and ``undo_split_entity`` each run ONE fenced statement on the shared
``CorrelationRepository``, so both engines must behave identically: Neo4j 5.26 and FalkorDBLite.
Every test runs on both through the ``store`` fixture, builds invented nodes only, and compares the
FULL captured state of the original node O and of the new node N (``capture_node_state``) before and
after every refusal.

Erasure markers, an erase in flight and a marker on a picked episode are created with the real
erasure-fence primitives (``seal_memory``, ``seal_namespace``, ``release_memory``), as
tests/test_erasure_copy_fence_online.py does: on Neo4j the G-copy re-read only sees a marker through
an existing ``EvidenceNamespaceFence`` node, which those primitives create.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from menhir.domain import merge_snapshot as ms
from menhir.domain.entity_split import (
    SplitPlan,
    build_split_audit_entry,
    is_split_moved_fact,
)
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.correlation_queries_split import split_moved_fact_cypher
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.erasure_fence import (
    release_memory,
    seal_memory,
    seal_namespace,
)
from menhir.infrastructure.publish_fence import CopyFenced
from tests._falkor_indexes import build_installed_indexes

if TYPE_CHECKING:
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.neo4j import Neo4jRepository

    Store = Neo4jRepository | FalkorLiteRepository

pytestmark = pytest.mark.online

_PICKED_MENTION_PROPS: dict[str, object] = {"surfaces": ["Nova Quill"], "confidence": 0.7}
_RETENTION_PROPS: dict[str, object] = {"reason": "explicit", "note": "picked"}


# =========================================================================== fixtures


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Store]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "entity-split-parity.rdb")
    try:
        build_installed_indexes(repo)
        yield repo
    finally:
        repo.close()


@pytest.fixture
def tag(store: Store) -> Iterator[str]:
    """A per-test prefix; teardown also removes the fence and marker rows the test created.

    The new node N carries none of the builders' ``test_tag`` (the split creates it with exactly the
    listed properties), so cleanup matches the uuid, marker and fence-key prefixes as well.
    """
    value = f"test-entity-split-parity-{uuidlib.uuid4().hex}"
    try:
        yield value
    finally:
        store.execute(
            "MATCH (n) WHERE n.test_tag = $t OR n.uuid STARTS WITH $t "
            "OR n.subject_uuid STARTS WITH $t OR n.namespace_key STARTS WITH $t "
            "DETACH DELETE n",
            params={"t": value},
        )


# =========================================================================== builders


def _entity(store: Store, tag: str, uuid: str, name: str, namespace: str, **extra: object) -> None:
    props: dict[str, object] = {
        "uuid": uuid,
        "name": name,
        "test_tag": tag,
        "namespace": namespace,
        "group_id": namespace,
        "freshness": "ACTIVE",
        "scope": "PERSISTENT",
    }
    props.update(extra)
    store.execute("CREATE (n:Entity) SET n += $p", params={"p": props})


def _episode(store: Store, tag: str, uuid: str, name: str, namespace: str, **extra: object) -> None:
    props: dict[str, object] = {
        "uuid": uuid,
        "name": name,
        "test_tag": tag,
        "namespace": namespace,
        "group_id": namespace,
    }
    props.update(extra)
    store.execute("CREATE (n:Episodic) SET n += $p", params={"p": props})


def _rel(store: Store, start: str, end: str, properties: dict[str, object]) -> None:
    """Create one ``(start)-[:RELATES_TO $properties]->(end)`` edge between existing nodes."""
    store.execute(
        "MATCH (a {uuid: $a}), (b {uuid: $b}) CREATE (a)-[r:RELATES_TO]->(b) SET r = $props",
        params={"a": start, "b": end, "props": properties},
    )


def _fact(
    store: Store,
    start: str,
    end: str,
    fact_uuid: str,
    text: str,
    *,
    episodes: list[str],
    extra: dict[str, object] | None = None,
) -> None:
    props: dict[str, object] = {"uuid": fact_uuid, "fact": text, "episodes": list(episodes)}
    props.update(extra or {})
    _rel(store, start, end, props)


def _mention(
    store: Store, episode_uuid: str, entity_uuid: str, props: dict[str, object] | None = None
) -> None:
    if props is None:
        store.execute(
            "MATCH (e:Episodic {uuid: $e}), (o:Entity {uuid: $o}) CREATE (e)-[:MENTIONS]->(o)",
            params={"e": episode_uuid, "o": entity_uuid},
        )
        return
    store.execute(
        "MATCH (e:Episodic {uuid: $e}), (o:Entity {uuid: $o}) "
        "CREATE (e)-[r:MENTIONS]->(o) SET r = $props",
        params={"e": episode_uuid, "o": entity_uuid, "props": props},
    )


def _retention(
    store: Store, episode_uuid: str, entity_uuid: str, props: dict[str, object] | None = None
) -> None:
    if props is None:
        store.execute(
            "MATCH (e:Episodic {uuid: $e}), (o:Entity {uuid: $o}) "
            "CREATE (e)-[:RETENTION_SOURCE]->(o)",
            params={"e": episode_uuid, "o": entity_uuid},
        )
        return
    store.execute(
        "MATCH (e:Episodic {uuid: $e}), (o:Entity {uuid: $o}) "
        "CREATE (e)-[r:RETENTION_SOURCE]->(o) SET r = $props",
        params={"e": episode_uuid, "o": entity_uuid, "props": props},
    )


def _assertion(
    store: Store,
    tag: str,
    uuid: str,
    source_key: str,
    episode_uuid: str,
    entity_uuid: str,
    namespace: str,
) -> None:
    store.execute(
        "MATCH (o:Entity {uuid: $o}) "
        "CREATE (a:TypedAssertion {uuid: $a, source_key: $key, episode_uuid: $episode, "
        "test_tag: $t, namespace: $ns, group_id: $ns}) "
        "CREATE (o)-[:HAS_ASSERTION]->(a)",
        params={
            "o": entity_uuid, "a": uuid, "key": source_key, "episode": episode_uuid,
            "t": tag, "ns": namespace,
        },
    )


# =========================================================================== state helpers


def _state(repo: CorrelationRepository, uuid: str) -> dict[str, object] | None:
    """The captured (encoded) node state, or None when the node does not exist."""
    return repo.capture_node_state(uuid)


def _decoded_state(repo: CorrelationRepository, uuid: str) -> dict[str, object] | None:
    """The captured node state with driver values decoded, as the pure domain rules take it."""
    state = repo.capture_node_state(uuid)
    return dict(ms.decode_node(state)) if state is not None else None


def _fingerprint(repo: CorrelationRepository, uuid: str) -> str | None:
    """A canonical string of the FULL node state, relationship order normalised.

    Every encoded relationship INSTANCE stays a separate entry, so a lost or duplicated parallel
    edge changes the fingerprint.
    """
    state = repo.capture_node_state(uuid)
    if state is None:
        return None
    rels = state.get("relationships") or []
    return json.dumps(
        {
            "labels": state.get("labels"),
            "properties": state.get("properties"),
            "relationships": sorted(json.dumps(rel, sort_keys=True) for rel in rels),
        },
        sort_keys=True,
    )


def _props(state: dict[str, object] | None) -> dict[str, object]:
    if state is None:
        return {}
    props = state.get("properties")
    return dict(props) if isinstance(props, dict) else {}


def _rels(state: dict[str, object] | None) -> list[dict[str, object]]:
    if state is None:
        return []
    rels = state.get("relationships")
    if not isinstance(rels, list):
        return []
    return [rel for rel in rels if isinstance(rel, dict)]


def _rel_props(rel: dict[str, object]) -> dict[str, object]:
    props = rel.get("properties")
    return dict(props) if isinstance(props, dict) else {}


def _rels_of(
    state: dict[str, object] | None, rel_type: str, *, peer: str | None = None
) -> list[dict[str, object]]:
    return [
        rel
        for rel in _rels(state)
        if rel.get("type") == rel_type and (peer is None or rel.get("peer_uuid") == peer)
    ]


def _facts_by_uuid(state: dict[str, object] | None) -> dict[str, dict[str, object]]:
    """Map each fact uuid on the node to its RELATES_TO edge record."""
    facts: dict[str, dict[str, object]] = {}
    for rel in _rels_of(state, "RELATES_TO"):
        labels = rel.get("peer_labels")
        if not isinstance(labels, list) or "Entity" not in labels:
            continue
        fact_uuid = _rel_props(rel).get("uuid")
        if isinstance(fact_uuid, str) and fact_uuid:
            facts[fact_uuid] = rel
    return facts


def _count(store: Store, cypher: str, params: dict[str, object]) -> int:
    rows = store.execute(cypher, params=params)
    return int(rows[0]["c"]) if rows else 0


# =========================================================================== world and calls


@dataclass(frozen=True)
class _World:
    tag: str
    namespace: str
    original: str
    new: str
    peer: str
    picked: str
    kept: str
    fact: str
    op_id: str
    audit: str


def _audit_entry(op_id: str, new_uuid: str) -> str:
    """One split-audit entry in the canonical form ``build_split_audit_entry`` writes."""
    plan = SplitPlan(
        original_uuid="",
        episode_uuids=("picked",),
        moved_fact_uuids=("fact",),
        facts_citing_both=(),
        facts_without_source=(),
        moved_source_keys=(),
        assertions_citing_both=(),
        assertions_without_source=(),
        left_in_place=(),
        mentions_moved=1,
    )
    return build_split_audit_entry(
        op_id=op_id, new_uuid=new_uuid, at="2026-01-01T00:00:00Z", plan=plan
    )


def _build_world(store: Store, tag: str) -> _World:
    """O with one picked and one kept mentioning episode, a picked retention source and one fact."""
    namespace = f"{tag}-ns"
    op_id = f"{tag}-op"
    world = _World(
        tag=tag,
        namespace=namespace,
        original=f"{tag}-orig",
        new=f"{tag}-new",
        peer=f"{tag}-peer",
        picked=f"{tag}-picked",
        kept=f"{tag}-kept",
        fact=f"{tag}-fact",
        op_id=op_id,
        audit=_audit_entry(op_id, f"{tag}-new"),
    )
    _entity(
        store, tag, world.original, "Nova Quill", namespace,
        summary="Nova Quill summary", source="claude-code", source_confidence=0.7,
    )
    _entity(store, tag, world.peer, "Juniper Vale", namespace)
    _episode(store, tag, world.picked, "Nova picked memory", namespace)
    _episode(store, tag, world.kept, "Nova kept memory", namespace)
    _mention(store, world.picked, world.original, dict(_PICKED_MENTION_PROPS))
    _mention(store, world.kept, world.original)
    _retention(store, world.picked, world.original, dict(_RETENTION_PROPS))
    _fact(
        store, world.original, world.peer, world.fact, "Nova Quill mentors Juniper Vale",
        episodes=[world.picked],
        extra={
            "weight": 0.9,
            "source_uuid": world.original,
            "source_node_uuid": world.original,
        },
    )
    return world


def _split(
    repo: CorrelationRepository,
    w: _World,
    *,
    name_embedding: list[float] | None = None,
    episode_uuids: list[str] | None = None,
    moved_fact_uuids: list[str] | None = None,
    moved_mention_count: int = 1,
) -> dict[str, int] | None:
    return repo.split_entity(
        original_uuid=w.original,
        new_uuid=w.new,
        op_id=w.op_id,
        name="Nova Quill Jr",
        name_embedding=name_embedding,
        labels=["Entity"],
        episode_uuids=[w.picked] if episode_uuids is None else episode_uuids,
        moved_fact_uuids=[w.fact] if moved_fact_uuids is None else moved_fact_uuids,
        moved_mention_count=moved_mention_count,
        audit_entry=w.audit,
    )


def _undo(
    repo: CorrelationRepository,
    w: _World,
    *,
    episode_uuids: list[str] | None = None,
    moved_fact_uuids: list[str] | None = None,
    rebound_source_keys: list[str] | None = None,
) -> dict[str, int] | None:
    return repo.undo_split_entity(
        original_uuid=w.original,
        new_uuid=w.new,
        op_id=w.op_id,
        episode_uuids=[w.picked] if episode_uuids is None else episode_uuids,
        moved_fact_uuids=[w.fact] if moved_fact_uuids is None else moved_fact_uuids,
        rebound_source_keys=[] if rebound_source_keys is None else rebound_source_keys,
        audit_entry=w.audit,
    )


def _assert_split_refused(repo: CorrelationRepository, w: _World) -> None:
    """``split_entity`` returns None: O is untouched and N was never created."""
    assert _fingerprint(repo, w.new) is None
    before = _fingerprint(repo, w.original)
    assert before is not None
    assert _split(repo, w) is None
    assert _fingerprint(repo, w.original) == before
    assert _fingerprint(repo, w.new) is None


def _assert_split_fenced(repo: CorrelationRepository, w: _World, reason: str) -> None:
    """``split_entity`` raises ``CopyFenced``: O is untouched and N was never created."""
    assert _fingerprint(repo, w.new) is None
    before = _fingerprint(repo, w.original)
    assert before is not None
    with pytest.raises(CopyFenced) as fenced:
        _split(repo, w)
    assert fenced.value.reason == reason
    assert _fingerprint(repo, w.original) == before
    assert _fingerprint(repo, w.new) is None


def _seal_and_release(store: Store, op_id: str, targets: list[str]) -> None:
    """Mark ``targets`` erased and release the fence hold, leaving only markers and their fence."""
    seal_memory(store, op_id, targets)
    release_memory(store, op_id)


# =========================================================================== 1. the split itself


def test_split_moves_picked_mentions_and_facts_and_builds_the_exact_new_node(
    store: Store, tag: str
) -> None:
    """Picked mentions and facts move whole, in both directions; N carries only the listed props.

    The parallel picked MENTIONS edge keeps its own properties, a fact edge without endpoint uuids
    gains none, and an absent ``group_id`` on O stays absent on N.
    """
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    parallel_fact = f"{tag}-fact-parallel"
    incoming_fact = f"{tag}-fact-incoming"
    store.execute("MATCH (n:Entity {uuid: $o}) REMOVE n.group_id", params={"o": w.original})
    _fact(
        store, w.original, w.peer, parallel_fact, "Nova also chairs Juniper",
        episodes=[w.picked], extra={"kind": "parallel"},
    )
    _fact(
        store, w.peer, w.original, incoming_fact, "Juniper reports to Nova",
        episodes=[w.picked],
        extra={
            "target_uuid": w.original,
            "target_node_uuid": w.original,
            "expired_at": "2026-01-02T03:04:05Z",
        },
    )
    _mention(store, w.picked, w.original, {"method": "alias"})
    _retention(store, w.kept, w.original, {"reason": "kept"})
    before_props = _props(_state(repo, w.original))

    result = _split(
        repo, w,
        name_embedding=[0.25, 0.75],
        moved_fact_uuids=[w.fact, parallel_fact, incoming_fact],
        moved_mention_count=2,
    )

    assert result == {"mentions_moved": 2, "facts_moved": 3, "retention_copied": 1}

    n_state = _state(repo, w.new)
    assert n_state is not None
    assert n_state.get("labels") == ["Entity"]
    n_props = _props(n_state)
    assert set(n_props) == {
        "uuid", "name", "name_embedding", "namespace", "scope", "freshness",
        "created_at", "split_from", "split_by_op",
    }
    assert n_props["uuid"] == w.new
    assert n_props["name"] == "Nova Quill Jr"
    assert list(n_props["name_embedding"] or []) == [0.25, 0.75]
    assert n_props["namespace"] == w.namespace
    assert n_props["scope"] == "PERSISTENT"
    assert n_props["freshness"] == "ACTIVE"
    assert n_props["split_from"] == w.original
    assert n_props["split_by_op"] == w.op_id
    assert n_props.get("created_at") is not None

    # Both parallel picked MENTIONS edges moved with their own properties.
    moved_mentions = _rels_of(n_state, "MENTIONS", peer=w.picked)
    assert len(moved_mentions) == 2
    assert sorted(json.dumps(_rel_props(r), sort_keys=True) for r in moved_mentions) == sorted(
        json.dumps(props, sort_keys=True)
        for props in (_PICKED_MENTION_PROPS, {"method": "alias"})
    )

    # Moved facts: endpoint uuids rewritten only where the old edge carried them.
    n_facts = _facts_by_uuid(n_state)
    assert sorted(n_facts) == sorted([w.fact, parallel_fact, incoming_fact])
    assert n_facts[w.fact].get("direction") == "out"
    assert n_facts[w.fact].get("peer_uuid") == w.peer
    assert _rel_props(n_facts[w.fact]) == {
        "uuid": w.fact,
        "fact": "Nova Quill mentors Juniper Vale",
        "episodes": [w.picked],
        "weight": 0.9,
        "source_uuid": w.new,
        "source_node_uuid": w.new,
    }
    assert _rel_props(n_facts[parallel_fact]) == {
        "uuid": parallel_fact,
        "fact": "Nova also chairs Juniper",
        "episodes": [w.picked],
        "kind": "parallel",
    }
    assert n_facts[incoming_fact].get("direction") == "in"
    assert n_facts[incoming_fact].get("peer_uuid") == w.peer
    assert _rel_props(n_facts[incoming_fact]) == {
        "uuid": incoming_fact,
        "fact": "Juniper reports to Nova",
        "episodes": [w.picked],
        "expired_at": "2026-01-02T03:04:05Z",
        "target_uuid": w.new,
        "target_node_uuid": w.new,
    }

    # RETENTION_SOURCE from the picked episode is copied, not moved; the kept one is not copied.
    assert [(r.get("peer_uuid"), _rel_props(r)) for r in _rels_of(n_state, "RETENTION_SOURCE")] == [
        (w.picked, _RETENTION_PROPS)
    ]
    assert len(_rels(n_state)) == 2 + 3 + 1

    # O keeps its own retention provenance and its kept mention; only split_audit is appended.
    o_state = _state(repo, w.original)
    assert _props(o_state) == {**before_props, "split_audit": [w.audit]}
    assert _rels_of(o_state, "MENTIONS", peer=w.picked) == []
    assert len(_rels_of(o_state, "MENTIONS", peer=w.kept)) == 1
    assert _facts_by_uuid(o_state) == {}
    assert sorted(str(r.get("peer_uuid")) for r in _rels_of(o_state, "RETENTION_SOURCE")) == (
        sorted([w.picked, w.kept])
    )


# =========================================================================== 2. drift after planning


def test_split_refused_when_a_picked_fact_is_added_after_planning(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    _fact(
        store, w.original, w.peer, f"{tag}-late-fact", "late fact citing the picked episode",
        episodes=[w.picked],
    )
    _assert_split_refused(repo, w)


def test_split_refused_when_a_picked_mention_is_removed_after_planning(
    store: Store, tag: str
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    store.execute(
        "MATCH (:Episodic {uuid: $e})-[r:MENTIONS]->(:Entity {uuid: $o}) DELETE r",
        params={"e": w.picked, "o": w.original},
    )
    _assert_split_refused(repo, w)


def test_split_refused_when_a_picked_mention_is_added_after_planning(
    store: Store, tag: str
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    _mention(store, w.picked, w.original, {"method": "late parallel mention"})
    _assert_split_refused(repo, w)


# =========================================================================== 3. cites-both and round trip


def test_fact_citing_both_sides_stays_on_original_and_undo_restores_exact_state(
    store: Store, tag: str
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    staying_fact = f"{tag}-fact-kept-only"
    both_fact = f"{tag}-fact-cites-both"
    incoming_fact = f"{tag}-fact-incoming"
    _fact(
        store, w.original, w.peer, staying_fact, "fact citing only the kept episode",
        episodes=[w.kept],
    )
    _fact(
        store, w.original, w.peer, both_fact, "fact citing the picked and the kept episode",
        episodes=[w.picked, w.kept],
    )
    _fact(
        store, w.peer, w.original, incoming_fact, "incoming fact citing the picked episode",
        episodes=[w.picked],
        extra={"target_uuid": w.original, "target_node_uuid": w.original},
    )
    moved_facts = [w.fact, incoming_fact]
    before = _fingerprint(repo, w.original)
    assert before is not None

    result = _split(repo, w, moved_fact_uuids=moved_facts)

    assert result == {"mentions_moved": 1, "facts_moved": 2, "retention_copied": 1}
    assert sorted(_facts_by_uuid(_state(repo, w.original))) == sorted([staying_fact, both_fact])
    n_state = _state(repo, w.new)
    assert n_state is not None
    assert sorted(_facts_by_uuid(n_state)) == sorted(moved_facts)

    undone = _undo(repo, w, moved_fact_uuids=moved_facts)

    assert undone is not None
    assert undone["mentions_moved"] == 1
    assert undone["facts_moved"] == 2
    assert undone["assertion_links_removed"] == 0
    assert _fingerprint(repo, w.original) == before
    assert _fingerprint(repo, w.new) is None


# =========================================================================== 4. undo moves current state


def test_expired_fact_on_new_node_is_still_expired_on_original_after_undo(
    store: Store, tag: str
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    assert _split(repo, w) is not None
    store.execute(
        "MATCH (:Entity {uuid: $n})-[r:RELATES_TO {uuid: $f}]-(:Entity {uuid: $p}) "
        "SET r.expired_at = $at",
        params={"n": w.new, "f": w.fact, "p": w.peer, "at": "2026-02-03T04:05:06Z"},
    )

    result = _undo(repo, w)

    assert result is not None
    assert result["facts_moved"] == 1
    o_state = _state(repo, w.original)
    assert _rel_props(_facts_by_uuid(o_state)[w.fact])["expired_at"] == "2026-02-03T04:05:06Z"
    assert _state(repo, w.new) is None


def test_fact_deleted_from_new_node_does_not_return_on_undo(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    assert _split(repo, w) is not None
    store.execute(
        "MATCH (:Entity {uuid: $n})-[r:RELATES_TO {uuid: $f}]-() DELETE r",
        params={"n": w.new, "f": w.fact},
    )

    result = _undo(repo, w)

    assert result is not None
    assert result["facts_moved"] == 0
    assert result["mentions_moved"] == 1
    assert _facts_by_uuid(_state(repo, w.original)) == {}
    assert _count(
        store,
        "MATCH (:Entity {uuid: $p})-[r:RELATES_TO {uuid: $f}]-() RETURN count(r) AS c",
        {"p": w.peer, "f": w.fact},
    ) == 0
    assert len(_rels_of(_state(repo, w.original), "MENTIONS", peer=w.picked)) == 1
    assert _state(repo, w.new) is None


def test_undo_removes_only_its_own_split_audit_entry(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    earlier = _audit_entry(f"{tag}-op-earlier", f"{tag}-earlier-new")
    store.execute(
        "MATCH (n:Entity {uuid: $o}) SET n.split_audit = $entries",
        params={"o": w.original, "entries": [earlier]},
    )
    assert _split(repo, w) is not None
    assert _props(_state(repo, w.original))["split_audit"] == [earlier, w.audit]

    result = _undo(repo, w)

    assert result is not None
    assert _props(_state(repo, w.original))["split_audit"] == [earlier]
    assert _state(repo, w.new) is None


def test_undo_removes_a_rebound_assertion_link_on_new_node(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    assert _split(repo, w) is not None
    assertion_uuid = f"{tag}-assertion"
    _assertion(store, tag, assertion_uuid, "src-turn", w.picked, w.new, w.namespace)

    result = _undo(repo, w, rebound_source_keys=["src-turn"])

    assert result is not None
    assert result["assertion_links_removed"] == 1
    assert _state(repo, w.new) is None
    assert _count(
        store,
        "MATCH (a:TypedAssertion {uuid: $a}) RETURN count(a) AS c",
        {"a": assertion_uuid},
    ) == 1
    o_state = _state(repo, w.original)
    assert sorted(_facts_by_uuid(o_state)) == [w.fact]
    assert len(_rels_of(o_state, "MENTIONS", peer=w.picked)) == 1


# =========================================================================== 5. undo blockers


def _break_add_new_mention_on_new_node(store: Store, w: _World) -> None:
    late = f"{w.tag}-late-episode"
    _episode(store, w.tag, late, "Nova late memory", w.namespace)
    _mention(store, late, w.new)


def _break_add_new_fact_on_new_node(store: Store, w: _World) -> None:
    _fact(
        store, w.new, w.peer, f"{w.tag}-late-fact", "late fact on the new node",
        episodes=[w.picked],
    )


def _break_set_merged_from_on_new_node(store: Store, w: _World) -> None:
    store.execute(
        "MATCH (n:Entity {uuid: $n}) SET n.merged_from = [$merged]",
        params={"n": w.new, "merged": w.peer},
    )


def _break_set_split_audit_on_new_node(store: Store, w: _World) -> None:
    entry = _audit_entry(f"{w.tag}-op-other", f"{w.tag}-other-new")
    store.execute(
        "MATCH (n:Entity {uuid: $n}) SET n.split_audit = $entries",
        params={"n": w.new, "entries": [entry]},
    )


def _break_flag_new_node(store: Store, w: _World) -> None:
    store.execute("MATCH (n:Entity {uuid: $n}) SET n.user_flagged = true", params={"n": w.new})


def _break_attach_unknown_relationship(store: Store, w: _World) -> None:
    store.execute(
        "MATCH (n:Entity {uuid: $n}), (p:Entity {uuid: $p}) "
        "CREATE (n)-[:ATTACHED_TO {note: 'unknown relationship type'}]->(p)",
        params={"n": w.new, "p": w.peer},
    )


def _break_attach_assertion_with_other_source_key(store: Store, w: _World) -> None:
    _assertion(
        store, w.tag, f"{w.tag}-assertion-other", "other-source-key",
        w.picked, w.new, w.namespace,
    )


def _break_point_moved_fact_at_original(store: Store, w: _World) -> None:
    store.execute(
        "MATCH (:Entity {uuid: $n})-[r:RELATES_TO {uuid: $f}]-() DELETE r",
        params={"n": w.new, "f": w.fact},
    )
    store.execute(
        "MATCH (n:Entity {uuid: $n}), (o:Entity {uuid: $o}) "
        "CREATE (n)-[:RELATES_TO {uuid: $f, fact: 'moved fact now points at the original', "
        "episodes: $episodes}]->(o)",
        params={"n": w.new, "o": w.original, "f": w.fact, "episodes": [w.picked]},
    )


def _break_regain_picked_mention_on_original(store: Store, w: _World) -> None:
    _mention(store, w.picked, w.original)


_UNDO_BREAKERS = [
    pytest.param(_break_add_new_mention_on_new_node, id="new-mention-on-new-node"),
    pytest.param(_break_add_new_fact_on_new_node, id="new-fact-on-new-node"),
    pytest.param(_break_set_merged_from_on_new_node, id="merged_from-on-new-node"),
    pytest.param(_break_set_split_audit_on_new_node, id="split_audit-on-new-node"),
    pytest.param(_break_flag_new_node, id="flagged-new-node"),
    pytest.param(_break_attach_unknown_relationship, id="unknown-relationship-type"),
    pytest.param(
        _break_attach_assertion_with_other_source_key, id="assertion-with-other-source-key"
    ),
    pytest.param(_break_point_moved_fact_at_original, id="moved-fact-pointing-at-original"),
    pytest.param(_break_regain_picked_mention_on_original, id="original-regained-picked-mention"),
]


@pytest.mark.parametrize("break_it", _UNDO_BREAKERS)
def test_undo_refused_with_both_nodes_unchanged_for_each_blocker(
    store: Store, tag: str, break_it: Callable[[Store, _World], None]
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    assert _split(repo, w) is not None
    break_it(store, w)
    before_original = _fingerprint(repo, w.original)
    before_new = _fingerprint(repo, w.new)
    assert before_new is not None

    assert _undo(repo, w) is None

    assert _fingerprint(repo, w.original) == before_original
    assert _fingerprint(repo, w.new) == before_new


# =========================================================================== 6. unusable picks


def _break_picked_in_another_namespace(store: Store, w: _World) -> None:
    elsewhere = f"{w.tag}-elsewhere"
    store.execute(
        "MATCH (e:Episodic {uuid: $e}) SET e.namespace = $ns, e.group_id = $ns",
        params={"e": w.picked, "ns": elsewhere},
    )


def _break_picked_retired(store: Store, w: _World) -> None:
    store.execute(
        "MATCH (e:Episodic {uuid: $e}) SET e.memory_retired = true",
        params={"e": w.picked},
    )


def _break_picked_withheld(store: Store, w: _World) -> None:
    store.execute(
        "MATCH (e:Episodic {uuid: $e}) SET e.processing_substage = 'deleted_by_user'",
        params={"e": w.picked},
    )


_SPLIT_UNUSABLE_PICKS = [
    pytest.param(_break_picked_in_another_namespace, id="picked-episode-in-another-namespace"),
    pytest.param(_break_picked_retired, id="picked-episode-retired"),
    pytest.param(_break_picked_withheld, id="picked-episode-withheld"),
]


@pytest.mark.parametrize("break_it", _SPLIT_UNUSABLE_PICKS)
def test_split_refused_when_a_picked_episode_is_unusable(
    store: Store, tag: str, break_it: Callable[[Store, _World], None]
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    break_it(store, w)
    _assert_split_refused(repo, w)


def test_split_refused_when_picked_episode_covers_every_live_mention(
    store: Store, tag: str
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    store.execute(
        "MATCH (:Episodic {uuid: $e})-[r:MENTIONS]->(:Entity {uuid: $o}) DELETE r",
        params={"e": w.kept, "o": w.original},
    )
    _assert_split_refused(repo, w)


def test_split_refused_when_the_only_other_mention_is_from_an_erased_episode(
    store: Store, tag: str
) -> None:
    """The remaining episode is no fence source, so the statement itself must read its marker."""
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    _seal_and_release(store, f"{tag}-erase-kept", [w.kept])
    _assert_split_refused(repo, w)


# =========================================================================== 7. original eligibility


_SPLIT_INELIGIBLE_ASSIGNMENTS = [
    pytest.param("n.user_flagged = true", id="flagged"),
    pytest.param("n.conflict_status = 'unresolved'", id="conflicted"),
    pytest.param("n.scope = 'PROMOTED'", id="promoted"),
]


@pytest.mark.parametrize("assignment", _SPLIT_INELIGIBLE_ASSIGNMENTS)
def test_split_refused_when_original_became_ineligible_after_planning(
    store: Store, tag: str, assignment: str
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    store.execute(f"MATCH (n:Entity {{uuid: $o}}) SET {assignment}", params={"o": w.original})
    _assert_split_refused(repo, w)


def test_split_allowed_when_only_a_source_episode_is_flagged(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    store.execute(
        "MATCH (e:Episodic {uuid: $e}) SET e.user_flagged = true",
        params={"e": w.picked},
    )

    result = _split(repo, w)

    assert result == {"mentions_moved": 1, "facts_moved": 1, "retention_copied": 1}
    n_state = _state(repo, w.new)
    assert n_state is not None
    assert [(r.get("peer_uuid"), _rel_props(r)) for r in _rels_of(n_state, "RETENTION_SOURCE")] == [
        (w.picked, _RETENTION_PROPS)
    ]


# =========================================================================== 8. erasure fence


def test_split_fenced_when_original_is_marked(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    _seal_and_release(store, f"{tag}-erase-original", [w.original])
    _assert_split_fenced(repo, w, "source_marked")


def test_split_fenced_when_picked_episode_is_marked(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    _seal_and_release(store, f"{tag}-erase-picked", [w.picked])
    _assert_split_fenced(repo, w, "source_marked")


def test_split_fenced_while_an_erase_is_in_flight_for_the_namespace(
    store: Store, tag: str
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    op_id = f"{tag}-erase-namespace"
    seal_namespace(store, op_id, w.namespace)

    _assert_split_fenced(repo, w, "erasing_ops")

    release_memory(store, op_id)
    assert _split(repo, w) is not None


def test_undo_fenced_when_new_node_is_marked(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    assert _split(repo, w) is not None
    _seal_and_release(store, f"{tag}-erase-new", [w.new])
    before_original = _fingerprint(repo, w.original)
    before_new = _fingerprint(repo, w.new)
    assert before_new is not None

    with pytest.raises(CopyFenced) as fenced:
        _undo(repo, w)

    assert fenced.value.reason == "source_marked"
    assert _fingerprint(repo, w.original) == before_original
    assert _fingerprint(repo, w.new) == before_new


def test_undo_allowed_when_a_picked_episode_is_marked(store: Store, tag: str) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    assert _split(repo, w) is not None
    _seal_and_release(store, f"{tag}-erase-picked", [w.picked])

    result = _undo(repo, w)

    assert result is not None
    assert result["mentions_moved"] == 1
    assert _state(repo, w.new) is None


# =========================================================================== 9. new uuid taken


def test_split_refused_when_new_uuid_is_already_used_by_another_node(
    store: Store, tag: str
) -> None:
    w = _build_world(store, tag)
    repo = CorrelationRepository(store)
    _episode(store, tag, w.new, "node already holding the new uuid", w.namespace)
    before_original = _fingerprint(repo, w.original)
    before_holder = _fingerprint(repo, w.new)
    assert before_original is not None
    assert before_holder is not None

    assert _split(repo, w) is None

    assert _fingerprint(repo, w.original) == before_original
    assert _fingerprint(repo, w.new) == before_holder


# =========================================================================== 11. the moved-fact rule


def _case_props(case_id: str, **props: object) -> dict[str, object]:
    """Properties of one table edge: ``case_id`` plus exactly the properties given."""
    return {"case_id": case_id, **props}


def _create_fact_rule_graph(store: Store, tag: str) -> tuple[str, set[str], list[str]]:
    """Build the table of fact edges around O and return (original, expected moved ids, picks)."""
    namespace = f"{tag}-ns"
    original = f"{tag}-orig"
    peer = f"{tag}-peer"
    picked = f"{tag}-picked"
    picked_two = f"{tag}-picked-two"
    other = f"{tag}-other"
    non_entity_peer = f"{tag}-non-entity-peer"
    _entity(store, tag, original, "Rowan Tide", namespace)
    _entity(store, tag, peer, "Sable Moor", namespace)
    _episode(store, tag, picked, "Rowan picked memory", namespace)
    _episode(store, tag, picked_two, "Rowan second picked memory", namespace)
    _episode(store, tag, other, "Rowan other memory", namespace)
    _episode(store, tag, non_entity_peer, "Rowan not-an-entity peer", namespace)

    # Moves: every episode entry is picked, in either direction, expired or not.
    _rel(
        store, original, peer,
        _case_props(
            "all-picked", uuid=f"{tag}-all-picked", fact="Rowan leads Sable",
            episodes=[picked],
        ),
    )
    _rel(
        store, peer, original,
        _case_props(
            "incoming-picked", uuid=f"{tag}-incoming-picked", fact="Sable reports to Rowan",
            episodes=[picked],
        ),
    )
    _rel(
        store, original, peer,
        _case_props(
            "two-picked", uuid=f"{tag}-two-picked", fact="Rowan and Sable pair",
            episodes=[picked, picked_two],
        ),
    )
    _rel(
        store, original, peer,
        _case_props(
            "expired-picked", uuid=f"{tag}-expired-picked", fact="Rowan once led Sable",
            episodes=[picked], expired_at="2026-01-01T00:00:00Z",
        ),
    )
    # Stays: mixed, unpicked, empty or missing episodes, null fact, empty or missing uuid, and the
    # two shapes the statement's MATCH excludes as well: a self loop and a non-Entity peer.
    _rel(
        store, original, peer,
        _case_props(
            "mixed", uuid=f"{tag}-mixed", fact="Rowan leads Sable and others",
            episodes=[picked, other],
        ),
    )
    _rel(
        store, original, peer,
        _case_props("unpicked", uuid=f"{tag}-unpicked", fact="Rowan only kept", episodes=[other]),
    )
    _rel(
        store, original, peer,
        _case_props(
            "empty-episodes", uuid=f"{tag}-empty-episodes", fact="no source", episodes=[],
        ),
    )
    _rel(
        store, original, peer,
        _case_props("missing-episodes", uuid=f"{tag}-missing-episodes", fact="no episodes list"),
    )
    _rel(
        store, original, peer,
        _case_props("null-fact", uuid=f"{tag}-null-fact", episodes=[picked]),
    )
    _rel(
        store, original, peer,
        _case_props("empty-uuid", uuid="", fact="blank uuid", episodes=[picked]),
    )
    _rel(
        store, original, peer,
        _case_props("missing-uuid", fact="uuid absent", episodes=[picked]),
    )
    _rel(
        store, original, original,
        _case_props(
            "self-loop", uuid=f"{tag}-self-loop", fact="Rowan relates to Rowan",
            episodes=[picked],
        ),
    )
    _rel(
        store, original, non_entity_peer,
        _case_props(
            "non-entity-peer", uuid=f"{tag}-non-entity-peer", fact="Rowan quotes an episode",
            episodes=[picked],
        ),
    )
    expected = {"all-picked", "incoming-picked", "two-picked", "expired-picked"}
    return original, expected, [picked, picked_two]


def test_split_fact_rule_agrees_between_python_and_cypher(store: Store, tag: str) -> None:
    """``is_split_moved_fact`` and ``split_moved_fact_cypher`` must select the same edges."""
    original, expected, picks = _create_fact_rule_graph(store, tag)
    repo = CorrelationRepository(store)
    rule = split_moved_fact_cypher(dialect_for(store), original="o", fact="f", peer="peer")

    rows = store.execute(
        f"MATCH (o:Entity {{uuid: $original_uuid}})-[f:RELATES_TO]-(peer:Entity) "
        f"WHERE {rule} "
        "RETURN collect(DISTINCT f.case_id) AS moved",
        params={"original_uuid": original, "episode_uuids": picks},
    )
    cypher_moved = {str(case_id) for case_id in (rows[0]["moved"] if rows else [])}

    state = _decoded_state(repo, original)
    python_moved = {
        str(_rel_props(rel).get("case_id"))
        for rel in _rels_of(state, "RELATES_TO")
        if is_split_moved_fact(rel, original_uuid=original, episodes=picks)
    }

    assert cypher_moved == expected
    assert python_moved == expected
