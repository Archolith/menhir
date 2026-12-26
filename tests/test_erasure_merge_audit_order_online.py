"""#904 online: a memory's merge lineage is scrubbed before the delete cascade strips it.

Erasing a memory first tombstones the ``merge_audit`` entries that name it, and records the
absorbed ids they report, so the SQLite ``merge_audit`` and ``memory_revisions`` rows of merged-away
entities are purged even though the cascade removes the graph entries. Both engines, real merges,
real SQLite; the graphs start empty and are thrown away.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid as uuidlib
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import McpTelemetryStore, telemetry_store
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.unmerge_coordinator import UnmergeCoordinator
from tests._erasure_canary import (
    Hit,
    find_markers,
    graph_records,
    new_canary,
    sqlite_hits,
)
from tests._falkor_indexes import build_installed_indexes
from tests.erasure_retry_claim import claim_for_retry

pytestmark = [pytest.mark.online]


class _Rig:
    """Two-engine graph plus the real coordinator over the test sidecar."""

    def __init__(self, repo: Any) -> None:
        self.repo = repo
        self.ns = f"merge-audit-order-{uuidlib.uuid4().hex[:8]}"
        self.db = Path(telemetry_store.db_path)
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=GraphOperationsJournal(db_path=self.db),
            subjects=ErasureSubjectStore(db_path=self.db),
        )

    def erase(self, uid: str) -> dict[str, Any]:
        return self.coord.erase_memory(uid, caller_namespace=self.ns)

    def leaks(self, *canaries: str) -> list[Hit]:
        records = graph_records(self.repo)
        hits: list[Hit] = []
        for canary in canaries:
            hits.extend(find_markers(records, canary))
            hits.extend(sqlite_hits(self.db, canary))
        return hits

    def present(self, uid: str) -> bool:
        rows = self.repo.execute(
            "MATCH (n:Entity {uuid: $u}) RETURN count(n) AS found", params={"u": uid}
        )
        return bool(rows) and int(rows[0]["found"]) == 1


class _Chain(NamedTuple):
    memory: str
    a: str
    b: str
    survivor: str


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"))
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(
        tmp_path / "merge-audit-order.rdb", database="menhir_merge_audit_order_test"
    )
    try:
        build_installed_indexes(repo)
        yield _Rig(repo)
    finally:
        repo.close(force=True)


def _seed_memory(rig: _Rig, content: str = "a memory") -> str:
    uid = str(uuidlib.uuid4())
    rig.repo.execute(
        "CREATE (:Episodic {uuid: $u, name: $u, group_id: $ns, namespace: $ns, content: $c})",
        params={"u": uid, "ns": rig.ns, "c": content},
    )
    return uid


def _seed_entity(rig: _Rig, text: str) -> str:
    uid = str(uuidlib.uuid4())
    rig.repo.execute(
        """
        CREATE (:Entity {uuid: $u, name: $u, group_id: $ns, namespace: $ns,
                         scope: 'PERSISTENT', freshness: 'ACTIVE', source: 'codex',
                         summary: $text, content: $text,
                         created_at: '2026-01-01T00:00:00Z'})
        """,
        params={"u": uid, "ns": rig.ns, "text": text},
    )
    return uid


def _mention(rig: _Rig, memory: str, entity: str) -> None:
    rig.repo.execute(
        "MATCH (m:Episodic {uuid: $m}), (e:Entity {uuid: $e}) "
        "CREATE (m)-[:MENTIONS {uuid: $edge, group_id: $ns}]->(e)",
        params={"m": memory, "e": entity, "edge": str(uuidlib.uuid4()), "ns": rig.ns},
    )


def _merge(rig: _Rig, survivor: str, absorbed: str) -> None:
    out = rig.adapter.merge_entity(survivor, absorbed, similarity=0.99, read_epoch=0)
    assert out.get("merged") == 1, out


def _graph_merge_audit(rig: _Rig, entity: str) -> list[dict[str, Any]]:
    rows = rig.repo.execute(
        "MATCH (e:Entity {uuid: $u}) RETURN e.merge_audit AS audit",
        params={"u": entity},
    )
    entries = (rows[0]["audit"] or []) if rows else []
    return [json.loads(str(entry)) for entry in entries]


def _seed_chain(
    rig: _Rig, *, a_text: str, b_text: str, other_mentions_survivor: bool
) -> _Chain:
    """T mentions B; B merges into A; A merges into S; optionally another memory mentions S."""
    memory = _seed_memory(rig)
    b = _seed_entity(rig, b_text)
    a = _seed_entity(rig, a_text)
    survivor = _seed_entity(rig, "the survivor's own text")
    _mention(rig, memory, b)
    _merge(rig, a, b)
    _merge(rig, survivor, a)
    if other_mentions_survivor:
        _mention(rig, _seed_memory(rig, "another memory"), survivor)
    entries = _graph_merge_audit(rig, survivor)
    assert [entry.get("absorbed_uuid") for entry in entries] == [a, b], entries
    assert all(
        memory in (entry.get("mentioned_by_episodes") or []) for entry in entries
    ), entries
    return _Chain(memory, a, b, survivor)


def _record_revision(rig: _Rig, node_uuid: str, canary: str) -> None:
    McpTelemetryStore(db_path=rig.db).record_memory_revision(
        node_uuid=node_uuid,
        field="content",
        old_value=f"before {canary}",
        new_value=f"after {canary}",
        changed_by="ingest",
    )


def _merge_audit_snapshot(db: Path, survivor: str, absorbed: str) -> Any:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT snapshot_json FROM merge_audit WHERE survivor_uuid = ? AND absorbed_uuid = ?",
            (survivor, absorbed),
        ).fetchone()
    assert row is not None, (survivor, absorbed)
    return row[0]


def _revisions(db: Path, node_uuid: str) -> list[tuple[Any, Any]]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return list(
            conn.execute(
                "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
                (node_uuid,),
            )
        )


def _assert_history_gone(rig: _Rig, chain: _Chain, *canaries: str) -> None:
    assert rig.leaks(*canaries) == []
    assert _merge_audit_snapshot(rig.db, chain.a, chain.b) == ERASED_MARKER
    assert _merge_audit_snapshot(rig.db, chain.survivor, chain.a) == ERASED_MARKER


def test_erasing_the_memory_purges_both_merge_entries(rig: _Rig) -> None:
    canary_a = new_canary("A904")
    canary_b = new_canary("B904")
    chain = _seed_chain(
        rig,
        a_text=f"alpha keeps its own long text {canary_a} " + "padding " * 10,
        b_text=f"beta text {canary_b}",
        other_mentions_survivor=True,
    )
    _record_revision(rig, chain.a, canary_a)
    _record_revision(rig, chain.b, canary_b)

    out = rig.erase(chain.memory)

    assert out["reason"] == "erased", out
    assert out["derived"]["merge_audits_tombstoned"] == 2, out
    _assert_history_gone(rig, chain, canary_a, canary_b)
    assert _revisions(rig.db, chain.a) == [(None, None)]
    assert _revisions(rig.db, chain.b) == [(None, None)]
    assert rig.present(chain.survivor)


def test_erasing_the_memory_deletes_the_unshared_survivor(rig: _Rig) -> None:
    canary_a = new_canary("C904")
    canary_b = new_canary("D904")
    chain = _seed_chain(
        rig,
        a_text=f"alpha keeps its own long text {canary_a} " + "padding " * 10,
        b_text=f"beta text {canary_b}",
        other_mentions_survivor=False,
    )
    _record_revision(rig, chain.a, canary_a)
    _record_revision(rig, chain.b, canary_b)

    out = rig.erase(chain.memory)

    assert out["reason"] == "erased", out
    assert out["derived"]["merge_audits_tombstoned"] == 2, out
    assert not rig.present(chain.survivor)
    _assert_history_gone(rig, chain, canary_a, canary_b)
    assert _revisions(rig.db, chain.a) == [(None, None)]
    assert _revisions(rig.db, chain.b) == [(None, None)]


def test_erasing_the_survivor_purges_its_absorbed_entities_history(rig: _Rig) -> None:
    canary_a = new_canary("E904")
    canary_b = new_canary("F904")
    chain = _seed_chain(
        rig,
        a_text=f"alpha keeps its own long text {canary_a} " + "padding " * 10,
        b_text=f"beta text {canary_b}",
        other_mentions_survivor=True,
    )
    _record_revision(rig, chain.a, canary_a)
    _record_revision(rig, chain.b, canary_b)

    out = rig.erase(chain.survivor)

    assert out["reason"] == "erased", out
    assert out["derived"]["merge_audits_tombstoned"] == 2, out
    assert not rig.present(chain.survivor)
    _assert_history_gone(rig, chain, canary_a, canary_b)
    assert _revisions(rig.db, chain.a) == [(None, None)]
    assert _revisions(rig.db, chain.b) == [(None, None)]


def test_erasing_the_memory_purges_a_revision_keyed_only_by_a(rig: _Rig) -> None:
    canary = new_canary("G904")
    chain = _seed_chain(
        rig,
        a_text="alpha's own text",
        b_text="beta's own text",
        other_mentions_survivor=True,
    )
    _record_revision(rig, chain.a, canary)
    assert len(_revisions(rig.db, chain.a)) == 1
    assert {hit.where for hit in sqlite_hits(rig.db, canary)} == {"memory_revisions"}

    out = rig.erase(chain.memory)

    assert out["reason"] == "erased", out
    assert _revisions(rig.db, chain.a) == [(None, None)]
    assert rig.leaks(canary) == []


def _raw_merge_audit(rig: _Rig, entity: str) -> list[str]:
    """The survivor's merge_audit entries verbatim, unparsed."""
    rows = rig.repo.execute(
        "MATCH (e:Entity {uuid: $u}) RETURN e.merge_audit AS audit",
        params={"u": entity},
    )
    entries = (rows[0]["audit"] or []) if rows else []
    return [str(entry) for entry in entries]


