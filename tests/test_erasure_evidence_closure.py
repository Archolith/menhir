"""Erasing a memory erases the captured evidence that carries its words (#170 item 5).

Found by the E2E-14 deletion lane: `DELETE /api/memory/{uuid}` removed the memory and its scalar
claim, but left the admitted `:TurnEvidence`, its verbatim projection episode and its event
assertions. The next Phase 3 pass re-perceived the turn and the deleted claim came back; the
orphaned event assertion made the timeline rebuild fail closed.
"""

from __future__ import annotations

import asyncio
import uuid as uuidlib

import pytest

from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.infrastructure.view_projection_repair import ViewProjectionRepairRepository
from menhir.services import scheduler_tasks
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from tests.test_consolidate_personal_memory import (
    _empty_llm,
    _eps,
    _ScalarGraph,
)
from tests.erasure_retry_claim import claim_for_retry


class EvidenceAdapter:
    """Graph stand-in: twins plus the evidence each node carries."""

    def __init__(self, twins: dict[str, list[str]], evidence: dict[str, list[str]], *,
                 fail_evidence: bool = False, fail_delete: set[str] | None = None) -> None:
        self.twins = twins
        self.evidence = evidence
        self.fail_evidence = fail_evidence
        self.fail_delete = fail_delete or set()
        self.present = {u for m in (twins, evidence) for k, vs in m.items() for u in [k, *vs]}
        self.deleted: list[str] = []

    def episodic_twin_uuids(self, node_uuid: str) -> list[str]:
        return list(self.twins.get(node_uuid, []))

    def erasure_evidence_uuids(self, node_uuid: str) -> list[str]:
        if self.fail_evidence:
            raise RuntimeError("graph unavailable")
        return list(self.evidence.get(node_uuid, []))

    def delete_memory(self, node_uuid: str) -> bool:
        if node_uuid in self.fail_delete:
            raise RuntimeError(f"crash deleting {node_uuid}")
        self.deleted.append(node_uuid)
        was = node_uuid in self.present
        self.present.discard(node_uuid)
        return was


def _coordinator(tmp_path, adapter) -> tuple[ErasureCoordinator, object]:
    db = tmp_path / "closure.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    return ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    ), db


@pytest.mark.unit
def test_memory_erasure_also_erases_its_turn_projection_and_projection_twin(tmp_path) -> None:
    adapter = EvidenceAdapter(
        twins={"queue-1": ["graphiti-1"]},
        evidence={"queue-1": ["turn-1", "proj-1", "proj-graphiti-1"], "graphiti-1": []},
    )
    coord, _db = _coordinator(tmp_path, adapter)

    out = coord.erase_memory("queue-1")

    assert out["reason"] == ERASED
    assert adapter.deleted == ["queue-1", "graphiti-1", "turn-1", "proj-1", "proj-graphiti-1"]


@pytest.mark.unit
def test_evidence_shared_by_the_memory_and_its_twin_is_erased_once(tmp_path) -> None:
    adapter = EvidenceAdapter(
        twins={"queue-1": ["graphiti-1"]},
        evidence={"queue-1": ["turn-1", "proj-1"], "graphiti-1": ["turn-1", "proj-1"]},
    )
    coord, _db = _coordinator(tmp_path, adapter)
    coord.erase_memory("queue-1")
    assert adapter.deleted == ["queue-1", "graphiti-1", "turn-1", "proj-1"]


@pytest.mark.unit
def test_evidence_lookup_failure_fails_closed_before_prepare(tmp_path) -> None:
    adapter = EvidenceAdapter(twins={}, evidence={"queue-1": ["turn-1"]}, fail_evidence=True)
    coord, db = _coordinator(tmp_path, adapter)

    with pytest.raises(RuntimeError, match="graph unavailable"):
        coord.erase_memory("queue-1")

    import sqlite3
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM graph_operations").fetchone()[0] == 0
    assert adapter.deleted == []


@pytest.mark.unit
def test_crash_before_the_turn_delete_is_replayed_for_the_turn(tmp_path) -> None:
    adapter = EvidenceAdapter(twins={}, evidence={"queue-1": ["turn-1", "proj-1"]},
                              fail_delete={"turn-1"})
    coord, db = _coordinator(tmp_path, adapter)

    with pytest.raises(RuntimeError, match="crash deleting turn-1"):
        coord.erase_memory("queue-1")

    import sqlite3
    with sqlite3.connect(db) as conn:
        [(op_id, state)] = conn.execute("SELECT op_id, state FROM graph_operations").fetchall()
    assert state == "PREPARED"

    adapter.fail_delete.clear()
    claim_for_retry(coord.journal)
    outcome, _diagnostics = coord.replay_prepared_row(
        {"op_id": op_id}, owner_token=coord.journal.get(op_id)["owner_token"]
    )

    assert outcome == "REPLAYED"
    assert {"turn-1", "proj-1"} <= set(adapter.deleted)
    assert "turn-1" not in adapter.present


