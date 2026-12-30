"""Unit 3b live: SplitCoordinator against a REAL Neo4j.

Online only. Real adapter, real SQLite journal and pair-decision store; every refusal must leave
the graph untouched, and the round trip must restore the original node's labels, properties and
relationship multiset exactly.
"""

from __future__ import annotations

import json
import sqlite3
import uuid as uuidlib
from collections import Counter

import pytest

from menhir.domain import merge_eligibility as me
from menhir.domain import merge_snapshot as ms
from menhir.infrastructure import operation_owner as _operation_owner
from menhir.infrastructure import process_liveness
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.merge_pair_decisions import MergePairDecisionStore
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.saga_reconcile_dispatcher import (
    SagaReconcileDispatcher,
    build_handlers,
)
from menhir.services.split_coordinator import (
    CHANGED,
    UNDO_BLOCKED,
    SplitCoordinator,
)

pytestmark = [pytest.mark.online, pytest.mark.usefixtures("pid_namespace_verifiable")]

_DEAD_OWNER = (
    f"{_operation_owner._instance_label()}:{process_liveness.hostname()}:999999:deadnonce"
)
_EXPIRED = "2020-01-01T00:00:00+00:00"


class _HeldGate:
    """A held reconciliation gate; the lease mechanics are covered by the dispatcher tests."""

    lease_duration_s = 30.0

    def __init__(self) -> None:
        self.held = True

    def verify_still_held(self) -> bool:
        return self.held

    def renew(self) -> bool:
        return self.held

    def release(self) -> None:
        self.held = False


@pytest.fixture
def journal(tmp_path):
    return GraphOperationsJournal(db_path=tmp_path / "split-saga.db")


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
def erasure(graph, journal):
    return ErasureCoordinator(
        graph_adapter=graph,
        journal=journal,
        subjects=ErasureSubjectStore(db_path=journal.db_path),
    )


@pytest.fixture
def pair(test_neo4j_repo):
    """A rich original node: labels, typed properties, mentions, retention and facts."""
    tag = f"split-live-{uuidlib.uuid4().hex[:10]}"
    ids = {
        "o": f"{tag}-o", "p1": f"{tag}-p1", "p2": f"{tag}-p2",
        "e1": f"{tag}-e1", "e2": f"{tag}-e2", "e3": f"{tag}-e3",
        "f1": f"{tag}-f1", "f2": f"{tag}-f2", "f3": f"{tag}-f3",
    }
    test_neo4j_repo.execute(
        """
        CREATE (o:Entity:Custom {uuid:$o, name:'Pemberton Quill', test_tag:$t,
                                 namespace:'default', freshness:'ACTIVE', scope:'PERSISTENT',
                                 summary:'Pemberton writes about auroras',
                                 content:'Pemberton Quill studies northern lights',
                                 source:'claude-code', source_confidence:0.6,
                                 when: datetime('2026-07-13T10:30:15.123456Z'),
                                 tags:['aurora','notes'], num:42})
        CREATE (p1:Entity {uuid:$p1, name:'Aurelia Fenn', test_tag:$t,
                           namespace:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p2:Entity {uuid:$p2, name:'Caspian Reed', test_tag:$t,
                           namespace:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (e1:Episodic {uuid:$e1, name:'observatory log', test_tag:$t,
                             namespace:'default', freshness:'ACTIVE'})
        CREATE (e2:Episodic {uuid:$e2, name:'letter to a friend', test_tag:$t,
                             namespace:'default', freshness:'ACTIVE'})
        CREATE (e3:Episodic {uuid:$e3, name:'later note', test_tag:$t,
                             namespace:'default', freshness:'ACTIVE'})
        CREATE (e1)-[:MENTIONS {conf:0.7}]->(o)
        CREATE (e2)-[:MENTIONS {surf:['Pemberton']}]->(o)
        CREATE (e3)-[:MENTIONS]->(o)
        CREATE (e1)-[:RETENTION_SOURCE {direct:true}]->(o)
        CREATE (o)-[:RELATES_TO {uuid:$f1, fact:'Pemberton maps auroras', episodes:[$e1],
                                 weight:0.8}]->(p1)
        CREATE (o)-[:RELATES_TO {uuid:$f2, fact:'Pemberton and Caspian disagree',
                                 episodes:[$e1, $e3]}]->(p2)
        CREATE (p2)-[:RELATES_TO {uuid:$f3, fact:'Caspian cites the aurora map',
                                  episodes:[$e1]}]->(o)
        """,
        params={**ids, "t": tag},
    )
    yield {**ids, "tag": tag}
    test_neo4j_repo.execute(
        "MATCH (n) WHERE n.test_tag = $t OR n.uuid = $o OR n.split_from = $o "
        "DETACH DELETE n",
        params={"t": tag, "o": ids["o"]},
    )