def _hand_write_merge_audit(rig: _Rig, entity: str, entry: str) -> None:
    rig.repo.execute(
        "MATCH (e:Entity {uuid: $u}) SET e.merge_audit = [$entry]",
        params={"u": entity, "entry": entry},
    )


def _seed_foreign_entity(rig: _Rig, namespace: str, text: str) -> str:
    uid = str(uuidlib.uuid4())
    rig.repo.execute(
        """
        CREATE (:Entity {uuid: $u, name: $u, group_id: $ns, namespace: $ns,
                         scope: 'PERSISTENT', freshness: 'ACTIVE', source: 'codex',
                         summary: $text, content: $text,
                         created_at: '2026-01-01T00:00:00Z'})
        """,
        params={"u": uid, "ns": namespace, "text": text},
    )
    return uid


def _erasure_subject_values(db: Path, subject_value: str) -> list[str]:
    """The ``subject_value`` of every erasure_subjects row naming *subject_value*."""
    with contextlib.closing(sqlite3.connect(db)) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'erasure_subjects'"
        ).fetchone()
        if exists is None:
            return []
        return [
            str(row[0])
            for row in conn.execute(
                "SELECT subject_value FROM erasure_subjects WHERE subject_value = ?",
                (subject_value,),
            )
        ]


def _merge_then_unmerge(rig: _Rig, survivor: str, absorbed: str) -> None:
    """The real journalled merge and its real exact unmerge, leaving the absorbed node live."""
    journal = GraphOperationsJournal(db_path=rig.db)
    merged = MergeCoordinator(graph_adapter=rig.adapter, journal=journal).merge(
        survivor_uuid=survivor, absorbed_uuid=absorbed, similarity=0.97
    )
    assert merged.get("merged") == 1, merged
    restored = UnmergeCoordinator(graph_adapter=rig.adapter, journal=journal).unmerge(
        merged["op_id"]
    )
    assert restored.get("restored") == 1, restored


