"""Unit 4b live: split/unmerge cross-guards (G4/G6/G7) against a REAL Neo4j.

Online only. Real adapter, real SQLite journal and pair-decision store. Each test drives real
merge/split/unmerge coordinators and checks that a refusal leaves the graph untouched and a
permitted unmerge moves every fact back exactly once.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections import Counter

import pytest

from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.merge_pair_decisions import MergePairDecisionStore
from menhir.services.legacy_unmerge_coordinator import LegacyUnmergeCoordinator
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.split_coordinator import SplitCoordinator
from menhir.services.split_unmerge_guard import SPLIT_SINCE_MERGE
from menhir.services.unmerge_coordinator import UnmergeCoordinator


@pytest.fixture
def journal(tmp_path):
    return GraphOperationsJournal(db_path=tmp_path / "split-unmerge-guard.db")


@pytest.fixture
def decisions(journal):
    return MergePairDecisionStore(db_path=journal.db_path)


@pytest.fixture
def graph(test_neo4j_repo):
    return MemoryGraphAdapter(neo4j=test_neo4j_repo)


@pytest.fixture
def split_coordinator(graph, journal, decisions):
    return SplitCoordinator(
        graph_adapter=graph, journal=journal, decisions=decisions
    )


@pytest.fixture
def merger(graph, journal, decisions):
    return MergeCoordinator(graph_adapter=graph, journal=journal, decisions=decisions)


@pytest.fixture
def unmerger(graph, journal):
    return UnmergeCoordinator(graph_adapter=graph, journal=journal)


@pytest.fixture
def world(test_neo4j_repo):
    tag = f"split-unmerge-live-{uuidlib.uuid4().hex[:10]}"
    yield {"tag": tag, "repo": test_neo4j_repo}
    test_neo4j_repo.execute(
        "MATCH (n) WHERE n.test_tag = $t "
        "OR coalesce(n.split_from, '') STARTS WITH $t "
        "DETACH DELETE n",
        params={"t": tag},
    )


# --------------------------------------------------------------------------- graph helpers


def _create_entity(repo, *, tag, uuid, name):
    repo.execute(
        "CREATE (n:Entity {uuid:$uuid, name:$name, test_tag:$tag, namespace:'default', "
        "freshness:'ACTIVE', scope:'PERSISTENT', summary:$name, content:$name, "
        "source:'claude-code', source_confidence:0.6})",
        params={"uuid": uuid, "name": name, "tag": tag},
    )


def _create_episode(repo, *, tag, uuid, name):
    repo.execute(
        "CREATE (e:Episodic {uuid:$uuid, name:$name, test_tag:$tag, "
        "namespace:'default', freshness:'ACTIVE'})",
        params={"uuid": uuid, "name": name, "tag": tag},
    )


def _create_mention(repo, *, episode, entity):
    repo.execute(
        "MATCH (e:Episodic {uuid:$e}), (n:Entity {uuid:$n}) "
        "CREATE (e)-[:MENTIONS]->(n)",
        params={"e": episode, "n": entity},
    )


def _create_fact(repo, *, source, target, uuid, fact, episodes):
    repo.execute(
        "MATCH (a:Entity {uuid:$source}), (b:Entity {uuid:$target}) "
        "CREATE (a)-[:RELATES_TO {uuid:$uuid, fact:$fact, episodes:$episodes}]->(b)",
        params={
            "source": source,
            "target": target,
            "uuid": uuid,
            "fact": fact,
            "episodes": list(episodes),
        },
    )


def _split(coord, original_uuid, episode_uuids, *, new_name="Split Child"):
    return coord.split_node(
        original_uuid,
        episode_uuids=episode_uuids,
        new_name=new_name,
        name_embedding=[0.11, 0.22, 0.33],
        execute=True,
    )


def _merge(coord, survivor_uuid, absorbed_uuid):
    result = coord.merge(
        survivor_uuid=survivor_uuid, absorbed_uuid=absorbed_uuid, similarity=0.97
    )
    assert result["merged"] == 1, result
    return result


def _exists(repo, uuid):
    rows = repo.execute(
        "MATCH (n {uuid:$u}) RETURN count(n) AS c", params={"u": uuid}
    )
    return bool(rows and int(rows[0]["c"]) > 0)


def _fact_count(repo, fact_uuid):
    rows = repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid:$u}]->() RETURN count(r) AS c",
        params={"u": fact_uuid},
    )
    return int(rows[0]["c"]) if rows else 0


def _mentions(repo, episode_uuid):
    rows = repo.execute(
        "MATCH (e:Episodic {uuid:$e})-[:MENTIONS]->(n:Entity) "
        "RETURN collect(DISTINCT n.uuid) AS ids",
        params={"e": episode_uuid},
    )
    return set(rows[0]["ids"] or []) if rows else set()


def _edge_multiset(repo, tag):
    rows = repo.execute(
        "MATCH (a)-[r]->(b) "
        "WHERE (a.test_tag = $t OR coalesce(a.split_from, '') STARTS WITH $t) "
        "AND (b.test_tag = $t OR coalesce(b.split_from, '') STARTS WITH $t) "
        "RETURN type(r) AS t, a.uuid AS src, b.uuid AS dst, properties(r) AS props",
        params={"t": tag},
    )
    return Counter(
        (
            str(row["t"]),
            str(row["src"]),
            str(row["dst"]),
            json.dumps(row["props"], sort_keys=True, default=str),
        )
        for row in rows
    )


def _pending_rows(journal, kind):
    return [
        row for row in journal.list_by_state("PREPARED", limit=100)
        if row["operation_kind"] == kind
    ]


# --------------------------------------------------------------------------- G4/G6 refusals


def test_unmerge_refused_while_split_moves_merged_fact_then_undo_allows_exact_restore(
    split_coordinator, merger, unmerger, world, test_neo4j_repo
):
    repo = test_neo4j_repo
    tag = world["tag"]
    p, a, o = f"{tag}-p", f"{tag}-a", f"{tag}-o"
    ep_p, ep_a = f"{tag}-ep-p", f"{tag}-ep-a"
    fact = f"{tag}-fact"

    _create_entity(repo, tag=tag, uuid=p, name="Survivor Pemberton")
    _create_entity(repo, tag=tag, uuid=a, name="Absorbed Quill")
    _create_entity(repo, tag=tag, uuid=o, name="Peer One")
    _create_episode(repo, tag=tag, uuid=ep_p, name="survivor episode")
    _create_episode(repo, tag=tag, uuid=ep_a, name="absorbed episode")
    _create_mention(repo, episode=ep_p, entity=p)
    _create_mention(repo, episode=ep_a, entity=a)
    _create_fact(repo, source=a, target=o, uuid=fact, fact="A knows peer", episodes=[ep_a])

    merged = _merge(merger, p, a)
    assert not _exists(repo, a)

    split = _split(split_coordinator, p, [ep_a])
    assert split["status"] == "split", split
    assert _fact_count(repo, fact) == 1

    before = _edge_multiset(repo, tag)
    refused = unmerger.unmerge(merged["op_id"])

    assert refused["restored"] == 0, refused
    assert refused["reason"] == SPLIT_SINCE_MERGE, refused
    assert _edge_multiset(repo, tag) == before
    assert not _exists(repo, a)
    assert _pending_rows(unmerger.journal, "ENTITY_UNMERGE") == []

    undone = split_coordinator.undo_split(split["op_id"], execute=True)
    assert undone["status"] == "undone", undone

    restored = unmerger.unmerge(merged["op_id"])
    assert restored["restored"] == 1, restored
    assert _fact_count(repo, fact) == 1
    assert _exists(repo, a)
    assert _mentions(repo, ep_a) == {a}, _mentions(repo, ep_a)


def test_split_of_fact_peer_blocks_unmerge_as_fact_moved_until_undone(
    split_coordinator, merger, unmerger, world, test_neo4j_repo
):
    repo = test_neo4j_repo
    tag = world["tag"]
    p, a, o = f"{tag}-p", f"{tag}-a", f"{tag}-o"
    ep_o1, ep_o2 = f"{tag}-ep-o1", f"{tag}-ep-o2"
    fact = f"{tag}-fact"

    _create_entity(repo, tag=tag, uuid=p, name="Survivor Pemberton")
    _create_entity(repo, tag=tag, uuid=a, name="Absorbed Quill")
    _create_entity(repo, tag=tag, uuid=o, name="Peer One")
    _create_episode(repo, tag=tag, uuid=ep_o1, name="picked peer episode")
    _create_episode(repo, tag=tag, uuid=ep_o2, name="kept peer episode")
    _create_mention(repo, episode=ep_o1, entity=o)
    _create_mention(repo, episode=ep_o2, entity=o)
    _create_fact(repo, source=a, target=o, uuid=fact, fact="A knows O", episodes=[ep_o1])

    merged = _merge(merger, p, a)
    split_o = _split(split_coordinator, o, [ep_o1])
    assert split_o["status"] == "split", split_o
    assert _fact_count(repo, fact) == 1

    refused = unmerger.unmerge(merged["op_id"])

    assert refused["restored"] == 0, refused
    assert refused["reason"] == SPLIT_SINCE_MERGE, refused
    assert refused["diagnostics"]["rule"] == "fact_moved", refused
    assert refused["diagnostics"]["split_op_id"] == split_o["op_id"]
    assert _fact_count(repo, fact) == 1

    undone = split_coordinator.undo_split(split_o["op_id"], execute=True)
    assert undone["status"] == "undone", undone

    restored = unmerger.unmerge(merged["op_id"])
    assert restored["restored"] == 1, restored
    assert _fact_count(repo, fact) == 1


def test_split_before_merge_does_not_block_unmerge_of_another_identity(
    split_coordinator, merger, unmerger, world, test_neo4j_repo
):
    repo = test_neo4j_repo
    tag = world["tag"]
    p, b = f"{tag}-p", f"{tag}-b"
    ep_p1, ep_p2, ep_b = f"{tag}-ep-p1", f"{tag}-ep-p2", f"{tag}-ep-b"

    _create_entity(repo, tag=tag, uuid=p, name="Survivor Pemberton")
    _create_entity(repo, tag=tag, uuid=b, name="Absorbed Bramble")
    _create_episode(repo, tag=tag, uuid=ep_p1, name="picked survivor episode")
    _create_episode(repo, tag=tag, uuid=ep_p2, name="kept survivor episode")
    _create_episode(repo, tag=tag, uuid=ep_b, name="absorbed episode")
    _create_mention(repo, episode=ep_p1, entity=p)
    _create_mention(repo, episode=ep_p2, entity=p)
    _create_mention(repo, episode=ep_b, entity=b)

    split_p = _split(split_coordinator, p, [ep_p1])
    assert split_p["status"] == "split", split_p

    merged_b = _merge(merger, p, b)
    restored = unmerger.unmerge(merged_b["op_id"])

    assert restored["restored"] == 1, restored
    assert _exists(repo, b)

    undone = split_coordinator.undo_split(split_p["op_id"], execute=True)
    assert undone["status"] == "undone", undone
    assert not _exists(repo, split_p["new_uuid"])


def test_split_peer_fact_then_merge_and_unmerge_keeps_fact_once_between_a_and_n(
    split_coordinator, merger, unmerger, world, test_neo4j_repo
):
    repo = test_neo4j_repo
    tag = world["tag"]
    o, a, p = f"{tag}-o", f"{tag}-a", f"{tag}-p"
    ep_o1, ep_o2 = f"{tag}-ep-o1", f"{tag}-ep-o2"
    fact = f"{tag}-fact"

    _create_entity(repo, tag=tag, uuid=o, name="Original Oak")
    _create_entity(repo, tag=tag, uuid=a, name="Peer Alder")
    _create_entity(repo, tag=tag, uuid=p, name="Survivor Pine")
    _create_episode(repo, tag=tag, uuid=ep_o1, name="picked oak episode")
    _create_episode(repo, tag=tag, uuid=ep_o2, name="kept oak episode")
    _create_mention(repo, episode=ep_o1, entity=o)
    _create_mention(repo, episode=ep_o2, entity=o)
    _create_fact(repo, source=o, target=a, uuid=fact, fact="O knows A", episodes=[ep_o1])

    split_o = _split(split_coordinator, o, [ep_o1])
    assert split_o["status"] == "split", split_o
    new_uuid = split_o["new_uuid"]

    merged = _merge(merger, p, a)
    assert not _exists(repo, a)

    restored = unmerger.unmerge(merged["op_id"])

    assert restored["restored"] == 1, restored
    assert _exists(repo, a)
    assert _fact_count(repo, fact) == 1
    rows = repo.execute(
        "MATCH (a:Entity {uuid:$a})-[r:RELATES_TO {uuid:$f}]-(n:Entity {uuid:$n}) "
        "RETURN count(r) AS c",
        params={"a": a, "n": new_uuid, "f": fact},
    )
    assert int(rows[0]["c"]) == 1, rows


# --------------------------------------------------------------------------- legacy lane


class _LegacyAudit:
    """Stands in for the telemetry sidecar's legacy merge audit row."""

    def __init__(self, *, survivor_uuid, absorbed_uuid):
        self._survivor_uuid = survivor_uuid
        self._absorbed_uuid = absorbed_uuid
        self._entry = {
            "snapshot_at": "2026-01-01T00:00:00Z",
            "absorbed_uuid": absorbed_uuid,
            "survivor_uuid": survivor_uuid,
            "similarity": 0.97,
            "properties": {
                "uuid": absorbed_uuid,
                "name": "legacy absorbed",
                "summary": "legacy summary",
                "content": "legacy content",
                "namespace": "default",
            },
            "relationships": [],
            "mentioned_by_episodes": [],
            "survivor_episodes_before": [],
        }

    def fetch_merge_audit(self, *, survivor_uuid=None, absorbed_uuid=None, limit=100):
        if absorbed_uuid not in (None, self._absorbed_uuid):
            return []
        if survivor_uuid not in (None, self._survivor_uuid):
            return []
        return [{
            "survivor_uuid": self._survivor_uuid,
            "absorbed_uuid": self._absorbed_uuid,
            "similarity": 0.97,
            "snapshot_json": json.dumps(self._entry),
        }][:limit]