class _RowsNeo4j:
    def __init__(self, *responses: list[dict]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def execute(self, query: str, params: dict | None = None, **_kwargs) -> list[dict]:
        self.calls.append((query, dict(params or {})))
        return self.responses.pop(0) if self.responses else []


@pytest.mark.unit
def test_erasing_a_structured_candidate_reaches_its_evidence_episodes_and_turn() -> None:
    """B13: a candidate Entity uuid resolves its approval episodes and its ``cand:`` TurnEvidence."""
    import uuid as uuidlib

    from menhir.domain.candidate_write import TURN_ID_NAMESPACE

    cand_turn = str(uuidlib.uuid5(TURN_ID_NAMESPACE, "cand:cand-1"))
    rows = [
        {"n_namespace": "ns", "n_group_id": None, "turn_id": cand_turn, "t_namespace": "ns",
         "projection_uuid": "proj-1", "p_namespace": "ns", "p_group_id": None,
         "approval_episodes": ["ep-1", "ep-2"]},
    ]
    neo4j = _RowsNeo4j(rows, [])
    repo = EpisodeLifecycleRepository()
    repo.neo4j = neo4j

    found = repo.erasure_evidence_uuids("cand-1")
    assert found[0] == cand_turn
    assert {"ep-1", "ep-2", "proj-1"} <= set(found)
    query, params = neo4j.calls[0]
    assert params["candidate_turn_id"] == cand_turn
    assert "n:Entity AND n.uuid = $uuid AND n.candidate_structured IS NOT NULL" in query


@pytest.mark.unit
def test_evidence_lookup_keeps_only_the_target_silo_and_adds_projection_twins() -> None:
    rows = [
        {"n_namespace": "ns", "n_group_id": None, "turn_id": "turn-1", "t_namespace": "ns",
         "projection_uuid": "proj-1", "p_namespace": "ns", "p_group_id": None},
        # A turn in another silo is never erased under this memory's authorization.
        {"n_namespace": "ns", "n_group_id": None, "turn_id": "turn-x", "t_namespace": "other",
         "projection_uuid": "proj-x", "p_namespace": "other", "p_group_id": None},
        {"n_namespace": "ns", "n_group_id": None, "turn_id": None, "t_namespace": None,
         "projection_uuid": None, "p_namespace": None, "p_group_id": None},
    ]
    twin_rows = [{"n_namespace": "ns", "n_group_id": None, "uuid": "proj-graphiti-1",
                  "t_namespace": None, "t_group_id": "ns"}]
    neo4j = _RowsNeo4j(rows, twin_rows)
    repo = EpisodeLifecycleRepository()
    repo.neo4j = neo4j

    assert repo.erasure_evidence_uuids("queue-1") == ["turn-1", "proj-1", "proj-graphiti-1"]
    query = neo4j.calls[0][0]
    assert "(n)-[:ADMITTED_ON]->(admitted:TurnEvidence)" in query
    assert "p.evidence_projection_of = t.turn_id" in query


@pytest.mark.unit
def test_cascade_deletes_event_assertions_and_scrubs_pending_text() -> None:
    neo4j = _RowsNeo4j([{"namespace_keys": ["ns"]}], [{
        "memory_touched": 1, "assertions_deleted": 0, "heads_deleted": 0,
        "dependent_views_retired": 1, "dependent_views_scrubbed": 1, "view_repairs_created": 1,
        "watermarks_reset": 1, "event_assertions_deleted": 2, "event_heads_deleted": 1,
        "repairs": [],
    }])
    repo = MemoryQueryRepository(neo4j)  # type: ignore[arg-type]

    out = repo.delete_memory_with_scalar_cascade("turn-1", operation_id="op-1")

    query = neo4j.calls[1][0]
    assert "OPTIONAL MATCH (event:TypedEventAssertion)" in query
    assert "FOREACH (event IN doomed_events | DETACH DELETE event)" in query
    assert "FOREACH (head IN event_heads | DETACH DELETE head)" in query
    # The timeline that shows a deleted event is retired with it.
    assert "MATCH (v)-[:EVENT_HISTORY_ENTRY]->(entry:TypedEventAssertion)" in query
    # A pending episode is kept to stop its queue, without its text.
    pending = query.index("n.processing_substage = 'deleted_by_user'")
    assert query.index("REMOVE n.content, n.content_embedding", pending) > pending
    # Events are deleted before the evidence node, inside the same statement.
    assert query.index("DETACH DELETE event") < query.index("WITH n WHERE n:TurnEvidence")
    assert out["event_assertions_deleted"] == 2 and out["event_heads_deleted"] == 1


@pytest.mark.unit
def test_repair_claim_can_be_scoped_to_namespaces() -> None:
    neo4j = _RowsNeo4j([])
    repo = ViewProjectionRepairRepository(neo4j)  # type: ignore[arg-type]

    repo.claim_pending(owner_id="pass-1", limit=5, lease_seconds=60, namespaces=["ns-a", ""])

    query, params = neo4j.calls[0]
    assert "IN $namespaces" in query
    assert params["namespaces"] == ["ns-a", "default"]
    lock_at = query.index("SET r.claim_lock_version")
    assert query.index("IN $namespaces") < lock_at


class _RepairGraph(_ScalarGraph):
    def __init__(self, *args, claimed: int = 1, fail: bool = False, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.repair_calls: list[tuple[list[str], dict]] = []
        self._claimed = claimed
        self._fail = fail

    def run_view_projection_repairs(self, namespaces, **kwargs):
        self.repair_calls.append((list(namespaces), kwargs))
        if self._fail:
            raise RuntimeError("neo4j unavailable")
        return {"claimed": self._claimed, "complete": self._claimed, "failed": 0,
                "terminal_not_rebuildable": 0, "lost_claim": 0, "results": []}


def _scalar_pass(graph, **kwargs):
    return asyncio.run(scheduler_tasks.consolidate_personal_memory(
        graph, llm_complete=_empty_llm, k=1, enable_scalar_state=True, **kwargs))


@pytest.mark.unit
def test_pass_runs_repairs_for_its_own_namespaces_after_the_lanes() -> None:
    graph = _RepairGraph(scalar_dirty=[], entities_by_ep={}, episodes_by_ns={"tenant-a": _eps("spent money")})

    out = _scalar_pass(graph, namespaces=["tenant-a"])

    assert [ns for ns, _kw in graph.repair_calls] == [["tenant-a"]]
    assert graph.repair_calls[0][1]["owner_id"].startswith("consolidation:")
    assert out["view_repairs"]["claimed"] == 1 and out["view_repairs"]["complete"] == 1


@pytest.mark.unit
def test_pass_without_repair_work_keeps_its_result_shape() -> None:
    graph = _RepairGraph(scalar_dirty=[], entities_by_ep={}, episodes_by_ns={}, claimed=0)
    out = _scalar_pass(graph, namespaces=["tenant-a"])
    assert "view_repairs" not in out


@pytest.mark.unit
def test_repair_failure_does_not_fail_the_pass() -> None:
    graph = _RepairGraph(scalar_dirty=[], entities_by_ep={}, episodes_by_ns={}, fail=True)
    out = _scalar_pass(graph, namespaces=["tenant-a"])
    assert "view_repairs" not in out and len(graph.repair_calls) == 1


# --------------------------------------------------- owner lookup of erasure evidence


HOME = "ns-owner"
FOREIGN = "ns-foreign"
CAND = "cand-owner-1"
OWNER_QUERY = "c.candidate_structured"
FIRST_QUERY = "p.evidence_projection_of = t.turn_id"
TURN_QUERY = "MATCH (t:TurnEvidence {turn_id: $turn_id})"
EPISODES_QUERY = "e.uuid IN $listed"


def _candidate_turn(candidate: str = CAND) -> str:
    """The deterministic approval turn id of a structured candidate."""
    from menhir.domain.candidate_write import TURN_ID_NAMESPACE

    return str(uuidlib.uuid5(TURN_ID_NAMESPACE, "cand:" + candidate))


class _EvidenceGraph:
    """Answers the erasure-evidence queries by content and records every call."""

    def __init__(
        self,
        rows: dict[str, list[dict]] | None = None,
        *,
        entities: dict[str, dict] | None = None,
        twins: dict[str, list[dict]] | None = None,
        turns: dict[str, list[dict]] | None = None,
        episodes: dict[str, dict] | None = None,
    ) -> None:
        self.episodes = episodes or {}
        self.rows = rows or {}
        self.entities = entities or {}
        self.twins = twins or {}
        self.turns = turns or {}
        self.calls: list[tuple[str, dict]] = []

    def execute(self, query: str, params: dict | None = None, **_kwargs) -> list[dict]:
        bound = dict(params or {})
        self.calls.append((query, bound))
        if OWNER_QUERY in query:
            return self._owners(bound)
        if EPISODES_QUERY in query:
            return [
                {"uuid": uuid, "namespace": node["namespace"], "group_id": None}
                for uuid, node in sorted(self.episodes.items())
                if uuid in bound["listed"] or bound["candidate"] in node.get("copied_from", [])
            ]
        if TURN_QUERY in query:
            return list(self.turns.get(bound["turn_id"], []))
        if "q.resolved_episode_uuid = $uuid" in query:
            return []
        if "resolved_episode_uuid = n.uuid" in query:
            return list(self.twins.get(bound["uuid"], []))
        return list(self.rows.get(bound["uuid"], []))

    def _owners(self, params: dict) -> list[dict]:
        """Honour the owner WHERE: ``$uuid`` in the episodes, or ``c.uuid IN $named``."""
        wanted, named = params["uuid"], params["named"]
        found: list[dict] = []
        for uuid, entity in self.entities.items():
            linked = wanted in (entity.get("approval_episode_uuids") or [])
            if linked or uuid in named:
                found.append({"uuid": uuid, "namespace": entity.get("namespace"),
                              "group_id": entity.get("group_id")})
        return found

    def params_for(self, needle: str) -> list[dict]:
        """The params of every call whose query text contains ``needle``."""
        return [params for query, params in self.calls if needle in query]


def _first_row(*, is_episode: bool = False, is_turn: bool = False,
               is_candidate: bool = False, turn_id: str | None = None, silo: str = HOME,
               turn_session: str | None = None, copied_from: list[str] | None = None,
               approval_episodes: list[str] | None = None, **extra: object) -> dict:
    """One row of the first evidence query."""
    return {
        "n_namespace": silo, "n_group_id": None, "turn_id": turn_id, "t_namespace": silo,
        "projection_uuid": None, "p_namespace": None, "p_group_id": None,
        "approval_episodes": approval_episodes, "is_episode": is_episode,
        "is_turn_evidence": is_turn, "is_candidate": is_candidate,
        "turn_session": turn_session, "copied_from": copied_from, **extra,
    }


def _owner_entity(episodes: list[str] | None = None, *, silo: str = HOME) -> dict:
    """The stored fields of a structured candidate entity the owner query matches."""
    return {"namespace": silo, "group_id": None,
            "approval_episode_uuids": list(episodes or [])}


def _repo(graph: _EvidenceGraph) -> EpisodeLifecycleRepository:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = graph
    return repo


@pytest.mark.unit
def test_a_candidate_in_another_silo_naming_the_episode_is_no_owner() -> None:
    graph = _EvidenceGraph(
        {"ep-erased": [_first_row(is_episode=True, source="candidate-approval")]},
        entities={CAND: _owner_entity(["ep-erased"], silo=FOREIGN)},
    )

    assert _repo(graph).erasure_evidence_uuids("ep-erased") == []
    owner = graph.params_for(OWNER_QUERY)
    assert [(p["uuid"], p["named"]) for p in owner] == [("ep-erased", [])]
    assert len(graph.calls) == 2


@pytest.mark.unit
def test_a_linked_approval_episode_returns_its_owner_other_evidence_and_turn() -> None:
    turn = _candidate_turn()
    graph = _EvidenceGraph(
        {
            "ep-erased": [_first_row(is_episode=True, source="candidate-approval")],
            CAND: [_first_row(is_candidate=True, approval_episodes=["ep-erased", "ep-other"])],
        },
        entities={CAND: _owner_entity(["ep-erased", "ep-other"])},
    )

    found = _repo(graph).erasure_evidence_uuids("ep-erased")

    assert found == [CAND, "ep-other", turn]
    assert "ep-erased" not in found
    assert len(graph.params_for(FIRST_QUERY)) == 2
    assert len(graph.params_for(OWNER_QUERY)) == 1
    assert [p["turn_id"] for p in graph.params_for(TURN_QUERY)] == [turn]


@pytest.mark.unit
def test_an_unlinked_episode_of_a_candidate_approval_finds_its_owner() -> None:
    turn = _candidate_turn()
    graph = _EvidenceGraph(
        {
            "ep-unlinked": [_first_row(is_episode=True, copied_from=[CAND])],
            CAND: [_first_row(is_candidate=True)],
        },
        entities={CAND: _owner_entity()},
    )

    assert _repo(graph).erasure_evidence_uuids("ep-unlinked") == [CAND, turn]
    owner = graph.params_for(OWNER_QUERY)
    assert [(p["uuid"], p["named"]) for p in owner] == [("ep-unlinked", [CAND])]


@pytest.mark.unit
def test_a_candidate_turn_returns_its_owner_and_never_itself() -> None:
    turn = _candidate_turn()
    graph = _EvidenceGraph(
        {
            turn: [_first_row(is_turn=True, turn_id=turn, turn_session=f"candidate:{CAND}")],
            CAND: [_first_row(is_candidate=True, approval_episodes=["ep-1"])],
        },
        entities={CAND: _owner_entity(["ep-1"])},
        turns={turn: [{"namespace": HOME, "group_id": None}]},
    )

    found = _repo(graph).erasure_evidence_uuids(turn)

    assert found == [CAND, "ep-1"]
    assert turn not in found
    assert len(graph.params_for(OWNER_QUERY)) == 1


@pytest.mark.unit
def test_a_forged_session_id_on_a_turn_is_no_owner_and_asks_no_owner_query() -> None:
    graph = _EvidenceGraph(
        {"turn-forged": [_first_row(
            is_turn=True, turn_id="turn-forged", turn_session=f"candidate:{CAND}",
        )]},
        entities={CAND: _owner_entity()},
    )

    assert _repo(graph).erasure_evidence_uuids("turn-forged") == []
    assert graph.params_for(OWNER_QUERY) == []
    assert len(graph.calls) == 1


@pytest.mark.unit
def test_a_client_written_source_and_session_id_name_no_owner() -> None:
    """Both are the caller's to choose, so an episode carrying them proves nothing."""
    graph = _EvidenceGraph(
        {"ep-forged": [_first_row(
            is_episode=True, source="candidate-approval", session_id=f"candidate:{CAND}",
        )]},
        entities={CAND: _owner_entity()},
    )

    assert _repo(graph).erasure_evidence_uuids("ep-forged") == []
    owner = graph.params_for(OWNER_QUERY)
    assert [(p["uuid"], p["named"]) for p in owner] == [("ep-forged", [])]
    assert "n.source" not in graph.calls[0][0] and "n.session_id" not in graph.calls[0][0]


@pytest.mark.unit
def test_a_memory_admitted_on_the_approval_turn_finds_the_owner() -> None:
    turn = _candidate_turn()
    graph = _EvidenceGraph(
        {
            "memory": [
                _first_row(is_episode=True, turn_id="turn-plain", turn_session="chat-1"),
                _first_row(is_episode=True, turn_id=turn, turn_session=f"candidate:{CAND}"),
            ],
            CAND: [_first_row(is_candidate=True, turn_id=turn, approval_episodes=["ep-1"])],
        },
        entities={CAND: _owner_entity(["ep-1"])},
    )

    found = _repo(graph).erasure_evidence_uuids("memory")

    assert found == ["turn-plain", turn, CAND, "ep-1"]


@pytest.mark.unit
def test_a_candidate_returns_the_episodes_copied_from_it_that_it_never_listed() -> None:
    graph = _EvidenceGraph(
        {CAND: [_first_row(is_candidate=True, approval_episodes=["ep-1"])]},
        episodes={
            "ep-1": {"namespace": HOME, "copied_from": [CAND]},
            "ep-2": {"namespace": HOME, "copied_from": [CAND]},
            "ep-3": {"namespace": HOME, "copied_from": ["cand-other"]},
            "ep-4": {"namespace": FOREIGN, "copied_from": [CAND]},
        },
        twins={"ep-2": [{"uuid": "twin-2", "n_namespace": HOME, "t_namespace": HOME}]},
    )

    assert _repo(graph).erasure_evidence_uuids(CAND) == ["ep-1", "ep-2", "twin-2"]


@pytest.mark.unit
def test_a_listed_episode_in_another_silo_is_skipped_and_a_gone_one_is_kept() -> None:
    graph = _EvidenceGraph(
        {CAND: [_first_row(is_candidate=True, approval_episodes=["ep-foreign", "ep-gone"])]},
        episodes={"ep-foreign": {"namespace": FOREIGN}},
    )

    assert _repo(graph).erasure_evidence_uuids(CAND) == ["ep-gone"]


@pytest.mark.unit
def test_the_deterministic_turn_is_added_unless_another_silo_holds_it() -> None:
    turn = _candidate_turn()
    rows = {
        "ep-1": [_first_row(is_episode=True, copied_from=[CAND])],
        CAND: [_first_row(is_candidate=True)],
    }

    absent = _EvidenceGraph(rows, entities={CAND: _owner_entity()})
    assert _repo(absent).erasure_evidence_uuids("ep-1") == [CAND, turn]

    foreign = _EvidenceGraph(
        rows, entities={CAND: _owner_entity()},
        turns={turn: [{"namespace": FOREIGN, "group_id": None}]},
    )
    assert _repo(foreign).erasure_evidence_uuids("ep-1") == [CAND]


@pytest.mark.unit
def test_an_entity_target_and_an_absent_target_issue_no_owner_query() -> None:
    entity = _EvidenceGraph({CAND: [_first_row(is_candidate=True)]}, entities={CAND: _owner_entity()})
    assert _repo(entity).erasure_evidence_uuids(CAND) == []
    assert entity.params_for(OWNER_QUERY) == []
    assert len(entity.calls) == 2  # the target, then its own evidence episodes

    absent = _EvidenceGraph({}, entities={CAND: _owner_entity()})
    assert _repo(absent).erasure_evidence_uuids("ep-missing") == []
    assert absent.params_for(OWNER_QUERY) == []
    assert len(absent.calls) == 1


@pytest.mark.unit
def test_include_owner_false_skips_the_owner_query() -> None:
    graph = _EvidenceGraph(
        {
            "ep-unlinked": [_first_row(is_episode=True, copied_from=[CAND])],
            CAND: [_first_row(is_candidate=True)],
        },
        entities={CAND: _owner_entity()},
    )

    assert _repo(graph).erasure_evidence_uuids("ep-unlinked", include_owner=False) == []
    assert graph.params_for(OWNER_QUERY) == []
    assert len(graph.calls) == 1


class _OwnerArgsAdapter(EvidenceAdapter):
    """EvidenceAdapter recording the keywords the coordinator hands the evidence lookup."""

    def __init__(
        self, twins: dict[str, list[str]], evidence: dict[str, list[str]], *,
        late_twin: bool = False,
    ) -> None:
        super().__init__(twins, evidence)
        self.late_twin = late_twin
        self.owner_args: list[dict] = []

    def erasure_evidence_uuids(self, node_uuid: str, **kwargs) -> list[str]:
        self.owner_args.append(dict(kwargs))
        return super().erasure_evidence_uuids(node_uuid)

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        return self.late_twin


@pytest.mark.unit
def test_erase_memory_passes_the_owner_opt_out_to_the_evidence_lookup(tmp_path) -> None:
    adapter = _OwnerArgsAdapter(twins={}, evidence={"queue-1": [], "queue-2": []})
    coord, _db = _coordinator(tmp_path, adapter)

    coord.erase_memory("queue-1", include_owner=False)
    assert adapter.owner_args == [{"include_owner": False}]

    adapter.owner_args.clear()
    coord.erase_memory("queue-2")
    assert adapter.owner_args == [{}]


@pytest.mark.unit
def test_a_late_twin_follow_up_keeps_the_owner_opt_out(tmp_path) -> None:
    adapter = _OwnerArgsAdapter(twins={}, evidence={"queue-1": []}, late_twin=True)
    coord, _db = _coordinator(tmp_path, adapter)

    coord.erase_memory("queue-1", include_owner=False)

    assert adapter.owner_args == [{"include_owner": False}, {"include_owner": False}]


class _SiblingTwinAdapter(EvidenceAdapter):
    """EvidenceAdapter where chosen erased queue nodes still link a twin until it is cleared."""

    def __init__(self, evidence: dict[str, list[str]], flagged: set[str]) -> None:
        super().__init__({}, evidence)
        self.flagged = flagged

    def delete_memory(self, node_uuid: str) -> bool:
        was = super().delete_memory(node_uuid)
        if node_uuid in self.flagged:  # a flagged queue node stays as a tombstone
            self.present.add(node_uuid)
        return was

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        return episode_uuid in self.flagged

    def clear_erasure_compensation(self, episode_uuid: str) -> bool:
        self.flagged.discard(episode_uuid)
        return True


@pytest.mark.unit
def test_a_late_twin_on_a_sibling_episode_is_erased_at_once(tmp_path) -> None:
    adapter = _SiblingTwinAdapter({"queue-1": ["queue-2", "queue-3"]}, {"queue-2", "queue-3"})
    coord, _db = _coordinator(tmp_path, adapter)

    out = coord.erase_memory("queue-1")

    assert adapter.flagged == set()
    assert out["reason"] == ERASED and out["late_twin_erased"] == ERASED


@pytest.mark.unit
def test_a_failed_sibling_follow_up_is_not_hidden_by_a_later_one(tmp_path, monkeypatch) -> None:
    adapter = _SiblingTwinAdapter({"queue-1": ["queue-2", "queue-3"]}, {"queue-2", "queue-3"})
    coord, _db = _coordinator(tmp_path, adapter)
    real = coord.erase_memory

    def erase(target: str, **kwargs):
        if target == "queue-2":
            raise RuntimeError("graph down")
        return real(target, **kwargs)

    monkeypatch.setattr(coord, "erase_memory", erase)

    out = real("queue-1")

    assert out["incomplete_reasons"] == ["late_twin_erase_failed"]
    assert adapter.flagged == {"queue-2", "queue-3"}, "both stay flagged for the sweep"


class _GhostEvidenceAdapter(EvidenceAdapter):
    """EvidenceAdapter whose listed evidence target is not present in the graph."""

    def __init__(
        self, twins: dict[str, list[str]], evidence: dict[str, list[str]], *, ghost: str
    ) -> None:
        super().__init__(twins, evidence)
        self.present.discard(ghost)


@pytest.mark.unit
def test_an_absent_evidence_target_leaves_the_erase_result_identical(tmp_path) -> None:
    plain = EvidenceAdapter(twins={}, evidence={"queue-1": ["turn-1"]})
    coord, _db = _coordinator(tmp_path, plain)
    without = coord.erase_memory("queue-1")

    ghost = _GhostEvidenceAdapter(
        twins={}, evidence={"queue-1": ["turn-1", "ghost-1"]}, ghost="ghost-1"
    )
    ghost_coord, _db = _coordinator(tmp_path, ghost)
    with_ghost = ghost_coord.erase_memory("queue-1")

    assert ghost.deleted == ["queue-1", "turn-1", "ghost-1"]
    assert without["reason"] == ERASED
    keys = ("reason", "graph_deleted", "purged")
    assert {key: with_ghost[key] for key in keys} == {key: without[key] for key in keys}


class _KeysEvidenceAdapter(EvidenceAdapter):
    """EvidenceAdapter that knows the namespace of each node its graph still holds."""

    def erase_target_namespace_keys(self, node_uuid: str) -> list[str]:
        return ["ns-1"] if node_uuid in self.present else []


@pytest.mark.unit
def test_a_dry_run_ignores_an_absent_evidence_target_but_a_real_erase_keeps_it(tmp_path) -> None:
    plain = _KeysEvidenceAdapter(twins={}, evidence={"queue-1": ["turn-1"]})
    coord, _db = _coordinator(tmp_path, plain)
    without = coord.erase_memory("queue-1", dry_run=True)

    ghost = _KeysEvidenceAdapter(twins={}, evidence={"queue-1": ["turn-1", "ghost-1"]})
    ghost.present.discard("ghost-1")
    ghost_coord, _db = _coordinator(tmp_path, ghost)
    with_ghost = ghost_coord.erase_memory("queue-1", dry_run=True)

    assert without["subjects"] == with_ghost["subjects"] == 2

    ghost_coord.erase_memory("queue-1")
    assert "ghost-1" in ghost.deleted


# ---------------------------------------------------------------- online (real graph)


@pytest.mark.online
def test_real_graph_memory_erasure_leaves_no_turn_text_or_event(test_neo4j_repo, tmp_path) -> None:
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    tag = f"test-closure-{uuidlib.uuid4()}"
    ns, other = f"{tag}-ns", f"{tag}-other"
    secret = f"I have 7 secret mugs {tag}"
    ids = {k: f"{tag}-{k}" for k in ("memory", "turn", "proj", "event", "head", "view",
                                      "kept_turn", "kept_event", "foreign_turn")}
    repo = test_neo4j_repo
    repo.execute(
        """
        CREATE (t:TurnEvidence {turn_id:$turn, turn_key:$turn, namespace:$ns, role:'user',
                                declarant:'user', text:$secret, test_tag:$tag})
        CREATE (m:Episodic {uuid:$memory, namespace:$ns, processing_state:'READY',
                            content:'User owns mugs', test_tag:$tag})
        CREATE (m)-[:ADMITTED_ON]->(t)
        CREATE (p:Episodic {uuid:$proj, namespace:$ns, evidence_projection_of:$turn,
                            is_evidence_projection:true, processing_state:'PENDING',
                            content:$secret, test_tag:$tag})
        CREATE (p)-[:ADMITTED_ON]->(t)
        CREATE (e:TypedEventAssertion {assertion_id:$event, turn_evidence_uuid:$turn,
                                       namespace:$ns, stated_span:$secret, test_tag:$tag})
        CREATE (t)-[:FOUNDS]->(e)
        CREATE (h:TypedEventAssertionHead {source_key:$head, test_tag:$tag})
        CREATE (h)-[:HAS_VERSION]->(e)
        CREATE (v:Entity {uuid:$view, view_kind:'timeline', group_id:$ns, view_current:true,
                          view_key:$view, view_predicate:'acquired', view_subject_uuid:'user',
                          test_tag:$tag})
        CREATE (v)-[:EVENT_HISTORY_ENTRY]->(e)
        CREATE (k:TurnEvidence {turn_id:$kept_turn, turn_key:$kept_turn, namespace:$ns,
                                role:'user', text:'I have a bike', test_tag:$tag})
        CREATE (ke:TypedEventAssertion {assertion_id:$kept_event, turn_evidence_uuid:$kept_turn,
                                        namespace:$ns, test_tag:$tag})
        CREATE (k)-[:FOUNDS]->(ke)
        CREATE (v)-[:EVENT_HISTORY_ENTRY]->(ke)
        CREATE (f:TurnEvidence {turn_id:$foreign_turn, turn_key:$foreign_turn, namespace:$other,
                                role:'user', text:$secret, test_tag:$tag})
        CREATE (m)-[:ADMITTED_ON]->(f)
        """,
        params={**ids, "ns": ns, "other": other, "secret": secret, "tag": tag},
    )
    try:
        adapter = MemoryGraphAdapter(neo4j=repo)
        assert adapter.erasure_evidence_uuids(ids["memory"]) == [ids["turn"], ids["proj"]]

        db = tmp_path / "closure-live.db"
        McpTelemetryStore(db_path=db)._ensure_ready()
        coord = ErasureCoordinator(graph_adapter=adapter,
                                   journal=GraphOperationsJournal(db_path=db),
                                   subjects=ErasureSubjectStore(db_path=db))
        assert coord.erase_memory(ids["memory"])["reason"] == ERASED

        def count(cypher: str, **params) -> int:
            return int(repo.execute(cypher, params={"tag": tag, **params})[0]["c"])

        # No node of this namespace still carries the erased words.
        assert count("MATCH (n {test_tag:$tag}) WHERE coalesce(n.namespace, n.group_id) = $ns "
                     "AND any(k IN keys(n) WHERE (n[k] IS :: STRING AND n[k] CONTAINS $s) "
                     "OR (n[k] IS :: LIST<STRING> AND any(x IN n[k] WHERE x CONTAINS $s))) "
                     "RETURN count(n) AS c",
                     ns=ns, s="secret mugs") == 0
        for gone in ("memory", "turn", "event", "head"):
            assert count("MATCH (n {test_tag:$tag}) WHERE n.uuid = $u OR n.turn_id = $u "
                         "OR n.assertion_id = $u OR n.source_key = $u RETURN count(n) AS c",
                         u=ids[gone]) == 0, gone
        # The pending projection is gone, or at most a FAILED shell without its text.
        rows = repo.execute("MATCH (p:Episodic {uuid:$u}) RETURN p.processing_state AS s, "
                            "p.content AS c", params={"u": ids["proj"]})
        assert not rows or (rows[0]["s"] == "FAILED" and rows[0]["c"] is None)
        # The timeline that showed the event is retired; the surviving event is untouched.
        rows = repo.execute("MATCH (v:Entity {uuid:$u}) RETURN v.retired AS r", params={"u": ids["view"]})
        assert rows and rows[0]["r"] is True
        assert count("MATCH (e:TypedEventAssertion {assertion_id:$u}) RETURN count(e) AS c",
                     u=ids["kept_event"]) == 1
        # The other silo's turn is never erased under this memory's authorization.
        assert count("MATCH (t:TurnEvidence {turn_id:$u}) RETURN count(t) AS c",
                     u=ids["foreign_turn"]) == 1
    finally:
        repo.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})