def test_a_hit_that_only_names_the_survivors_own_episodes_reports_no_absorbed_id(
    rig: _Rig,
) -> None:
    """T mentions S before U merges into S, so T is only in survivor_episodes_before."""
    canary = new_canary("H904")
    memory = _seed_memory(rig, "the memory that is erased")
    other = _seed_memory(rig, "another memory")
    absorbed = _seed_entity(rig, "the absorbed entity's text")
    survivor = _seed_entity(rig, "the survivor's own text")
    _mention(rig, memory, survivor)
    _mention(rig, other, absorbed)
    _merge(rig, survivor, absorbed)
    entries = _graph_merge_audit(rig, survivor)
    assert [entry.get("mentioned_by_episodes") for entry in entries] == [[other]], entries
    assert [entry.get("survivor_episodes_before") for entry in entries] == [[memory]], entries
    _record_revision(rig, absorbed, canary)
    assert len(_revisions(rig.db, absorbed)) == 1

    out = rig.erase(memory)

    assert out["reason"] == "erased", out
    assert rig.present(survivor)
    assert _revisions(rig.db, absorbed) == [(f"before {canary}", f"after {canary}")]
    assert _erasure_subject_values(rig.db, absorbed) == []


def _hand_write_merged_from(rig: _Rig, entity: str, absorbed: str) -> None:
    rig.repo.execute(
        "MATCH (s:Entity {uuid: $u}) SET s.merged_from = [$absorbed]",
        params={"u": entity, "absorbed": absorbed},
    )