def test_legacy_unmerge_of_survivor_with_standing_split_is_refused(
    split_coordinator, graph, journal, world, test_neo4j_repo
):
    repo = test_neo4j_repo
    tag = world["tag"]
    p, a = f"{tag}-p", f"{tag}-a"
    ep1, ep2 = f"{tag}-ep1", f"{tag}-ep2"

    _create_entity(repo, tag=tag, uuid=p, name="Survivor Pine")
    _create_episode(repo, tag=tag, uuid=ep1, name="picked episode")
    _create_episode(repo, tag=tag, uuid=ep2, name="kept episode")
    _create_mention(repo, episode=ep1, entity=p)
    _create_mention(repo, episode=ep2, entity=p)

    split_p = _split(split_coordinator, p, [ep1])
    assert split_p["status"] == "split", split_p

    coord = LegacyUnmergeCoordinator(
        graph_adapter=graph,
        journal=journal,
        telemetry_store=_LegacyAudit(survivor_uuid=p, absorbed_uuid=a),
    )
    result = coord.unmerge_legacy(a, manifest=[a], acknowledge_degraded=True)

    assert result["restored"] == 0, result
    assert result["exact"] is False
    assert result["reason"] == SPLIT_SINCE_MERGE, result
    assert result["diagnostics"]["split_op_id"] == split_p["op_id"]
    assert result["diagnostics"]["rule"] == "survivor_split"
    assert "undo the split first" in result["message"]
    assert not _exists(repo, a)
    assert _pending_rows(journal, "LEGACY_ENTITY_UNMERGE") == []