def _split(coord, pair, **overrides):
    kwargs = {
        "episode_uuids": [pair["e1"], pair["e2"]],
        "new_name": "Marlowe Vex",
        "name_embedding": [0.11, 0.22, 0.33],
        "execute": True,
    }
    kwargs.update(overrides)
    return coord.split_node(pair["o"], **kwargs)


def _row_for_kind(rows, kind):
    matching = [r for r in rows if r["operation_kind"] == kind]
    assert len(matching) == 1, f"expected one {kind} row, got {rows}"
    return matching[0]


def _request(row):
    return json.loads(row["request_json"])


def _exists(repo, uuid):
    rows = repo.execute(
        "MATCH (n {uuid: $u}) RETURN count(n) AS c", params={"u": uuid}
    )
    return bool(rows and int(rows[0]["c"]) > 0)


def _locks_for(journal, op_id):
    from menhir.infrastructure.telemetry import connect_telemetry_db

    with connect_telemetry_db(journal.db_path) as conn:
        return sorted(
            str(r[0])
            for r in conn.execute(
                "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ?", (op_id,)
            ).fetchall()
        )


def _bury_writer(journal):
    from menhir.infrastructure.telemetry import connect_telemetry_db

    with connect_telemetry_db(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET owner_token = ?, owner_lease_expires_at = ? "
            "WHERE state = 'PREPARED'",
            (_DEAD_OWNER, _EXPIRED),
        )
        conn.commit()


def _replay_through_dispatcher(coord, journal):
    return SagaReconcileDispatcher(
        journal=journal, handlers=build_handlers(split=coord)
    ).replay(gate=_HeldGate())


def _snapshot_graph(graph, uuid):
    state = graph.capture_node_state(uuid)
    return ms.decode_node(state) if state else None


def _rel_multiset(rels):
    def _item(rel):
        props = rel.get("properties") or {}
        return (
            rel["type"],
            rel["direction"],
            rel.get("peer_uuid"),
            tuple(sorted((str(k), str(v)) for k, v in props.items())),
        )

    return Counter(_item(rel) for rel in rels)


def _crash_after_prepare(coord, monkeypatch, call):
    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated crash after PREPARE")

    original = coord._apply_owned
    monkeypatch.setattr(coord, "_apply_owned", boom)
    try:
        with pytest.raises(RuntimeError):
            call()
    finally:
        monkeypatch.setattr(coord, "_apply_owned", original)


def _crash_before_commit(journal, call):
    real = journal.mark_committed

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated crash before COMMITTED")

    journal.mark_committed = boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError):
            call()
    finally:
        journal.mark_committed = real  # type: ignore[method-assign]


# --------------------------------------------------------------------------- round trip


