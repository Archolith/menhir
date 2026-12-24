"""ADR 0028 step 3 counterexamples on both engines: an erase between a merge or undo reading its
text and writing it must leave the graph as the erase left it."""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.saga_reconcile_outcomes import CLOSED_UNAPPLIED
from menhir.services.unmerge_coordinator import (
    UNMERGE_REFUSED_BY_ERASE,
    UnmergeCoordinator,
)

pytestmark = pytest.mark.online


class Crash(BaseException):
    """The process dies before the graph write: nothing settles the row."""


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "merge-undo-fence.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def case(store: Any, tmp_path: Path) -> Iterator[SimpleNamespace]:
    tag = f"mu-{uuidlib.uuid4().hex[:8]}"
    ns = f"{tag}-ns"
    ids = {key: f"{tag}-{key}" for key in ("s", "a", "p", "fact")}
    node = (
        "namespace: $ns, group_id: $ns, freshness: 'ACTIVE', scope: 'PERSISTENT', "
        "source: 'codex', created_at: '2026-01-01T00:00:00Z'"
    )
    store.execute(
        f"""
        CREATE (:Entity {{uuid: $s, name: $s, summary: 'survivor summary', {node}}})
        CREATE (a:Entity {{uuid: $a, name: $a, summary: 'absorbed summary', {node}}})
        CREATE (p:Entity {{uuid: $p, name: $p, summary: 'peer', {node}}})
        CREATE (a)-[:RELATES_TO {{uuid: $fact, group_id: $ns, fact: 'a knows p'}}]->(p)
        """,
        params={"ns": ns, **ids},
    )
    adapter = MemoryGraphAdapter(store)
    journal = GraphOperationsJournal(db_path=tmp_path / "saga.db")
    try:
        yield SimpleNamespace(
            store=store, ns=ns, adapter=adapter, journal=journal,
            merger=MergeCoordinator(graph_adapter=adapter, journal=journal),
            undoer=UnmergeCoordinator(graph_adapter=adapter, journal=journal),
            **ids,
        )
    finally:
        store.execute(
            "MATCH (n) WHERE n.uuid STARTS WITH $tag OR n.namespace_key = $ns "
            "OR n.subject_uuid STARTS WITH $tag DETACH DELETE n",
            params={"tag": tag, "ns": ns},
        )


def _merge(case: SimpleNamespace) -> dict[str, Any]:
    return case.merger.merge(survivor_uuid=case.s, absorbed_uuid=case.a, similarity=0.97)


def _finish_an_erase(case: SimpleNamespace) -> None:
    """What releasing an erase fence does to the namespace."""
    case.store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1",
        params={"ns": case.ns},
    )


def _before_write(case: SimpleNamespace, name: str, hook: Any) -> None:
    original = getattr(case.adapter, name)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        hook()
        return original(*args, **kwargs)

    setattr(case.adapter, name, wrapped)


def _present(case: SimpleNamespace, uuid: str) -> bool:
    rows = case.store.execute(
        "MATCH (n:Entity {uuid: $u}) RETURN count(n) AS found", params={"u": uuid}
    )
    return rows[0]["found"] == 1


def _state(case: SimpleNamespace, op_id: str) -> str:
    return case.journal.get(op_id)["state"]


def _only_op(case: SimpleNamespace, kind: str) -> str:
    import sqlite3

    with sqlite3.connect(case.journal.db_path) as conn:
        (op_id,), = conn.execute(
            "SELECT op_id FROM graph_operations WHERE operation_kind = ?", (kind,)
        ).fetchall()
    return op_id


def test_a_merge_and_its_undo_pass_the_admission(case: SimpleNamespace) -> None:
    merged = _merge(case)
    assert merged["merged"] == 1, merged
    assert not _present(case, case.a)

    restored = case.undoer.unmerge(merged["op_id"])

    assert restored["restored"] == 1, restored
    assert _present(case, case.a)


def test_an_erase_finishing_before_the_merge_write_refuses_it(case: SimpleNamespace) -> None:
    _before_write(case, "merge_entity", lambda: _finish_an_erase(case))

    assert _merge(case)["merged"] == 0

    assert _present(case, case.a)
    assert _state(case, _only_op(case, "ENTITY_MERGE")) == "FAILED"


def test_a_listed_erase_refuses_the_merge_write(case: SimpleNamespace) -> None:
    case.store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) SET f.erasing_ops = ['erase']",
        params={"ns": case.ns},
    )

    assert _merge(case)["merged"] == 0

    assert _present(case, case.a)
    assert _state(case, _only_op(case, "ENTITY_MERGE")) == "FAILED"


def test_a_marked_peer_does_not_refuse_the_merge(case: SimpleNamespace) -> None:
    """The self entity is recreated under its old uuid, and its marker is permanent."""
    case.store.execute("CREATE (:ErasureMarker {subject_uuid: $u})", params={"u": case.p})

    assert _merge(case)["merged"] == 1

    assert not _present(case, case.a)


def test_a_tombstone_episode_does_not_refuse_the_merge(case: SimpleNamespace) -> None:
    """An episode erased while it was enriching keeps its links, and its marker is permanent."""
    case.store.execute(
        "MATCH (a:Entity {uuid: $a}) CREATE (e:Episodic {uuid: $e, group_id: $ns, "
        "namespace: $ns})-[:MENTIONS]->(a) CREATE (:ErasureMarker {subject_uuid: $e})",
        params={"a": case.a, "e": f"{case.a}-episode", "ns": case.ns},
    )

    assert _merge(case)["merged"] == 1

    assert not _present(case, case.a)


def test_an_erase_finishing_before_the_undo_write_refuses_it(case: SimpleNamespace) -> None:
    merge_op = _merge(case)["op_id"]
    _before_write(case, "restore_merge_snapshot", lambda: _finish_an_erase(case))

    result = case.undoer.unmerge(merge_op)

    assert result["reason"] == UNMERGE_REFUSED_BY_ERASE, result
    assert not _present(case, case.a)
    assert _state(case, _only_op(case, "ENTITY_UNMERGE")) == "FAILED"


def test_a_marker_on_a_snapshot_fact_refuses_the_undo_write(case: SimpleNamespace) -> None:
    merge_op = _merge(case)["op_id"]
    case.store.execute("CREATE (:ErasureMarker {subject_uuid: $u})", params={"u": case.fact})

    result = case.undoer.unmerge(merge_op)

    assert result["reason"] == UNMERGE_REFUSED_BY_ERASE, result
    assert not _present(case, case.a)


def test_a_prepared_merge_replayed_after_an_erase_fails(case: SimpleNamespace) -> None:
    original = case.adapter.merge_entity

    def crash(*_args: Any, **_kwargs: Any) -> Any:
        raise Crash

    case.adapter.merge_entity = crash
    with pytest.raises(Crash):
        _merge(case)
    case.adapter.merge_entity = original
    op_id = _only_op(case, "ENTITY_MERGE")
    _finish_an_erase(case)

    row = case.journal.get(op_id)
    outcome, _ = case.merger.replay_prepared_row(row, owner_token=str(row["owner_token"]))

    assert outcome == CLOSED_UNAPPLIED
    assert _state(case, op_id) == "FAILED"
    assert _present(case, case.a)