def test_erasing_the_survivor_keeps_an_unmerged_entitys_revision(rig: _Rig) -> None:
    """A merged-then-unmerged entity is live again: a stale merged_from naming it records nothing."""
    canary = new_canary("I904")
    survivor = _seed_entity(rig, "the survivor's own text")
    absorbed = _seed_entity(rig, "the entity merged and then unmerged")
    _merge_then_unmerge(rig, survivor, absorbed)
    assert rig.present(absorbed)
    _hand_write_merged_from(rig, survivor, absorbed)
    _mention(rig, _seed_memory(rig, "another memory"), absorbed)
    _record_revision(rig, absorbed, canary)
    assert len(_revisions(rig.db, absorbed)) == 1

    out = rig.erase(survivor)

    assert out["reason"] == "erased", out
    assert rig.present(absorbed)
    assert _revisions(rig.db, absorbed) == [(f"before {canary}", f"after {canary}")]
    assert _erasure_subject_values(rig.db, absorbed) == []


def test_erasing_the_survivor_keeps_an_unmerged_entitys_own_merge_history(rig: _Rig) -> None:
    """B -> A -> S, then A is unmerged: S still lists B, but B's history belongs to live A."""
    canary = new_canary("J904")
    b = _seed_entity(rig, "the entity merged into A")
    a = _seed_entity(rig, "the entity merged into S and then unmerged")
    survivor = _seed_entity(rig, "the survivor's own text")
    _mention(rig, _seed_memory(rig, "another memory"), a)
    _merge(rig, a, b)
    _merge_then_unmerge(rig, survivor, a)
    lineage = rig.repo.execute(
        "MATCH (s:Entity {uuid: $u}) RETURN s.merged_from AS ids", params={"u": survivor}
    )
    assert lineage[0]["ids"] == [b], lineage
    _record_revision(rig, b, canary)

    out = rig.erase(survivor)

    assert out["reason"] == "erased", out
    assert rig.present(a)
    assert _revisions(rig.db, b) == [(f"before {canary}", f"after {canary}")]
    assert _merge_audit_snapshot(rig.db, a, b) != ERASED_MARKER
    assert _erasure_subject_values(rig.db, b) == []


def test_an_id_only_in_merged_from_is_purged_on_a_real_engine(rig: _Rig) -> None:
    """No entry explains the id and no live entity lists it: the receipt-only write reports it."""
    canary = new_canary("K904")
    survivor = _seed_entity(rig, "the survivor's own text")
    gone = str(uuidlib.uuid4())
    _hand_write_merged_from(rig, survivor, gone)
    _record_revision(rig, gone, canary)

    out = rig.erase(survivor)

    assert out["reason"] == "erased", out
    assert rig.leaks(canary) == []