def test_split_then_undo_restores_labels_properties_and_edge_multiset_exactly(
    split_coordinator, graph, journal, pair, test_neo4j_repo
):
    repo = CorrelationRepository(test_neo4j_repo)
    before = _snapshot_graph(repo, pair["o"])
    assert before is not None

    split = _split(split_coordinator, pair)
    assert split["status"] == "split", split
    assert _exists(test_neo4j_repo, split["new_uuid"])
    assert _request(journal.get(split["op_id"]))["new_uuid"] == split["new_uuid"]

    undone = split_coordinator.undo_split(split["op_id"], execute=True)
    assert undone["status"] == "undone", undone
    assert journal.get(split["op_id"])["state"] == "REVERSED"
    assert not _exists(test_neo4j_repo, split["new_uuid"])

    after = _snapshot_graph(repo, pair["o"])
    assert after is not None
    assert after["labels"] == before["labels"], "labels must round-trip"
    before_props = {
        k: v for k, v in before["properties"].items()
        if k not in ms.SYSTEM_MANAGED_PROPERTIES
    }
    after_props = {
        k: v for k, v in after["properties"].items()
        if k not in ms.SYSTEM_MANAGED_PROPERTIES
    }
    assert after_props == before_props, "properties must round-trip exactly"
    assert _rel_multiset(after["relationships"]) == _rel_multiset(before["relationships"])


# --------------------------------------------------------------------------- changed between


def test_fact_citing_picked_episode_added_between_snapshot_and_statement_abstains(
    split_coordinator, graph, journal, pair, test_neo4j_repo, monkeypatch
):
    real_split_entity = graph.split_entity
    injected = {"done": False}

    def wrapped(**kwargs):
        if not injected["done"]:
            injected["done"] = True
            test_neo4j_repo.execute(
                """
                MATCH (o:Entity {uuid:$o}), (p:Entity {uuid:$p})
                CREATE (o)-[:RELATES_TO {uuid:$late, fact:'late addition',
                                          episodes:[$e1]}]->(p)
                """,
                params={
                    "o": pair["o"], "p": pair["p1"], "e1": pair["e1"],
                    "late": f"{pair['tag']}-late-fact",
                },
            )
        return real_split_entity(**kwargs)

    monkeypatch.setattr(graph, "split_entity", wrapped)

    result = _split(split_coordinator, pair)

    assert result["status"] == "refused", result
    assert result["reason"] == CHANGED
    split_row = _row_for_kind(list(journal.list_by_state("FAILED")), "ENTITY_SPLIT")
    new_uuid = _request(split_row)["new_uuid"]
    assert not _exists(test_neo4j_repo, new_uuid), "no N may be created on a refused split"
    assert _locks_for(journal, split_row["op_id"]) == [], "FAILED must release the locks"
    audit = test_neo4j_repo.execute(
        "MATCH (o:Entity {uuid:$o}) RETURN o.split_audit AS a", params={"o": pair["o"]}
    )
    assert not (audit and audit[0]["a"])


# --------------------------------------------------------------------------- merge ban


def test_automatic_merge_of_split_pair_refused_before_and_after_split_commit(
    split_coordinator, merger, graph, journal, pair, test_neo4j_repo, monkeypatch
):
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "on")
    _crash_before_commit(
        journal, lambda: _split(split_coordinator, pair)
    )
    split_row = _row_for_kind(
        list(journal.list_by_state("PREPARED")), "ENTITY_SPLIT"
    )
    new_uuid = _request(split_row)["new_uuid"]
    assert _exists(test_neo4j_repo, new_uuid), "statement landed before the crash"

    during = merger.merge(survivor_uuid=pair["o"], absorbed_uuid=new_uuid, similarity=0.97)
    assert during["merged"] == 0 and during["reason"] == me.KEPT_SEPARATE, during
    assert _exists(test_neo4j_repo, new_uuid), "a refused automatic merge changed the graph"

    outcome, diag = split_coordinator.replay_prepared_row(
        split_row, owner_token=split_row["owner_token"]
    )
    assert outcome == "REPLAYED", diag
    assert journal.get(split_row["op_id"])["state"] == "COMMITTED"

    after = merger.merge(survivor_uuid=pair["o"], absorbed_uuid=new_uuid, similarity=0.97)
    assert after["merged"] == 0 and after["reason"] == me.KEPT_SEPARATE, after
    assert _exists(test_neo4j_repo, new_uuid)


# --------------------------------------------------------------------------- dispatcher replay


