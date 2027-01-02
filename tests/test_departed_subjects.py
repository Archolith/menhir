"""Record which namespace a departing item belonged to BEFORE it leaves the graph (#895)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from menhir.domain import merge_eligibility as me
from menhir.domain import merge_snapshot as ms
from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    KIND_REMINDER,
    KIND_RESOLVED_EPISODE,
    KIND_TWIN,
    Departure,
    departures_from_node,
    departures_from_snapshot_node,
    fence_key_from_properties,
    fetch_departures,
    record_departures,
)
from menhir.infrastructure.episode_maintenance import EpisodeMaintenanceRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.merge_pair_decisions import MergePairDecisionStore
from menhir.services.delete_coordinator import DeleteCoordinator
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.split_coordinator import SplitCoordinator
from tests.test_split_coordinator import EP1 as _SPLIT_EP1
from tests.test_split_coordinator import EP2 as _SPLIT_EP2
from tests.test_split_coordinator import FakeSplitGraph
from tests.test_split_coordinator import O as _SPLIT_ORIGINAL

pytestmark = pytest.mark.unit


def _rows(db: Path) -> list[tuple[Any, ...]]:
    """Read the departures from a SECOND sqlite3 connection (what a later erase would do)."""
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT subject_uuid, namespace, kind FROM departed_subjects ORDER BY subject_uuid"
        ).fetchall()
    finally:
        conn.close()


# 1 --------------------------------------------------------------------------- namespace mapping
@pytest.mark.parametrize(
    ("properties", "expected"),
    [
        ({}, "default"),
        ({"namespace": None, "group_id": None}, "default"),
        ({"namespace": "", "group_id": "tenant-g"}, "default"),
        ({"namespace": "  ", "group_id": "tenant-g"}, "default"),
        ({"namespace": "  ns-a ", "group_id": "tenant-g"}, "ns-a"),
        ({"group_id": "tenant-g"}, "tenant-g"),
        ({"group_id": "", "namespace": None}, "default"),
    ],
)
def test_namespace_mapping_matches_fence_key_cypher(properties, expected) -> None:
    assert fence_key_from_properties(properties) == expected
    # The fence key comes first; a differing group_id adds a second row (#895).
    departure = departures_from_node("u1", ["Entity"], properties)[0]
    assert departure == Departure("u1", expected, KIND_NODE)


def test_a_departing_episodic_node_records_its_twins_and_resolved_episode() -> None:
    props = {
        "namespace": "ns-a",
        "reserved_twin_uuids": ["twin-1", "twin-2"],
        "resolved_episode_uuid": "res-1",
    }
    assert departures_from_node("q-1", ["Episodic"], props) == (
        Departure("q-1", "ns-a", KIND_NODE),
        Departure("twin-1", "ns-a", KIND_TWIN),
        Departure("twin-2", "ns-a", KIND_TWIN),
        Departure("res-1", "ns-a", KIND_RESOLVED_EPISODE),
    )
    # A snapshot node is the encoded form of the same node.
    encoded = ms.encode_node(
        uuid="q-1", labels=["Episodic"], properties=props, relationships=[]
    )
    assert departures_from_snapshot_node(encoded) == departures_from_node(
        "q-1", ["Episodic"], props
    )


# 2 --------------------------------------------------------------------------- prepare atomicity
def _prepare_fails_on_departures(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> int:
        raise sqlite3.OperationalError("departed_subjects unavailable")

    monkeypatch.setattr(
        "menhir.infrastructure.graph_operations_prepare.record_departures", _boom
    )


def test_prepare_writes_departures_with_the_journal_row(isolated_telemetry_db: Path) -> None:
    journal = GraphOperationsJournal(db_path=isolated_telemetry_db)
    op_id = journal.prepare(
        operation_kind="ENTITY_DELETE",
        request_json="{}",
        target_uuid="u1",
        op_id="op-dep-1",
        erasure_watermark=journal.read_erasure_watermark(),
        departures=[Departure("u1", "ns-a", KIND_NODE), Departure("t1", "ns-a", KIND_TWIN)],
    )
    assert op_id == "op-dep-1"
    assert journal.get("op-dep-1") is not None
    assert _rows(isolated_telemetry_db) == [
        ("t1", "ns-a", KIND_TWIN),
        ("u1", "ns-a", KIND_NODE),
    ]


def test_prepare_departure_failure_leaves_no_journal_row_and_no_locks(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_fails_on_departures(monkeypatch)
    journal = GraphOperationsJournal(db_path=isolated_telemetry_db)
    with pytest.raises(sqlite3.OperationalError):
        journal.prepare(
            operation_kind="ENTITY_DELETE",
            request_json="{}",
            target_uuid="u1",
            op_id="op-dep-2",
            erasure_watermark=journal.read_erasure_watermark(),
            departures=[Departure("u1", "ns-a", KIND_NODE)],
        )
    assert journal.get("op-dep-2") is None
    conn = sqlite3.connect(isolated_telemetry_db)
    try:
        locks = conn.execute("SELECT COUNT(*) FROM graph_operation_locks").fetchone()[0]
    finally:
        conn.close()
    assert locks == 0
    assert _rows(isolated_telemetry_db) == []


# 3 --------------------------------------------------------------------------- readable before mutate
def test_departure_is_committed_and_readable_from_a_second_connection(
    isolated_telemetry_db: Path,
) -> None:
    journal = GraphOperationsJournal(db_path=isolated_telemetry_db)
    journal.prepare(
        operation_kind="ENTITY_DELETE",
        request_json="{}",
        target_uuid="u1",
        op_id="op-dep-3",
        erasure_watermark=journal.read_erasure_watermark(),
        departures=[Departure("u1", "ns-a", KIND_NODE)],
    )
    seen: list[tuple[Any, ...]] = []
    seen.extend(_rows(isolated_telemetry_db))  # stands in for the graph mutation call window
    assert seen == [("u1", "ns-a", KIND_NODE)]
    assert fetch_departures("u1", db_path=isolated_telemetry_db)[0]["namespace"] == "ns-a"


# 4 --------------------------------------------------------------------------- crash and retry
def test_crash_between_record_and_delete_keeps_the_record_and_a_retry_adds_no_duplicate(
    isolated_telemetry_db: Path,
) -> None:
    def _delete() -> None:
        raise RuntimeError("graph delete failed")

    record_departures([Departure("u1", "ns-a", KIND_NODE)], db_path=isolated_telemetry_db)
    with pytest.raises(RuntimeError):
        _delete()
    assert _rows(isolated_telemetry_db) == [("u1", "ns-a", KIND_NODE)]
    assert record_departures(
        [Departure("u1", "ns-a", KIND_NODE)], db_path=isolated_telemetry_db
    ) == 0
    assert _rows(isolated_telemetry_db) == [("u1", "ns-a", KIND_NODE)]


# 5 --------------------------------------------------------------------------- orphan cleanup
class _OrphanFakeNeo4j:
    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        self.candidates = candidates
        self.calls: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.calls.append(query)
        if "DETACH DELETE" in query:
            recorded = (params or {}).get("recorded_uuids") or []
            return [{"deleted": len(recorded), "deleted_uuids": recorded}]
        return self.candidates


def _orphan_repo(candidates: list[dict[str, Any]]) -> tuple[EpisodeMaintenanceRepository, _OrphanFakeNeo4j]:
    repo = EpisodeMaintenanceRepository()
    fake = _OrphanFakeNeo4j(candidates)
    repo.neo4j = fake
    return repo, fake


def _candidate_row() -> dict[str, Any]:
    return {
        "uuid": "ep-1",
        "fence_key": "ns-a",
        "reserved_twin_uuids": ["twin-1"],
        "resolved_episode_uuid": "res-1",
    }


def test_orphan_cleanup_records_fence_key_and_twins(isolated_telemetry_db: Path) -> None:
    repo, fake = _orphan_repo([_candidate_row()])
    assert repo.cleanup_orphan_episodes("s1") == 1
    assert _rows(isolated_telemetry_db) == [
        ("ep-1", "ns-a", KIND_NODE),
        ("res-1", "ns-a", KIND_RESOLVED_EPISODE),
        ("twin-1", "ns-a", KIND_TWIN),
    ]
    assert "n.uuid IN $recorded_uuids" in fake.calls[-1]


def test_orphan_cleanup_record_failure_deletes_nothing(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, fake = _orphan_repo([_candidate_row()])

    def _boom(*_a: Any, **_k: Any) -> int:
        raise sqlite3.OperationalError("no sidecar")

    monkeypatch.setattr("menhir.infrastructure.episode_maintenance.record_departures", _boom)
    assert repo.cleanup_orphan_episodes("s1") == 0
    assert not any("DETACH DELETE" in q for q in fake.calls)


def test_orphan_cleanup_dry_run_records_nothing(isolated_telemetry_db: Path) -> None:
    repo, fake = _orphan_repo([_candidate_row()])
    repo.cleanup_orphan_episodes("s1", dry_run=True)
    assert not any("DETACH DELETE" in q for q in fake.calls)
    assert fetch_departures(db_path=isolated_telemetry_db) == []


# 6 --------------------------------------------------------------------------- candidate / todo
class _DispatchFakeNeo4j:
    def __init__(self, responses: dict[str, list[dict[str, Any]]]) -> None:
        self.responses = responses
        self.calls: list[str] = []
        self.params: list[dict[str, Any]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.calls.append(query)
        self.params.append(dict(params or {}))
        for marker, rows in self.responses.items():
            if marker in query:
                return rows
        return []


def test_reject_candidate_records_the_candidates_namespace(isolated_telemetry_db: Path) -> None:
    from menhir.infrastructure.candidate_repository import CandidateRepository

    fake = _DispatchFakeNeo4j(
        {"AS fence_key": [{"fence_key": "ns-a"}], "DETACH DELETE": [{"rejected": 1}]}
    )
    assert CandidateRepository(fake).reject_candidate("cand-1", namespace="ns-a") is True
    assert _rows(isolated_telemetry_db) == [("cand-1", "ns-a", KIND_NODE)]


@pytest.mark.parametrize("backend", ["neo4j", "falkor"])
@pytest.mark.parametrize(("handle", "revision"), [("cand-1", "cand-1"), ("cand-1@v2", "v2")])
def test_reject_candidate_reads_the_namespace_under_the_callers_scope(
    isolated_telemetry_db: Path, backend: str, handle: str, revision: str
) -> None:
    from menhir.infrastructure.candidate_repository import CandidateRepository
    from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
        FalkorCandidateRepository,
    )

    repository = CandidateRepository if backend == "neo4j" else FalkorCandidateRepository
    # The scoped read finds nothing: the candidate is not in the caller's namespace.
    fake = _DispatchFakeNeo4j({"DETACH DELETE": [{"rejected": 1}]})
    assert repository(fake).reject_candidate(handle, namespace="ns-b") is False
    assert len(fake.calls) == 1
    assert tenant_scope_cypher("n") in fake.calls[0]
    assert "coalesce(n.candidate_revision, n.uuid) = $review_revision" in fake.calls[0]
    assert fake.params[0] == {"uuid": "cand-1", "review_revision": revision, **tenant_scope_params("ns-b")}
    assert fetch_departures(db_path=isolated_telemetry_db) == []


def test_reject_candidate_record_failure_deletes_nothing(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.infrastructure.candidate_repository import CandidateRepository

    def _boom(*_a: Any, **_k: Any) -> int:
        raise sqlite3.OperationalError("no sidecar")

    monkeypatch.setattr("menhir.infrastructure.candidate_repository.record_departures", _boom)
    fake = _DispatchFakeNeo4j(
        {"AS fence_key": [{"fence_key": "ns-a"}], "DETACH DELETE": [{"rejected": 1}]}
    )
    with pytest.raises(sqlite3.OperationalError):
        CandidateRepository(fake).reject_candidate("cand-1", namespace="ns-a")
    assert not any("DETACH DELETE" in q for q in fake.calls)


def test_delete_todo_records_the_todo_and_its_reminders_own_namespace(
    isolated_telemetry_db: Path,
) -> None:
    from menhir.infrastructure.todo_repository_read import TodoReadMixin

    class _TodoReader(TodoReadMixin):
        pass

    fake = _DispatchFakeNeo4j(
        {
            "todo_uuid": [
                {
                    "todo_uuid": "todo-1",
                    "todo_namespace": "ns-t",
                    "reminder_uuid": "rem-1",
                    "reminder_namespace": "ns-r",
                }
            ],
            "found": [{"found": 1}],
        }
    )
    reader = _TodoReader()
    reader.neo4j = fake
    assert reader.delete_todo("todo-1") is True
    assert _rows(isolated_telemetry_db) == [
        ("rem-1", "ns-r", KIND_REMINDER),
        ("todo-1", "ns-t", KIND_NODE),
    ]


def test_delete_todo_record_failure_leaves_the_node(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.infrastructure.todo_repository_read import TodoReadMixin

    class _TodoReader(TodoReadMixin):
        pass

    def _boom(*_a: Any, **_k: Any) -> int:
        raise sqlite3.OperationalError("no sidecar")

    monkeypatch.setattr("menhir.infrastructure.todo_repository_read.record_departures", _boom)
    fake = _DispatchFakeNeo4j(
        {
            "todo_uuid": [
                {"todo_uuid": "todo-1", "todo_namespace": "ns-t",
                 "reminder_uuid": None, "reminder_namespace": None}
            ],
            "found": [{"found": 1}],
        }
    )
    reader = _TodoReader()
    reader.neo4j = fake
    with pytest.raises(sqlite3.OperationalError):
        reader.delete_todo("todo-1")
    assert not any("DETACH DELETE" in q for q in fake.calls)


# 7 --------------------------------------------------------------------------- rebuild rollback
def test_rows_without_a_uuid_are_skipped_and_a_blank_namespace_is_default(isolated_telemetry_db: Path) -> None:
    assert record_departures(
        [
            Departure("", "ns-a", KIND_NODE),
            Departure("u1", "", KIND_NODE),
            Departure("u2", "ns-a", KIND_NODE),
        ],
        db_path=isolated_telemetry_db,
    ) == 2
    assert _rows(isolated_telemetry_db) == [
        ("u1", "default", KIND_NODE),
        ("u2", "ns-a", KIND_NODE),
    ]


# Each journaled coordinator must have the departure ALREADY readable from a second connection
# when its graph mutation runs, and must not mutate at all when PREPARE cannot record it.
_TTL_NAMESPACE = "ns-ttl"
_DECAY_NAMESPACE = "ns-decay"
_MERGE_NAMESPACE = "ns-merge"
_SPLIT_NAMESPACE = "ns-split"

_DECAY_GATE = {"min_days": 90.0, "max_edge_count": 3, "max_sharpness": 0.1}
_DECAY_CANDIDATE = {
    "uuid": "n-decay", "type": "SEMANTIC", "scope": "PERSISTENT", "freshness": "COMPRESSED",
    "sharpness": 0.05, "edge_count": 0, "last_accessed_days_ago": 400.0,
    "recency": "2025-01-01T00:00:00Z", "user_flagged": False,
}


class _TtlGraph:
    """The session-TTL sweep's graph surface; its snapshot carries a non-default namespace."""

    def __init__(self, uuid: str, *, namespace: str, on_delete: Callable[[], None]) -> None:
        self.uuid = uuid
        self.namespace = namespace
        self.on_delete = on_delete
        self.present = True
        self.deleted: list[list[str]] = []

    def fetch_ttl_expired_session_uuids(
        self, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        return [{"uuid": self.uuid}]

    def capture_node_state(self, uuid: str) -> dict[str, Any] | None:
        if uuid != self.uuid or not self.present:
            return None
        return {
            "uuid": uuid,
            "labels": ["Entity"],
            "properties": {"name": "expired session node", "namespace": self.namespace},
            "relationships": [],
        }

    def newly_unreferenced_evidence(self, uuids: list[str]) -> list[str]:
        return []

    def delete_entities_returning_uuids(
        self,
        uuids: list[str],
        *,
        require_scope: str | None = None,
        protect_retention: bool = False,
        require_expired_ttl: bool = False,
    ) -> list[str]:
        self.deleted.append(list(uuids))
        self.on_delete()
        self.present = False
        return list(uuids)


class _DecayGraph:
    """The decay delete's graph surface; its snapshot carries a non-default namespace."""

    def __init__(self, uuid: str, *, namespace: str, on_bridge: Callable[[], None]) -> None:
        self.uuid = uuid
        self.namespace = namespace
        self.on_bridge = on_bridge
        self.present = True
        self.bridged: list[str] = []

    def capture_node_state(self, uuid: str) -> dict[str, Any] | None:
        if uuid != self.uuid or not self.present:
            return None
        return {
            "uuid": uuid,
            "labels": ["Entity"],
            "properties": {"name": "decayed node", "namespace": self.namespace},
            "relationships": [],
        }

    def newly_unreferenced_evidence(self, uuids: list[str]) -> list[str]:
        return []

    def decay_delete_gate_passes(self, node_uuid: str, **gate: Any) -> bool:
        return True

    def bridge_and_delete(self, node_uuid: str, **gate: Any) -> dict[str, Any]:
        self.bridged.append(node_uuid)
        self.on_bridge()
        self.present = False
        return {"edges_bridged": 0, "deleted": 1, "bridge_skipped_hubs": [], "bridge_uuids": []}


class _MergeGraph:
    """MergeCoordinator's graph surface; the absorbed snapshot carries a non-default namespace."""

    def __init__(self, *, namespace: str, on_merge: Callable[[], None]) -> None:
        self.namespace = namespace
        self.on_merge = on_merge
        self.state = {"survivor_present": True, "absorbed_present": True,
                      "lineage_recorded": False}
        self.stamp: str | None = None
        self.merged: list[tuple[str, str]] = []

    def evaluate_merge_eligibility(self, survivor_uuid: str, absorbed_uuid: str) -> Any:
        return me.MergeEligibility(
            allowed=True, reason_code=me.ELIGIBLE, diagnostics={},
            survivor_lineage=(survivor_uuid,), absorbed_lineage=(absorbed_uuid,),
        )

    def capture_merge_snapshot(
        self, survivor_uuid: str, absorbed_uuid: str, *, similarity: float | None = None
    ) -> Any:
        def _node(uuid: str) -> dict[str, Any]:
            return ms.encode_node(
                uuid=uuid, labels=["Entity"],
                properties={"namespace": self.namespace}, relationships=[],
            )

        return ms.build_snapshot(
            survivor=_node(survivor_uuid), absorbed=_node(absorbed_uuid), similarity=similarity
        )

    def read_merge_copy_epoch(self, survivor_uuid: str) -> int:
        return 0

    def merge_copy_refusal(
        self, survivor_uuid: str, absorbed_uuid: str, *, read_epoch: int
    ) -> Any:
        return None if read_epoch == 0 else "epoch_moved"

    def fetch_merge_state(self, survivor_uuid: str, absorbed_uuid: str) -> dict[str, Any]:
        return {**self.state, "last_merge_op_id": self.stamp}

    def merge_entity(
        self,
        survivor_uuid: str,
        absorbed_uuid: str,
        *,
        similarity: float,
        read_epoch: int,
        operation_id: str | None = None,
        expected_fact_uuids: Any = None,
        expected_mention_surfaces: Any = None,
    ) -> dict[str, Any]:
        self.merged.append((survivor_uuid, absorbed_uuid))
        self.on_merge()
        self.state = {"survivor_present": True, "absorbed_present": False,
                      "lineage_recorded": True}
        self.stamp = operation_id
        return {"merged": 1}


class _DepartingSplitGraph(FakeSplitGraph):
    """The split fake whose undo mutation asserts the departure is already readable."""

    def __init__(self, db: Path, *, namespace: str) -> None:
        super().__init__(namespace=namespace)
        self.db = db
        self.seen: list[list[tuple[Any, ...]]] = []

    def undo_split_entity(self, **kwargs: Any) -> Any:
        self.seen.append(_rows(self.db))
        assert self.seen[-1] == [(kwargs["new_uuid"], _SPLIT_NAMESPACE, KIND_NODE)]
        return super().undo_split_entity(**kwargs)


def _split_coordinator(graph: FakeSplitGraph, db: Path) -> SplitCoordinator:
    return SplitCoordinator(
        graph_adapter=graph,
        journal=GraphOperationsJournal(db_path=db),
        decisions=MergePairDecisionStore(db_path=db.with_name("split_decisions.db")),
    )


def _committed_split(coord: SplitCoordinator) -> dict[str, Any]:
    result = coord.split_node(
        _SPLIT_ORIGINAL,
        episode_uuids=[_SPLIT_EP1, _SPLIT_EP2],
        new_name="Nova Quill",
        name_embedding=[0.25, 0.5, 0.75],
        execute=True,
    )
    assert result["status"] == "split", result
    return result


def test_session_ttl_delete_records_the_departure_before_deleting(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENHIR_AUTO_DELETE_MODE", "on")
    seen: list[list[tuple[Any, ...]]] = []

    def _inside_mutation() -> None:
        seen.append(_rows(isolated_telemetry_db))
        assert seen[-1] == [("sess-1", _TTL_NAMESPACE, KIND_NODE)]

    graph = _TtlGraph("sess-1", namespace=_TTL_NAMESPACE, on_delete=_inside_mutation)
    coord = DeleteCoordinator(
        graph_adapter=graph, journal=GraphOperationsJournal(db_path=isolated_telemetry_db)
    )

    result = coord.delete_expired_session_nodes()

    assert result["deleted"] == ["sess-1"]
    assert graph.deleted == [["sess-1"]], "the mutation was reached"
    assert seen == [[("sess-1", _TTL_NAMESPACE, KIND_NODE)]]


def test_session_ttl_delete_prepare_failure_deletes_nothing(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENHIR_AUTO_DELETE_MODE", "on")
    _prepare_fails_on_departures(monkeypatch)
    graph = _TtlGraph(
        "sess-1", namespace=_TTL_NAMESPACE, on_delete=lambda: pytest.fail("must not delete")
    )
    coord = DeleteCoordinator(
        graph_adapter=graph, journal=GraphOperationsJournal(db_path=isolated_telemetry_db)
    )

    result = coord.delete_expired_session_nodes()

    assert result["reason"] == "PREPARE_FAILED"
    assert graph.deleted == []
    assert _rows(isolated_telemetry_db) == []


def test_decay_delete_records_the_departure_before_bridging_and_deleting(
    isolated_telemetry_db: Path,
) -> None:
    seen: list[list[tuple[Any, ...]]] = []

    def _inside_mutation() -> None:
        seen.append(_rows(isolated_telemetry_db))
        assert seen[-1] == [("n-decay", _DECAY_NAMESPACE, KIND_NODE)]

    graph = _DecayGraph("n-decay", namespace=_DECAY_NAMESPACE, on_bridge=_inside_mutation)
    coord = DeleteCoordinator(
        graph_adapter=graph, journal=GraphOperationsJournal(db_path=isolated_telemetry_db)
    )

    result = coord.delete_decayed_node(
        "n-decay", candidate=dict(_DECAY_CANDIDATE), **_DECAY_GATE
    )

    assert result["deleted"] == ["n-decay"]
    assert graph.bridged == ["n-decay"], "the mutation was reached"
    assert seen == [[("n-decay", _DECAY_NAMESPACE, KIND_NODE)]]


def test_decay_delete_prepare_failure_never_bridges_or_deletes(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_fails_on_departures(monkeypatch)
    graph = _DecayGraph(
        "n-decay", namespace=_DECAY_NAMESPACE, on_bridge=lambda: pytest.fail("must not bridge")
    )
    coord = DeleteCoordinator(
        graph_adapter=graph, journal=GraphOperationsJournal(db_path=isolated_telemetry_db)
    )

    result = coord.delete_decayed_node(
        "n-decay", candidate=dict(_DECAY_CANDIDATE), **_DECAY_GATE
    )

    assert result["reason"] == "PREPARE_FAILED"
    assert graph.bridged == []
    assert _rows(isolated_telemetry_db) == []


def test_entity_merge_records_the_absorbed_nodes_departure_before_merging(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")  # only the approval may merge
    seen: list[list[tuple[Any, ...]]] = []

    def _inside_mutation() -> None:
        seen.append(_rows(isolated_telemetry_db))
        assert seen[-1] == [("absorbed-1", _MERGE_NAMESPACE, KIND_NODE)]

    graph = _MergeGraph(namespace=_MERGE_NAMESPACE, on_merge=_inside_mutation)
    coord = MergeCoordinator(
        graph_adapter=graph,
        journal=GraphOperationsJournal(db_path=isolated_telemetry_db),
        decisions=MergePairDecisionStore(db_path=isolated_telemetry_db.with_name("decisions.db")),
    )

    result = coord.approve_merge(survivor_uuid="survivor-1", absorbed_uuid="absorbed-1")

    assert result["merged"] == 1
    assert graph.merged == [("survivor-1", "absorbed-1")], "the mutation was reached"
    assert seen == [[("absorbed-1", _MERGE_NAMESPACE, KIND_NODE)]]


def test_entity_merge_prepare_failure_never_merges(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    _prepare_fails_on_departures(monkeypatch)
    graph = _MergeGraph(namespace=_MERGE_NAMESPACE, on_merge=lambda: pytest.fail("must not merge"))
    coord = MergeCoordinator(
        graph_adapter=graph,
        journal=GraphOperationsJournal(db_path=isolated_telemetry_db),
        decisions=MergePairDecisionStore(db_path=isolated_telemetry_db.with_name("decisions.db")),
    )

    result = coord.approve_merge(survivor_uuid="survivor-1", absorbed_uuid="absorbed-1")

    assert result["reason"] == "PREPARE_FAILED"
    assert graph.merged == []
    assert _rows(isolated_telemetry_db) == []


def test_split_undo_records_the_new_entitys_departure_before_undoing(
    isolated_telemetry_db: Path,
) -> None:
    graph = _DepartingSplitGraph(isolated_telemetry_db, namespace=_SPLIT_NAMESPACE)
    coord = _split_coordinator(graph, isolated_telemetry_db)
    split = _committed_split(coord)
    assert _rows(isolated_telemetry_db) == [], "a split creates a node, nothing departs"

    undone = coord.undo_split(split["op_id"], execute=True)

    assert undone["status"] == "undone", undone
    assert graph.undo_calls == 1, "the mutation was reached"
    assert graph.seen == [[(split["new_uuid"], _SPLIT_NAMESPACE, KIND_NODE)]]


def test_split_undo_prepare_failure_never_undoes(
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _DepartingSplitGraph(isolated_telemetry_db, namespace=_SPLIT_NAMESPACE)
    coord = _split_coordinator(graph, isolated_telemetry_db)
    split = _committed_split(coord)

    _prepare_fails_on_departures(monkeypatch)
    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == "PREPARE_FAILED"
    assert graph.undo_calls == 0
    assert graph.seen == []


class _FlakyDeleteOrphanNeo4j(_OrphanFakeNeo4j):
    """The orphan fake whose DETACH DELETE raises once, after the departures are recorded."""

    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        super().__init__(candidates)
        self.delete_failures = 1

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any):
        if "DETACH DELETE" in query and self.delete_failures:
            self.calls.append(query)
            self.delete_failures -= 1
            raise RuntimeError("graph delete failed")
        return super().execute(query, params, **_kw)


def test_orphan_cleanup_crashed_between_record_and_delete_keeps_the_record_and_retries(
    isolated_telemetry_db: Path,
) -> None:
    repo = EpisodeMaintenanceRepository()
    fake = _FlakyDeleteOrphanNeo4j([_candidate_row()])
    repo.neo4j = fake

    with pytest.raises(RuntimeError):
        repo.cleanup_orphan_episodes("s1")

    recorded = [
        ("ep-1", "ns-a", KIND_NODE),
        ("res-1", "ns-a", KIND_RESOLVED_EPISODE),
        ("twin-1", "ns-a", KIND_TWIN),
    ]
    assert _rows(isolated_telemetry_db) == recorded, "the departure outlives the failed delete"
    assert repo.cleanup_orphan_episodes("s1") == 1
    assert _rows(isolated_telemetry_db) == recorded, "the retry adds no duplicate"


# 8 --------------------------------------------------------------------------- group_id silo key
def test_a_node_whose_group_id_names_another_silo_departs_under_both_keys() -> None:
    props = {"namespace": "ns-a", "group_id": "tenant-g"}
    assert departures_from_node("u1", ["Entity"], props) == (
        Departure("u1", "ns-a", KIND_NODE),
        Departure("u1", "tenant-g", KIND_NODE),
    )


def test_an_episodic_node_whose_group_id_names_another_silo_departs_under_both_keys() -> None:
    props = {
        "namespace": "ns-a",
        "group_id": "tenant-g",
        "reserved_twin_uuids": ["twin-1"],
        "resolved_episode_uuid": "res-1",
    }
    assert departures_from_node("q-1", ["Episodic"], props) == (
        Departure("q-1", "ns-a", KIND_NODE),
        Departure("twin-1", "ns-a", KIND_TWIN),
        Departure("res-1", "ns-a", KIND_RESOLVED_EPISODE),
        Departure("q-1", "tenant-g", KIND_NODE),
        Departure("twin-1", "tenant-g", KIND_TWIN),
        Departure("res-1", "tenant-g", KIND_RESOLVED_EPISODE),
    )


def test_a_blank_namespace_with_a_group_id_departs_under_default_and_the_group_id() -> None:
    props = {"namespace": "", "group_id": "g"}
    assert departures_from_node("u1", ["Entity"], props) == (
        Departure("u1", "default", KIND_NODE),
        Departure("u1", "g", KIND_NODE),
    )


@pytest.mark.parametrize(
    "properties",
    [
        {"namespace": " ns-a ", "group_id": "ns-a"},
        {"namespace": "ns-a", "group_id": ""},
        {"namespace": "ns-a", "group_id": "  "},
        {"namespace": "ns-a"},
        {"group_id": "tenant-g"},
        {"namespace": None, "group_id": "tenant-g"},
    ],
)
def test_matching_or_missing_names_keep_a_single_key(properties) -> None:
    expected = fence_key_from_properties(properties)
    assert departures_from_node("u1", ["Entity"], properties) == (
        Departure("u1", expected, KIND_NODE),
    )


def test_a_differing_group_id_records_departures_under_both_keys(
    isolated_telemetry_db: Path,
) -> None:
    departures = departures_from_node(
        "u1", ["Entity"], {"namespace": "ns-a", "group_id": "tenant-g"}
    )
    assert record_departures(departures, db_path=isolated_telemetry_db) == 2
    assert sorted(_rows(isolated_telemetry_db)) == [
        ("u1", "ns-a", KIND_NODE),
        ("u1", "tenant-g", KIND_NODE),
    ]