def test_an_unparseable_merge_audit_entry_is_reported_once_as_incomplete(rig: _Rig) -> None:
    """Both passes meet the same unreadable entry: counted once, left exactly in place."""
    memory = _seed_memory(rig, "the memory that is erased")
    survivor = _seed_entity(rig, "the survivor's own text")
    _mention(rig, _seed_memory(rig, "another memory"), survivor)
    entry = f"hand-written merge note naming episode {memory} -- not JSON"
    _hand_write_merge_audit(rig, survivor, entry)

    out = rig.erase(memory)

    assert out["reason"] == "erased_incomplete", out
    assert out["derived"]["merge_audits_unscrubbed"] == 1, out
    assert rig.present(survivor)
    assert _raw_merge_audit(rig, survivor) == [entry]


def test_an_entity_in_another_namespace_keeps_its_merge_audit(rig: _Rig) -> None:
    """The scrub is scoped to the erased namespace, so a foreign survivor is never touched."""
    memory = _seed_memory(rig, "the memory that is erased")
    foreign = _seed_foreign_entity(rig, f"{rig.ns}-other", "a foreign entity's text")
    entry = json.dumps({
        "absorbed_uuid": str(uuidlib.uuid4()),
        "survivor_uuid": foreign,
        "mentioned_by_episodes": [memory],
        "survivor_episodes_before": [],
    })
    _hand_write_merge_audit(rig, foreign, entry)

    out = rig.erase(memory)

    assert out["reason"] == "erased", out
    assert rig.present(foreign)
    assert _raw_merge_audit(rig, foreign) == [entry]


def _episodic_count(rig: _Rig, uid: str) -> int:
    rows = rig.repo.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN count(n) AS found", params={"u": uid}
    )
    return int(rows[0]["found"]) if rows else 0


def _crashed_erasure_id(rig: _Rig, target_uuid: str) -> str:
    """The single PREPARED erasure row a crashed erase of *target_uuid* left behind."""
    with contextlib.closing(sqlite3.connect(rig.db)) as conn:
        rows = conn.execute(
            "SELECT op_id, state FROM graph_operations WHERE target_uuid = ?",
            (target_uuid,),
        ).fetchall()
    assert len(rows) == 1, rows
    op_id, state = rows[0]
    assert state == "PREPARED", rows
    return str(op_id)


def _retry_crashed_erasure(rig: _Rig, op_id: str) -> str:
    """Replay a crashed memory erase as its retry does: claim the ended row, then replay it."""
    journal = rig.coord.journal
    claim_for_retry(journal)
    row = journal.get(op_id)
    assert row is not None, op_id
    outcome, _ = rig.coord.replay_prepared_row(row, owner_token=row["owner_token"])
    return outcome