def test_split_crash_after_prepare_replays_through_dispatcher(
    split_coordinator, journal, pair, test_neo4j_repo, monkeypatch
):
    _crash_after_prepare(
        split_coordinator, monkeypatch, lambda: _split(split_coordinator, pair)
    )
    row = _row_for_kind(list(journal.list_by_state("PREPARED")), "ENTITY_SPLIT")
    new_uuid = _request(row)["new_uuid"]
    assert not _exists(test_neo4j_repo, new_uuid)
    _bury_writer(journal)

    run = _replay_through_dispatcher(split_coordinator, journal)

    assert journal.get(row["op_id"])["state"] == "COMMITTED", run.as_dict()
    assert _exists(test_neo4j_repo, new_uuid), "replay did not apply the split"
    assert _locks_for(journal, row["op_id"]) == []


def test_split_crash_before_commit_replays_without_second_statement(
    split_coordinator, graph, journal, pair, test_neo4j_repo, monkeypatch
):
    calls = {"n": 0}
    real = graph.split_entity

    def counted(**kwargs):
        calls["n"] += 1
        return real(**kwargs)

    monkeypatch.setattr(graph, "split_entity", counted)
    _crash_before_commit(journal, lambda: _split(split_coordinator, pair))
    row = _row_for_kind(list(journal.list_by_state("PREPARED")), "ENTITY_SPLIT")
    new_uuid = _request(row)["new_uuid"]
    assert calls["n"] == 1 and _exists(test_neo4j_repo, new_uuid)
    _bury_writer(journal)

    run = _replay_through_dispatcher(split_coordinator, journal)

    assert journal.get(row["op_id"])["state"] == "COMMITTED", run.as_dict()
    assert calls["n"] == 1, "an after-state replay must not send the statement again"
    assert _exists(test_neo4j_repo, new_uuid)


def test_undo_crash_after_prepare_replays_through_dispatcher(
    split_coordinator, journal, pair, test_neo4j_repo, monkeypatch
):
    split = _split(split_coordinator, pair)
    assert split["status"] == "split", split
    _crash_after_prepare(
        split_coordinator,
        monkeypatch,
        lambda: split_coordinator.undo_split(split["op_id"], execute=True),
    )
    row = _row_for_kind(list(journal.list_by_state("PREPARED")), "ENTITY_SPLIT_UNDO")
    assert _exists(test_neo4j_repo, split["new_uuid"])
    _bury_writer(journal)

    run = _replay_through_dispatcher(split_coordinator, journal)

    assert journal.get(row["op_id"])["state"] == "COMMITTED", run.as_dict()
    assert journal.get(split["op_id"])["state"] == "REVERSED"
    assert not _exists(test_neo4j_repo, split["new_uuid"])


def test_undo_crash_before_commit_replays_without_second_statement(
    split_coordinator, graph, journal, pair, test_neo4j_repo, monkeypatch
):
    split = _split(split_coordinator, pair)
    assert split["status"] == "split", split
    calls = {"n": 0}
    real = graph.undo_split_entity

    def counted(**kwargs):
        calls["n"] += 1
        return real(**kwargs)

    monkeypatch.setattr(graph, "undo_split_entity", counted)
    _crash_before_commit(
        journal, lambda: split_coordinator.undo_split(split["op_id"], execute=True)
    )
    row = _row_for_kind(list(journal.list_by_state("PREPARED")), "ENTITY_SPLIT_UNDO")
    assert calls["n"] == 1 and not _exists(test_neo4j_repo, split["new_uuid"])
    _bury_writer(journal)

    run = _replay_through_dispatcher(split_coordinator, journal)

    assert journal.get(row["op_id"])["state"] == "COMMITTED", run.as_dict()
    assert journal.get(split["op_id"])["state"] == "REVERSED"
    assert calls["n"] == 1, "an after-state replay must not send the undo statement again"


# --------------------------------------------------------------------------- undo preservation


