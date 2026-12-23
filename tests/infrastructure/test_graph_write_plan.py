"""One write plan, two adapters: Neo4j transactions and Falkor's composed command.

The plan is not an undo layer -- nothing is dispatched until commit, so there is nothing to
revert. These tests pin the shared surface, the snapshot re-check that lets a host branch on a
read, and the refusals that keep an unplannable callback from writing anything.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository, NamespaceFenceLocks
from menhir.infrastructure.falkor_atomic import (
    AtomicWriteStep,
    FalkorAtomicWriteRolledBack,
    FalkorAtomicWriteUnsupported,
    FalkorWritePlan,
    compose_atomic_write,
)
from menhir.infrastructure.graph_write_plan import GraphWritePlan, Neo4jWritePlan
from menhir.infrastructure.publish_fence import NEW_TEXT

pytestmark = pytest.mark.unit


class _Store:
    """Answers reads from a fixed table and records every dispatched command."""

    def __init__(self, reads: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.reads = reads or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fence_locks = NamespaceFenceLocks()

    def execute(self, query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "AS committed" in query:
            return [{"committed": 1}]
        for fragment, rows in self.reads.items():
            if fragment in query:
                return [dict(row) for row in rows]
        return []


def _repo(store: _Store) -> FalkorLiteRepository:
    repo = FalkorLiteRepository.__new__(FalkorLiteRepository)
    repo.fence_locks = store.fence_locks
    repo.execute = store.execute  # type: ignore[method-assign]
    return repo


def test_both_adapters_satisfy_the_same_plan_surface() -> None:
    assert isinstance(FalkorWritePlan(), GraphWritePlan)
    assert isinstance(Neo4jWritePlan(_Store()), GraphWritePlan)


def test_neo4j_adapter_passes_reads_and_writes_to_its_transaction() -> None:
    store = _Store({"MATCH (n:Src)": [{"id": "a", "v": 1}]})
    plan = Neo4jWritePlan(store)
    assert plan.snapshot("MATCH (n:Src) RETURN n.id AS id, n.v AS v", order_by=["id"]) == [
        {"id": "a", "v": 1}
    ]
    plan.execute("MERGE (n:Src {id: 'a'}) SET n.v = 2")
    assert len(store.calls) == 2, "Neo4j runs the plan's work directly in its transaction"


def test_neo4j_hands_its_callback_a_plan_over_one_transaction() -> None:
    """The Neo4j side of execute_atomic_writes, without needing a live server."""
    from menhir.infrastructure.neo4j import Neo4jRepository

    store = _Store({"MATCH (n:Src)": [{"id": "a"}]})
    repo = Neo4jRepository.__new__(Neo4jRepository)
    seen: list[Any] = []

    def execute_write(work: Any, *, timeout_s: float | None = None) -> Any:
        seen.append(timeout_s)
        return work(store)  # one transaction for the whole callback

    repo.execute_write = execute_write  # type: ignore[method-assign]

    def work(plan: Any) -> str:
        assert isinstance(plan, GraphWritePlan)
        assert plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=["id"]) == [{"id": "a"}]
        plan.execute("MERGE (n:Dst {id: 'a'}) SET n.v = 1")
        return "done"

    assert repo.execute_atomic_writes(work, timeout_s=2.5) == "done"
    assert seen == [2.5], "the commit budget must reach the transaction"
    assert len(store.calls) == 2, "both statements ran in the same transaction"


def test_a_snapshot_read_is_re_asked_inside_the_composed_command() -> None:
    store = _Store({"MATCH (n:Src)": [{"id": "a", "v": 1}]})
    repo = _repo(store)

    def work(plan: Any) -> None:
        rows = plan.snapshot(
            "MATCH (n:Src) RETURN n.id AS id, n.v AS v", order_by=["id"]
        )
        # Branching on a real read result is the case execute() cannot serve.
        plan.execute("MERGE (n:Dst {id: $id}) SET n.v = $v", {"id": rows[0]["id"], "v": rows[0]["v"] + 1})

    repo.execute_atomic_writes(work)
    assert len(store.calls) == 2, "one read while planning, one composed command at commit"
    query, params = store.calls[1]
    assert "collect({id:id, v:v}) AS actual0" in query
    assert "ORDER BY id" in query
    assert "WHERE coalesce(actual0=$snapshot0,false)" in query
    assert params["snapshot0"] == [{"id": "a", "v": 1}]


def test_the_recheck_precedes_every_write_step() -> None:
    store = _Store({"MATCH (n:Src)": [{"id": "a"}]})
    repo = _repo(store)

    def work(plan: Any) -> None:
        plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=["id"])
        plan.execute("MERGE (n:Dst {id: 'a'}) SET n.v = 1")

    repo.execute_atomic_writes(work)
    query, _ = store.calls[1]
    assert query.index("WHERE coalesce(actual0") < query.index("MERGE (n:Dst")


def test_a_stale_snapshot_commits_nothing_and_is_reported() -> None:
    store = _Store({"MATCH (n:Src)": [{"id": "a"}]})
    repo = _repo(store)

    def execute(query: str, params: dict[str, Any] | None = None, **kw: Any) -> list[dict[str, Any]]:
        store.calls.append((query, dict(params or {})))
        # The re-read no longer matches, so no rows flow and no write step runs.
        return [] if "AS committed" in query else [{"id": "a"}]

    repo.execute = execute  # type: ignore[method-assign]

    def work(plan: Any) -> None:
        plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=["id"])
        plan.execute("MERGE (n:Dst {id: 'a'}) SET n.v = 1")

    with pytest.raises(FalkorAtomicWriteRolledBack, match="committed nothing"):
        repo.execute_atomic_writes(work)


def test_an_empty_snapshot_only_has_to_prove_it_is_still_empty() -> None:
    store = _Store()
    repo = _repo(store)

    def work(plan: Any) -> None:
        assert plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=[]) == []
        plan.execute("MERGE (n:Dst {id: 'a'}) SET n.v = 1")

    repo.execute_atomic_writes(work)
    query, params = store.calls[1]
    assert "RETURN count(*) AS actual0" in query
    assert "WHERE actual0=0" in query
    assert "snapshot0" not in params


def test_snapshot_rows_are_ordered_so_the_comparison_is_deterministic() -> None:
    store = _Store({"MATCH (n:Src)": [{"id": "b"}, {"id": "a"}]})
    plan = FalkorWritePlan(reader=lambda q, p: store.execute(q, p))
    rows = plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=["id"])
    assert [row["id"] for row in rows] == ["a", "b"]
    _, params = compose_atomic_write(
        [AtomicWriteStep(query="MERGE (n:Dst {id: 'a'}) SET n.v = 1", params={})],
        plan.reads,
    )
    assert params["snapshot0"] == [{"id": "a"}, {"id": "b"}]


def test_mutating_returned_rows_cannot_corrupt_the_expected_snapshot() -> None:
    store = _Store({"MATCH (n:Src)": [{"id": "a"}]})
    plan = FalkorWritePlan(reader=lambda q, p: store.execute(q, p))
    rows = plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=["id"])
    rows[0]["id"] = "tampered"
    assert plan.reads[0].rows == [{"id": "a"}]


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("MATCH (n:Src) MERGE (m:Dst) RETURN n AS id", "must not write"),
        ("MATCH (n:Src)", "must RETURN rows"),
        ("MATCH (n:Src) RETURN n.id AS id UNION MATCH (m) RETURN m.id AS id", "cannot contain CALL"),
    ],
)
def test_unplannable_snapshot_reads_are_refused(query: str, message: str) -> None:
    store = _Store({"MATCH": [{"id": "a"}]})
    plan = FalkorWritePlan(reader=lambda q, p: store.execute(q, p))
    with pytest.raises(FalkorAtomicWriteUnsupported, match=message):
        plan.snapshot(query, order_by=["id"])
    assert store.calls == []


def test_order_by_must_name_columns_the_read_returns() -> None:
    store = _Store({"MATCH (n:Src)": [{"id": "a"}]})
    plan = FalkorWritePlan(reader=lambda q, p: store.execute(q, p))
    with pytest.raises(ValueError, match="does not return"):
        plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=["absent"])


def test_a_non_empty_read_without_ordering_is_refused() -> None:
    store = _Store({"MATCH (n:Src)": [{"id": "a"}]})
    plan = FalkorWritePlan(reader=lambda q, p: store.execute(q, p))
    with pytest.raises(ValueError, match="requires order_by"):
        plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=[])


def test_a_write_keyword_inside_a_string_literal_is_still_a_read() -> None:
    """Clause detection must not see MERGE inside a literal."""
    store = _Store()
    repo = _repo(store)
    with pytest.raises(FalkorAtomicWriteUnsupported, match="cannot answer reads"):
        repo.execute_atomic_writes(
            lambda plan: plan.execute("MATCH (n {note: 'MERGE'}) RETURN n")
        )
    assert store.calls == []


def test_a_literal_write_is_still_staged_as_a_write() -> None:
    store = _Store()
    repo = _repo(store)
    repo.execute_atomic_writes(
        lambda plan: plan.execute("MERGE (n:Dst {note: 'DELETE'}) SET n.v = 1")
    )
    assert len(store.calls) == 1
    assert "'DELETE'" in store.calls[0][0]


def test_plan_bounds_refuse_excess_write_steps_reads_and_snapshot_rows() -> None:
    from menhir.infrastructure.falkor_atomic import (
        AtomicWriteStep,
        MAX_ATOMIC_SNAPSHOT_READS,
        MAX_ATOMIC_SNAPSHOT_ROWS,
        MAX_ATOMIC_WRITE_STEPS,
        SnapshotRead,
        compose_atomic_write,
    )

    store = _Store({"MATCH (n:Src)": [{"id": "a"}, {"id": "b"}, {"id": "c"}]})
    plan = FalkorWritePlan(reader=lambda q, p: store.execute(q, p), max_steps=2, max_reads=2, max_snapshot_rows=4)
    plan.execute("MERGE (n:Dst {id: '1'})")
    plan.execute("MERGE (n:Dst {id: '2'})")
    with pytest.raises(FalkorAtomicWriteUnsupported, match="maximum write steps"):
        plan.execute("MERGE (n:Dst {id: '3'})")

    plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=["id"])
    with pytest.raises(FalkorAtomicWriteUnsupported, match="maximum snapshot rows"):
        plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=["id"])

    empty_store = _Store()
    read_plan = FalkorWritePlan(reader=lambda q, p: empty_store.execute(q, p), max_reads=1)
    read_plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=[])
    with pytest.raises(FalkorAtomicWriteUnsupported, match="maximum snapshot reads"):
        read_plan.snapshot("MATCH (n:Src) RETURN n.id AS id", order_by=[])

    # Default module bounds are also enforced directly in compose_atomic_write.
    step = AtomicWriteStep("MERGE (n:Dst {id: 'x'})", {})
    with pytest.raises(FalkorAtomicWriteUnsupported, match="maximum write steps"):
        compose_atomic_write([step] * (MAX_ATOMIC_WRITE_STEPS + 1))
    empty_read = SnapshotRead("MATCH (n:Src) RETURN n.id AS id", {}, (), (), [])
    with pytest.raises(FalkorAtomicWriteUnsupported, match="maximum snapshot reads"):
        compose_atomic_write([step], [empty_read] * (MAX_ATOMIC_SNAPSHOT_READS + 1))
    big_read = SnapshotRead(
        "MATCH (n:Src) RETURN n.id AS id",
        {},
        ("id",),
        ("id",),
        [{"id": str(i)} for i in range(MAX_ATOMIC_SNAPSHOT_ROWS + 1)],
    )
    with pytest.raises(FalkorAtomicWriteUnsupported, match="maximum snapshot rows"):
        compose_atomic_write([step], [big_read])


def test_view_repository_fails_closed_for_unsupported_falkor_write_plan_paths() -> None:
    from menhir.infrastructure.view_repository import ViewRepository

    store = _Store()
    plan = FalkorWritePlan(reader=lambda q, p: store.execute(q, p))
    views = ViewRepository(plan)
    with pytest.raises(FalkorAtomicWriteUnsupported, match="evidence contributors"):
        views._write_version(
            kind="timeline",
            key="k",
            subject="proj",
            name="proj",
            summary="s",
            sig="sig1",
            extra_props={},
            namespace="ns",
            valid_at="2026-12-05T00:00:00+00:00",
            source="test",
            source_confidence=0.8,
            episode_uuids=["ep-1"],
            name_embedding=None, read_epoch=NEW_TEXT,
        )
    with pytest.raises(FalkorAtomicWriteUnsupported, match="scalar_state"):
        views._write_version(
            kind="scalar_state",
            key="k",
            subject="proj",
            name="proj",
            summary="s",
            sig="sig1",
            extra_props={},
            namespace="ns",
            valid_at="2026-12-05T00:00:00+00:00",
            source="test",
            source_confidence=0.8,
            episode_uuids=[],
            name_embedding=None, read_epoch=NEW_TEXT,
        )
    assert plan.steps == []
    assert store.calls == []