def test_a_crash_before_the_delete_cascade_still_purges_on_retry(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary_a = new_canary("J904")
    canary_b = new_canary("K904")
    chain = _seed_chain(
        rig,
        a_text=f"alpha keeps its own long text {canary_a} " + "padding " * 10,
        b_text=f"beta text {canary_b}",
        other_mentions_survivor=True,
    )
    _record_revision(rig, chain.a, canary_a)
    _record_revision(rig, chain.b, canary_b)
    real = rig.adapter.delete_memory_detailed

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected crash before the delete cascade")

    monkeypatch.setattr(rig.adapter, "delete_memory_detailed", fail)
    with pytest.raises(RuntimeError, match="injected crash before the delete cascade"):
        rig.erase(chain.memory)
    op_id = _crashed_erasure_id(rig, chain.memory)
    assert _episodic_count(rig, chain.memory) == 1
    assert _revisions(rig.db, chain.a) == [(f"before {canary_a}", f"after {canary_a}")]
    assert _revisions(rig.db, chain.b) == [(f"before {canary_b}", f"after {canary_b}")]

    monkeypatch.setattr(rig.adapter, "delete_memory_detailed", real)
    assert _retry_crashed_erasure(rig, op_id) == "REPLAYED"

    _assert_history_gone(rig, chain, canary_a, canary_b)
    assert _revisions(rig.db, chain.a) == [(None, None)]
    assert _revisions(rig.db, chain.b) == [(None, None)]
    assert rig.present(chain.survivor)


def test_a_crash_after_the_merge_audit_tombstones_still_purges_on_retry(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary_a = new_canary("N904")
    canary_b = new_canary("O904")
    chain = _seed_chain(
        rig,
        a_text=f"alpha keeps its own long text {canary_a} " + "padding " * 10,
        b_text=f"beta text {canary_b}",
        other_mentions_survivor=True,
    )
    _record_revision(rig, chain.a, canary_a)
    _record_revision(rig, chain.b, canary_b)
    real = rig.adapter.scrub_merge_audit_before_erase

    def fail(*args: Any, **kwargs: Any) -> Any:
        real(*args, **kwargs)
        raise RuntimeError("injected crash after the merge-audit tombstones")

    monkeypatch.setattr(rig.adapter, "scrub_merge_audit_before_erase", fail)
    with pytest.raises(RuntimeError, match="injected crash after the merge-audit tombstones"):
        rig.erase(chain.memory)
    op_id = _crashed_erasure_id(rig, chain.memory)
    assert _episodic_count(rig, chain.memory) == 1
    assert _revisions(rig.db, chain.a) == [(f"before {canary_a}", f"after {canary_a}")]
    assert _revisions(rig.db, chain.b) == [(f"before {canary_b}", f"after {canary_b}")]
    tombstoned = _graph_merge_audit(rig, chain.survivor)
    assert [entry.get("absorbed_uuid") for entry in tombstoned] == [chain.a, chain.b], tombstoned
    assert all(entry.get("erased") is True for entry in tombstoned), tombstoned

    monkeypatch.setattr(rig.adapter, "scrub_merge_audit_before_erase", real)
    assert _retry_crashed_erasure(rig, op_id) == "REPLAYED"

    _assert_history_gone(rig, chain, canary_a, canary_b)
    assert _revisions(rig.db, chain.a) == [(None, None)]
    assert _revisions(rig.db, chain.b) == [(None, None)]
    assert rig.present(chain.survivor)


def test_a_crash_after_the_delete_cascade_still_purges_on_retry(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary_a = new_canary("L904")
    canary_b = new_canary("M904")
    chain = _seed_chain(
        rig,
        a_text=f"alpha keeps its own long text {canary_a} " + "padding " * 10,
        b_text=f"beta text {canary_b}",
        other_mentions_survivor=True,
    )
    _record_revision(rig, chain.a, canary_a)
    _record_revision(rig, chain.b, canary_b)
    real = rig.adapter.scrub_merge_audit_for_episodes

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected crash after the delete cascade")

    monkeypatch.setattr(rig.adapter, "scrub_merge_audit_for_episodes", fail)
    with pytest.raises(RuntimeError, match="injected crash after the delete cascade"):
        rig.erase(chain.memory)
    op_id = _crashed_erasure_id(rig, chain.memory)
    assert _episodic_count(rig, chain.memory) == 0
    assert _revisions(rig.db, chain.a) == [(f"before {canary_a}", f"after {canary_a}")]
    assert _revisions(rig.db, chain.b) == [(f"before {canary_b}", f"after {canary_b}")]

    monkeypatch.setattr(rig.adapter, "scrub_merge_audit_for_episodes", real)
    assert _retry_crashed_erasure(rig, op_id) == "REPLAYED"

    _assert_history_gone(rig, chain, canary_a, canary_b)
    assert _revisions(rig.db, chain.a) == [(None, None)]
    assert _revisions(rig.db, chain.b) == [(None, None)]
    assert rig.present(chain.survivor)