def test_fact_expired_on_new_node_stays_expired_after_undo(
    split_coordinator, journal, pair, test_neo4j_repo
):
    split = _split(split_coordinator, pair)
    assert split["status"] == "split", split
    fact_uuid = pair["f1"]
    test_neo4j_repo.execute(
        """
        MATCH (n:Entity {uuid:$n})-[f:RELATES_TO {uuid:$f}]->()
        SET f.expired_at = datetime('2020-01-01T00:00:00Z'),
            f.invalid_at = datetime('2020-01-01T00:00:00Z')
        """,
        params={"n": split["new_uuid"], "f": fact_uuid},
    )

    result = split_coordinator.undo_split(split["op_id"], execute=True)

    assert result["status"] == "undone", result
    rows = test_neo4j_repo.execute(
        "MATCH (o:Entity {uuid:$o})-[f:RELATES_TO {uuid:$f}]-() "
        "RETURN f.expired_at IS NOT NULL AS expired, f.invalid_at IS NOT NULL AS invalid",
        params={"o": pair["o"], "f": fact_uuid},
    )
    assert rows and bool(rows[0]["expired"]) and bool(rows[0]["invalid"])


def test_fact_deleted_from_new_node_does_not_return_after_undo(
    split_coordinator, journal, pair, test_neo4j_repo
):
    split = _split(split_coordinator, pair)
    assert split["status"] == "split", split
    fact_uuid = pair["f1"]
    test_neo4j_repo.execute(
        "MATCH (n:Entity {uuid:$n})-[f:RELATES_TO {uuid:$f}]->() DELETE f",
        params={"n": split["new_uuid"], "f": fact_uuid},
    )

    result = split_coordinator.undo_split(split["op_id"], execute=True)

    assert result["status"] == "undone", result
    rows = test_neo4j_repo.execute(
        "MATCH (o:Entity {uuid:$o})-[f:RELATES_TO {uuid:$f}]-() RETURN count(f) AS c",
        params={"o": pair["o"], "f": fact_uuid},
    )
    assert int(rows[0]["c"]) == 0, "a fact deleted from N must not be recreated by undo"


# --------------------------------------------------------------------------- undo blockers


def test_new_gaining_a_mention_refuses_undo_and_changes_nothing(
    split_coordinator, journal, pair, test_neo4j_repo
):
    split = _split(split_coordinator, pair)
    assert split["status"] == "split", split
    test_neo4j_repo.execute(
        "MATCH (e:Episodic {uuid:$e}), (n:Entity {uuid:$n}) CREATE (e)-[:MENTIONS]->(n)",
        params={"e": pair["e3"], "n": split["new_uuid"]},
    )
    new_uuid = split["new_uuid"]
    before_rows = len(journal.list_by_state("PREPARED", limit=100))

    result = split_coordinator.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused" and result["reason"] == UNDO_BLOCKED, result
    assert _exists(test_neo4j_repo, new_uuid)
    assert _exists(test_neo4j_repo, pair["o"])
    assert len(journal.list_by_state("PREPARED", limit=100)) == before_rows
    assert journal.get(split["op_id"])["state"] == "COMMITTED"


def test_new_gaining_a_fact_refuses_undo_and_changes_nothing(
    split_coordinator, journal, pair, test_neo4j_repo
):
    split = _split(split_coordinator, pair)
    assert split["status"] == "split", split
    test_neo4j_repo.execute(
        """
        MATCH (n:Entity {uuid:$n}), (p:Entity {uuid:$p})
        CREATE (n)-[:RELATES_TO {uuid:$extra, fact:'added after split',
                                  episodes:[$e1]}]->(p)
        """,
        params={
            "n": split["new_uuid"], "p": pair["p1"], "e1": pair["e1"],
            "extra": f"{pair['tag']}-extra-fact",
        },
    )

    result = split_coordinator.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused" and result["reason"] == UNDO_BLOCKED, result
    rows = test_neo4j_repo.execute(
        "MATCH (n:Entity {uuid:$n})-[f:RELATES_TO {uuid:$f}]->() RETURN count(f) AS c",
        params={"n": split["new_uuid"], "f": f"{pair['tag']}-extra-fact"},
    )
    assert int(rows[0]["c"]) == 1
    assert _exists(test_neo4j_repo, split["new_uuid"])


