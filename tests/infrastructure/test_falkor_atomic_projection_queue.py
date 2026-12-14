"""Falkor queues a projection target in the same atomic command as the host's source edit.

FalkorDBLite has no multi-statement rollback transaction, so the queue write and the host's
edit are composed into ONE native command whose failed postcondition rolls back everything.
These tests pin the composition offline: one dispatch, the guards that must travel with it,
and the fail-closed refusals that keep a callback needing a real transaction from writing
anything at all. Live atomicity is covered by the online parity tests.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.infrastructure.falkor import FalkorLiteRepository, NamespaceFenceLocks
from menhir.infrastructure.falkor_atomic import (
    FalkorWritePlan,
    FalkorAtomicWriteUnsupported,
    compose_atomic_write,
)
from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.falkor_backend.projection_lifecycle import (
    FalkorProjectionLifecycleRepository,
)
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    _target_json,
    _work_key,
)

pytestmark = pytest.mark.unit


def _definition(version: int = 1) -> ProjectionDefinition:
    return ProjectionDefinition(
        definition_id="decision-timeline",
        version=version,
        input_assertion_types=frozenset({"scalar"}),
        output_view_kind="decision_timeline",
        assertion_id_resolver=lambda assertion: str(assertion),
        assertion_type_resolver=lambda _assertion: "scalar",
        target_resolver=lambda _assertion: None,
        fold=lambda _target, _assertions, _as_of: None,  # type: ignore[arg-type]
    )


def _target() -> ProjectionTarget:
    return ProjectionTarget(namespace="tenant-a", subject_id="proj", key=("owned", "pre-1920"))


class _Recorder:
    """Stands in for the native store, recording each dispatched command."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fence_locks = NamespaceFenceLocks()
        self.held: list[list[str]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        # A composed command reports one committed row on success; a stale snapshot leaves
        # no rows flowing, which the repository turns into a rollback.
        return [{"committed": 1}] if "AS committed" in query else []


def _repository() -> tuple[FalkorLiteRepository, _Recorder]:
    recorder = _Recorder()
    repo = FalkorLiteRepository.__new__(FalkorLiteRepository)
    repo.fence_locks = recorder.fence_locks
    repo.execute = recorder.execute  # type: ignore[method-assign]
    return repo, recorder


def _queue_and_edit(repo: FalkorLiteRepository) -> None:
    """The shipped decision timeline's put(): queue first, then change the source row."""
    queue = FalkorProjectionLifecycleRepository(repo)

    def work(tx: Any) -> None:
        queue.dirty_target_in_transaction(tx, _definition(), _target(), reason="decision_changed")
        tx.execute(
            "MERGE (n:ExampleProjectDecision {decision_id: $id}) SET n.when = $when",
            {"id": "d1", "when": "2026-12-04"},
        )

    repo.execute_atomic_writes(work)


def test_the_queue_write_and_the_source_edit_are_one_dispatch() -> None:
    repo, recorder = _repository()
    _queue_and_edit(repo)
    assert len(recorder.calls) == 1, "the host edit and its queued fold must be one command"
    query, params = recorder.calls[0]
    assert "ProjectionWorkState" in query
    assert "ExampleProjectDecision" in query
    # Both writes are steps of the same command, not separate statements.
    assert ";" not in query
    assert query.count("RETURN sum(") == 3  # definition guard, queue write, source edit


def test_the_composed_command_rolls_back_when_a_guard_fails() -> None:
    repo, recorder = _repository()
    _queue_and_edit(repo)
    query, _ = recorder.calls[0]
    # A zero range step is a native error, which rolls back every preceding write.
    assert "size(range(0,0,CASE WHEN" in query
    assert "stage0=1 AND stage1=1" in query


def test_the_published_version_is_rechecked_inside_the_command() -> None:
    repo, recorder = _repository()
    _queue_and_edit(repo)
    query, params = recorder.calls[0]
    assert "MATCH (d:ProjectionDefinitionState" in query
    assert "WHERE d.current_version = $step0.definition_version" in query
    assert params["step0"]["definition_version"] == 1


def test_retained_work_refuses_server_side_instead_of_by_reading_rows() -> None:
    repo, recorder = _repository()
    _queue_and_edit(repo)
    query, _ = recorder.calls[0]
    # A retained target contributes 0, so the required count of 1 rolls the command back.
    assert "CASE WHEN retained THEN 0 ELSE 1 END" in query


def test_the_definition_fence_is_held_for_the_composed_write() -> None:
    repo, recorder = _repository()
    queue = FalkorProjectionLifecycleRepository(repo)
    captured: list[list[str]] = []
    original = recorder.fence_locks.hold

    def spy(keys: Any) -> Any:
        captured.append(list(keys))
        return original(keys)

    recorder.fence_locks.hold = spy  # type: ignore[method-assign]
    _queue_and_edit(repo)
    assert captured == [[queue._lock_key("decision-timeline")]]


def test_each_step_namespaces_its_parameters_so_identical_binds_cannot_collide() -> None:
    capture = FalkorWritePlan()
    capture.execute("MERGE (a:A {id: $id}) SET a.v = $v", {"id": "left", "v": 1})
    capture.execute("MERGE (b:B {id: $id}) SET b.v = $v", {"id": "right", "v": 2})
    query, params = compose_atomic_write(capture.steps)
    assert "$step0.id" in query and "$step1.id" in query
    assert params["step0"]["id"] == "left"
    assert params["step1"]["id"] == "right"


def test_parameter_tokens_inside_literals_are_left_alone() -> None:
    capture = FalkorWritePlan()
    capture.execute("MERGE (a:A {note: 'costs $id'}) SET a.v = $v", {"v": 1})
    query, _ = compose_atomic_write(capture.steps)
    assert "'costs $id'" in query
    assert "$step0.v" in query


def test_a_read_is_refused_before_any_write_is_dispatched() -> None:
    repo, recorder = _repository()

    def work(tx: Any) -> None:
        tx.execute("MERGE (a:A {id: 'kept'}) SET a.v = 1")
        tx.execute("MATCH (a:A) RETURN a.v AS v")

    with pytest.raises(FalkorAtomicWriteUnsupported, match="cannot answer reads"):
        repo.execute_atomic_writes(work)
    assert recorder.calls == [], "a refused callback must not write anything"


@pytest.mark.parametrize(
    "query",
    [
        "MERGE (a:A {id: 'x'}) RETURN a",
        "MERGE (a:A {id: 'x'}) CALL { WITH a SET a.v = 1 }",
        "MERGE (a:A {id: 'x'}) UNION MERGE (b:B {id: 'y'})",
        "MERGE (a:A {id: 'x'}); MERGE (b:B {id: 'y'})",
    ],
)
def test_statements_that_cannot_be_folded_into_one_command_are_refused(query: str) -> None:
    repo, recorder = _repository()
    with pytest.raises(FalkorAtomicWriteUnsupported):
        repo.execute_atomic_writes(lambda tx: tx.execute(query))
    assert recorder.calls == []


def test_inspecting_the_rows_of_a_captured_write_fails_closed() -> None:
    repo, recorder = _repository()

    def work(tx: Any) -> None:
        rows = tx.execute("MERGE (a:A {id: 'x'}) SET a.v = 1")
        len(rows)  # a callback branching on results must not see fabricated state

    with pytest.raises(FalkorAtomicWriteUnsupported, match="cannot return rows"):
        repo.execute_atomic_writes(work)
    assert recorder.calls == []


def test_execute_write_still_refuses_without_running_the_callback() -> None:
    """The opt-in must not weaken execute_write's fail-closed contract.

    A callback may have non-graph side effects, so the generic entry point still refuses
    before invoking it. Only execute_atomic_writes runs a callback in capture mode.
    """
    repo, recorder = _repository()

    def must_not_run(_tx: Any) -> None:
        pytest.fail("unsupported callback must not run")

    with pytest.raises(NotImplementedError):
        repo.execute_write(must_not_run)
    assert recorder.calls == []


def test_a_callback_that_writes_nothing_dispatches_nothing() -> None:
    repo, recorder = _repository()
    assert repo.execute_atomic_writes(lambda _tx: "done") == "done"
    assert recorder.calls == []


def test_the_queued_token_refuses_to_invent_a_generation() -> None:
    repo, _ = _repository()
    queue = FalkorProjectionLifecycleRepository(repo)
    capture = FalkorWritePlan()
    token = queue.dirty_target_in_transaction(capture, _definition(), _target(), reason="changed")
    with pytest.raises(NotImplementedError, match="no client-side generation"):
        _ = token.generation


def test_a_neo4j_transaction_is_still_refused() -> None:
    repo, _ = _repository()
    queue = FalkorProjectionLifecycleRepository(repo)
    # #1254: a non-write-plan transaction is a named missing operation, not a generic error.
    with pytest.raises(GraphOperationNotImplemented, match="dirty_target_in_transaction"):
        queue.dirty_target_in_transaction(object(), _definition(), _target(), reason="changed")


def test_the_standalone_queue_write_keeps_its_row_returning_contract() -> None:
    """The composed path must not change what dirty_targets reads back."""
    repo, recorder = _repository()
    queue = FalkorProjectionLifecycleRepository(repo)

    def execute(query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict[str, Any]]:
        recorder.calls.append((query, dict(params or {})))
        if "ProjectionDefinitionState" in query:
            return [{"current_version": 1}]
        target_json = _target_json(_target())
        return [
            {
                "work_key": _work_key("decision-timeline", _target()),
                "definition_id": "decision-timeline", "definition_version": 1,
                "target_json": target_json,
                "generation": 1, "target_present": True, "reason": "changed",
                "retained_for_review": False,
            }
        ]

    repo.execute = execute  # type: ignore[method-assign]
    queue.dirty_targets(_definition(), [_target()], reason="changed")
    query, _ = recorder.calls[-1]
    assert "retained AS retained_for_review" in query
    assert "RETURN sum(" not in query, "the standalone path stays a plain single statement"