def test_original_regaining_a_mention_from_a_picked_episode_refuses_undo(
    split_coordinator, journal, pair, test_neo4j_repo
):
    split = _split(split_coordinator, pair)
    assert split["status"] == "split", split
    test_neo4j_repo.execute(
        "MATCH (e:Episodic {uuid:$e}), (o:Entity {uuid:$o}) CREATE (e)-[:MENTIONS]->(o)",
        params={"e": pair["e1"], "o": pair["o"]},
    )

    result = split_coordinator.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused" and result["reason"] == UNDO_BLOCKED, result
    rows = test_neo4j_repo.execute(
        "MATCH (e:Episodic {uuid:$e})-[m:MENTIONS]->(o:Entity {uuid:$o}) RETURN count(m) AS c",
        params={"e": pair["e1"], "o": pair["o"]},
    )
    assert int(rows[0]["c"]) == 1
    assert _exists(test_neo4j_repo, split["new_uuid"])


# --------------------------------------------------------------------------- erasure fence


def test_erasure_of_original_and_new_refused_while_split_prepared_then_undo_after_erase(
    split_coordinator, erasure, journal, pair, test_neo4j_repo, monkeypatch
):
    _crash_after_prepare(
        split_coordinator, monkeypatch, lambda: _split(split_coordinator, pair)
    )
    row = _row_for_kind(list(journal.list_by_state("PREPARED")), "ENTITY_SPLIT")
    new_uuid = _request(row)["new_uuid"]

    out_o = erasure.erase_memory(pair["o"])
    out_n = erasure.erase_memory(new_uuid)
    assert out_o["reason"] == "prepare_failed", out_o
    assert out_n["reason"] == "prepare_failed", out_n
    with sqlite3.connect(journal.db_path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM graph_operations WHERE operation_kind = 'EXPLICIT_ERASURE'"
        ).fetchone()[0]
    assert count == 0, "a refused erase must not journal a row"

    outcome, diag = split_coordinator.replay_prepared_row(
        row, owner_token=row["owner_token"]
    )
    assert outcome == "REPLAYED", diag
    assert journal.get(row["op_id"])["state"] == "COMMITTED"
    assert _exists(test_neo4j_repo, new_uuid)

    erased = erasure.erase_memory(pair["e2"])
    assert erased["reason"] == "erased", erased
    snapshot = journal.get(row["op_id"])["before_snapshot_json"]
    assert snapshot in (None, ""), "erasure of a picked episode must clear the split snapshot"

    # The erase flags the entity whose text drew on e2; no copy may touch it until it is rewritten.
    waiting = split_coordinator.undo_split(row["op_id"], execute=True)
    assert waiting["status"] == "refused", waiting
    assert waiting["details"]["fence_reason"] == "source_rederive_pending", waiting
    assert journal.get(row["op_id"])["state"] == "COMMITTED"
    assert _exists(test_neo4j_repo, new_uuid)

    # What the re-derive job leaves behind once it has rewritten the text.
    test_neo4j_repo.execute(
        "MATCH (x:Entity) WHERE x.uuid IN $uuids REMOVE x.rederive_pending",
        params={"uuids": [pair["o"], new_uuid]},
    )
    undone = split_coordinator.undo_split(row["op_id"], execute=True)
    assert undone["status"] == "undone", undone
    assert journal.get(row["op_id"])["state"] == "REVERSED"
    assert not _exists(test_neo4j_repo, new_uuid)
    assert _exists(test_neo4j_repo, pair["o"])


# --------------------------------------------------------------------------- unit 5b: scalar hook


def _turn(test_neo4j_repo, *, tag, turn_id, admitted_by):
    """One TurnEvidence admitted by each listed Episodic.

    The admitting Episodic is also a finalized anchor: a scalar View fold names the admitting
    Episodic (not the turn) as the claim's contributor, and an Episodic admitted on several turns
    -- as e1 is here for a both-sided claim -- is refused as ambiguous through ADMITTED_ON alone.
    """
    for episode in admitted_by:
        test_neo4j_repo.execute(
            """
            MERGE (t:TurnEvidence {turn_id: $t})
            ON CREATE SET t.namespace = 'default', t.evidence_finalized = true,
                          t.evidence_generation = 0, t.test_tag = $tag
            WITH t
            MATCH (e:Episodic {uuid: $e})
            MERGE (e)-[:ADMITTED_ON]->(t)
            SET e.evidence_finalized = true, e.evidence_generation = 0
            """,
            params={"t": turn_id, "tag": tag, "e": episode},
        )


def _ground_claim_episode(test_neo4j_repo, *, tag, episode_uuid):
    """One finalized :TurnEvidence behind a claim's :Episodic anchor, idempotent per episode.

    Mirrors ``_claim`` in tests/test_scalar_split_live.py: the scalar View gate only accepts a
    finalized contributor, so the :Episodic a claim cites reaches one over a single ADMITTED_ON
    edge. Claims sharing an episode share that one turn -- two turns on one Episodic anchor are
    refused as ambiguous. A turn-id anchor grounds directly, so no Episodic matches and nothing
    is written.
    """
    test_neo4j_repo.execute(
        """
        MATCH (e:Episodic {uuid: $ep})
        MERGE (t:TurnEvidence {turn_id: $turn})
        ON CREATE SET t.namespace = 'default', t.evidence_finalized = true,
                      t.evidence_generation = 0, t.test_tag = $tag
        MERGE (e)-[:ADMITTED_ON]->(t)
        """,
        params={"ep": episode_uuid, "turn": f"{episode_uuid}-turn", "tag": tag},
    )


def _seed_claim(
    test_neo4j_repo, *, tag, aid, subject, source_key, episode_uuid,
    attribute="owned", value=5,
):
    """One :TypedAssertion owned by ``subject`` and grounded on ``episode_uuid``."""
    _ground_claim_episode(test_neo4j_repo, tag=tag, episode_uuid=episode_uuid)
    test_neo4j_repo.execute(
        """
        MATCH (s:Entity {uuid: $subject})
        CREATE (a:TypedAssertion {
            assertion_id: $id, subject_uuid: $subject, subject_display: $subject,
            attribute: $attr, scope: '', value_kind: 'count', unit: '',
            operation: 'absolute', value: $value, value_json: $value_json,
            stated_span: 'claim', span_start: 0, span_end: 1,
            valid_at: datetime('2026-07-01T00:00:00+00:00'),
            learned_at: datetime('2026-07-01T00:00:00+00:00'),
            evidence_tier: 'user', perceiver_version: 'v1', episode_uuid: $ep,
            namespace: 'default', group_id: 'default', test_tag: $tag,
            superseded: false, binding_pending: false,
            source_key: $sk, claim_key: 'ck-' + $sk,
            projection_pending: false, count_object: 'model kit', count_item: '',
            count_action: ''
        })
        CREATE (s)-[:HAS_ASSERTION]->(a)
        MERGE (h:TypedAssertionHead {source_key: $sk})
        ON CREATE SET h.subject_uuid = $subject, h.namespace = 'default',
                      h.group_id = 'default', h.test_tag = $tag
        """,
        params={
            "id": aid, "subject": subject, "attr": attribute, "value": value,
            "value_json": str(value), "ep": episode_uuid, "tag": tag, "sk": source_key,
        },
    )


def _claim_subject(test_neo4j_repo, aid):
    rows = test_neo4j_repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $id}) RETURN a.subject_uuid AS s",
        params={"id": aid},
    )
    return str(rows[0]["s"]) if rows else None


def _scalar_coordinator(graph, journal, decisions, test_neo4j_repo):
    from menhir.infrastructure.typed_assertion_repository import (
        TypedAssertionRepository,
    )
    from menhir.services.scalar_state_service import ScalarStateService

    service = ScalarStateService(TypedAssertionRepository(test_neo4j_repo), graph)
    return SplitCoordinator(
        graph_adapter=graph, journal=journal, decisions=decisions, scalar_state=service)


def test_5b_e_live_undo_allows_the_splits_rebound_claim_edges_and_returns_claims_to_original(
    graph, journal, decisions, pair, test_neo4j_repo
):
    tag = pair["tag"]
    key = f"{tag}-k1"
    aid = f"{tag}-a1"
    _seed_claim(test_neo4j_repo, tag=tag, aid=aid, subject=pair["o"], source_key=key,
                episode_uuid=pair["e1"])
    coord = _scalar_coordinator(graph, journal, decisions, test_neo4j_repo)

    result = _split(coord, pair)

    assert result["status"] == "split", result
    assert result["scalar_state"] == "complete"
    assert result["moved_source_keys"] == [key]
    assert _claim_subject(test_neo4j_repo, aid) == result["new_uuid"]

    preview = coord.undo_split(result["op_id"], execute=False)
    assert preview["status"] == "preview", preview                       # claim edge allowed now
    assert preview["rebound_source_keys"] == [key]

    undone = coord.undo_split(result["op_id"], execute=True)

    assert undone["status"] == "undone", undone
    assert undone["scalar_state"] == "complete"
    assert undone["counts"]["assertion_links_removed"] == 1
    assert _claim_subject(test_neo4j_repo, aid) == pair["o"]
    assert not _exists(test_neo4j_repo, result["new_uuid"])


def test_5b_e_live_extra_claim_on_new_with_another_source_key_still_refuses_the_undo(
    graph, journal, decisions, pair, test_neo4j_repo
):
    tag = pair["tag"]
    _seed_claim(test_neo4j_repo, tag=tag, aid=f"{tag}-a1", subject=pair["o"],
                source_key=f"{tag}-k1", episode_uuid=pair["e1"])
    coord = _scalar_coordinator(graph, journal, decisions, test_neo4j_repo)
    result = _split(coord, pair)
    assert result["status"] == "split", result
    assert result["scalar_state"] == "complete"
    _seed_claim(test_neo4j_repo, tag=tag, aid=f"{tag}-extra", subject=result["new_uuid"],
                source_key=f"{tag}-k2", episode_uuid=pair["e1"])

    refused = coord.undo_split(result["op_id"], execute=True)

    assert refused["status"] == "refused" and refused["reason"] == UNDO_BLOCKED, refused
    assert {"reason": "new_assertion", "uuids": [f"{tag}-k2"]} in \
        refused["details"]["blockers"]
    assert _exists(test_neo4j_repo, result["new_uuid"])
    assert _claim_subject(test_neo4j_repo, f"{tag}-extra") == result["new_uuid"]


def test_5b_i_live_turn_grounded_claim_moves_and_both_sided_claim_stays_listed(
    graph, journal, decisions, pair, test_neo4j_repo
):
    tag = pair["tag"]
    _turn(test_neo4j_repo, tag=tag, turn_id=f"{tag}-t-move", admitted_by=[pair["e1"]])
    _turn(test_neo4j_repo, tag=tag, turn_id=f"{tag}-t-both",
          admitted_by=[pair["e1"], pair["e3"]])
    _seed_claim(test_neo4j_repo, tag=tag, aid=f"{tag}-a-move", subject=pair["o"],
                source_key=f"{tag}-k-move", episode_uuid=f"{tag}-t-move")
    _seed_claim(test_neo4j_repo, tag=tag, aid=f"{tag}-a-both", subject=pair["o"],
                source_key=f"{tag}-k-both", episode_uuid=f"{tag}-t-both")
    coord = _scalar_coordinator(graph, journal, decisions, test_neo4j_repo)

    result = _split(coord, pair)

    assert result["status"] == "split", result
    assert result["moved_source_keys"] == [f"{tag}-k-move"]
    assert result["assertions_citing_both"] == [f"{tag}-k-both"]     # stays on O, listed
    assert result["counts"]["assertions_moving"] == 1
    assert result["counts"]["assertions_citing_both"] == 1
    assert result["scalar_state"] == "complete"
    assert _claim_subject(test_neo4j_repo, f"{tag}-a-move") == result["new_uuid"]
    assert _claim_subject(test_neo4j_repo, f"{tag}-a-both") == pair["o"]
