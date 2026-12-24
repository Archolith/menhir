"""The one write admission (ADR 0028 decision 1), offline, on both engine branches.

The real ``execute_copy_fenced`` runs over a graph that only models what the admission reads: the
fence epoch, running erases, markers, recorded retry keys and ``rederive_pending`` flags. The
Cypher itself is proven in ``tests/test_write_admission_online.py``.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.erased_keys import INGEST_KEY, TURN_KEY, erased_record_key
from menhir.infrastructure import publish_fence
from menhir.infrastructure.candidate_write_repository import write_approved_candidate
from menhir.infrastructure.fence_reasons import resolve_refusal_detail
from menhir.infrastructure.neo4j import SagaOwnershipRevoked, revocation_scope
from menhir.infrastructure.publish_fence import (
    NEW_TEXT,
    CopyFenced,
    execute_copy_fenced,
)

pytestmark = [pytest.mark.unit]

EPOCH = 4
NS = "admission-ns"


class _Graph:
    def __init__(self) -> None:
        self.epoch = EPOCH
        self.erasing_ops = 0
        self.marked: set[str] = set()
        self.flagged: set[str] = set()
        self.erased: set[str] = set()
        self.statements: list[str] = []
        self.locks = 0
        self.held = False
        self.written: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict]:
        params = params or {}
        self.statements.append(query)
        if query.startswith("MERGE (f:EvidenceNamespaceFence"):
            self.locks += 1
            self.held = True
            return []
        if "AS erasing_ops" in query:
            marked = [u for u in params["sources"] if u in self.marked]
            return [{"epoch": self.epoch, "erasing_ops": self.erasing_ops, "marked": marked}]
        if query == publish_fence.COPY_ERASED_KEY_CYPHER:
            return [{"erased": len(self.erased & set(params["record_keys"]))}]
        if query == publish_fence.COPY_FLAGGED_CYPHER:
            return [{"flagged": len(self.flagged & set(params["flag_uuids"]))}]
        raise AssertionError(f"unexpected statement: {query}")

    def work(self, _tx: Any) -> str:
        assert self.held, "the write ran outside the fence lock"
        self.written.append("text")
        return "done"


class _Neo4j:
    def __init__(self, graph: _Graph) -> None:
        self.graph = graph

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict]:
        return self.graph.execute(query, params)

    def execute_write(self, work: Any) -> Any:
        try:
            return work(self.graph)
        finally:
            self.graph.held = False


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request, tmp_path, monkeypatch) -> Iterator[tuple[Any, _Graph]]:
    graph = _Graph()
    if request.param == "neo4j":
        yield _Neo4j(graph), graph
        return
    from menhir.infrastructure.falkor import FalkorLiteRepository

    store = FalkorLiteRepository(tmp_path / "unused.rdb")
    monkeypatch.setattr(store, "execute", graph.execute)
    held = store.fence_locks.hold

    @contextmanager
    def counting_hold(keys: Any) -> Iterator[None]:
        graph.locks += 1
        with held(keys):
            graph.held = True
            try:
                yield
            finally:
                graph.held = False

    monkeypatch.setattr(store.fence_locks, "hold", counting_hold)
    yield store, graph


def _admit(rig: tuple[Any, _Graph], epoch: Any = EPOCH, sources: Any = (), **kwargs: Any) -> Any:
    repo, graph = rig
    return execute_copy_fenced(repo, NS, epoch, sources, graph.work, **kwargs)


def _refused(rig: tuple[Any, _Graph], reason: str, *args: Any, **kwargs: Any) -> None:
    with pytest.raises(CopyFenced) as refused:
        _admit(rig, *args, **kwargs)
    assert refused.value.reason == reason
    assert rig[1].written == []


@pytest.mark.parametrize("kwargs", [{"sources": ["s"]}, {"key_from_uuid": "s"}])
def test_a_flagged_source_or_target_is_refused(rig, kwargs) -> None:
    repo, graph = rig
    graph.flagged.add("s")
    if "key_from_uuid" in kwargs:
        answer = graph.execute

        def with_key(query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict]:
            if query == publish_fence.COPY_NODE_KEY_CYPHER:
                return [{"fence_key": NS}]
            return answer(query, params)

        graph.execute = with_key  # type: ignore[method-assign]
        if hasattr(repo, "fence_locks"):
            repo.execute = with_key
    _refused(rig, "source_rederive_pending", **kwargs)


def test_an_anchor_may_be_flagged_but_not_marked(rig) -> None:
    graph = rig[1]
    graph.flagged.add("a")
    assert _admit(rig, anchor_uuids=["a"]) == "done"
    graph.written.clear()
    graph.marked.add("a")
    _refused(rig, "source_marked", anchor_uuids=["a"])


def test_the_repair_job_passes_a_flag_but_not_a_marker(rig) -> None:
    graph = rig[1]
    graph.flagged.add("s")
    assert _admit(rig, sources=["s"], repairs_flagged=True) == "done"
    graph.written.clear()
    graph.marked.add("s")
    _refused(rig, "source_marked", sources=["s"], repairs_flagged=True)


@pytest.mark.parametrize("epoch", [None, True, "4"])
def test_a_missing_epoch_is_a_type_error_before_any_lock_or_work(rig, epoch) -> None:
    graph = rig[1]
    with pytest.raises(TypeError, match="NEW_TEXT"):
        _admit(rig, epoch)
    assert (graph.locks, graph.statements, graph.written) == (0, [], [])


@pytest.mark.parametrize("key_type,other", [(TURN_KEY, INGEST_KEY), (INGEST_KEY, TURN_KEY)])
def test_a_recorded_retry_key_is_refused_for_its_own_type_only(rig, key_type, other) -> None:
    graph = rig[1]
    graph.erased.add(erased_record_key(key_type, "k-1"))
    _refused(rig, "retry_key_erased", NEW_TEXT, retry_keys=[(key_type, "k-1")])
    assert _admit(rig, NEW_TEXT, retry_keys=[(other, "k-1")]) == "done"


def test_a_running_erase_is_reported_before_the_recorded_key(rig) -> None:
    graph = rig[1]
    graph.erasing_ops = 1
    graph.erased.add(erased_record_key(TURN_KEY, "k-1"))
    _refused(rig, "erasing_ops", retry_keys=[(TURN_KEY, "k-1")])


def test_new_text_needs_no_epoch_but_waits_out_a_running_erase(rig) -> None:
    graph = rig[1]
    assert _admit(rig, NEW_TEXT) == "done"
    assert publish_fence.COPY_ERASED_KEY_CYPHER not in graph.statements
    assert publish_fence.COPY_FLAGGED_CYPHER not in graph.statements
    graph.written.clear()
    graph.erasing_ops = 1
    _refused(rig, "erasing_ops", NEW_TEXT)


def test_falkor_reads_the_turn_clock_while_the_lock_is_held(tmp_path, monkeypatch) -> None:
    """A stamp read before the wait can land behind the consolidation cursor."""
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_backend import _turn_evidence_cypher_evidence as evidence
    from menhir.infrastructure.falkor_backend.turn_evidence import FalkorTurnEvidenceRepository

    store = FalkorLiteRepository(tmp_path / "unused.rdb")
    held: list[Any] = []
    written: list[dict[str, Any]] = []
    real_hold = store.fence_locks.hold

    @contextmanager
    def hold(keys: Any) -> Iterator[None]:
        with real_hold(keys):
            held.append(keys)
            try:
                yield
            finally:
                held.pop()

    def execute(query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict]:
        if "MERGE (t:TurnEvidence" not in query:
            return []
        written.append(params or {})
        return [{"turn_id": "t", "created": True}]

    def clock() -> str:
        assert held, "the clock was read outside the fence lock"
        return "2026-12-23T00:00:00.000000Z"

    monkeypatch.setattr(store.fence_locks, "hold", hold)
    monkeypatch.setattr(store, "execute", execute)
    monkeypatch.setattr(evidence, "falkor_now", clock)

    FalkorTurnEvidenceRepository(store).record_turn_evidence(text="x", namespace=NS)

    assert [params["now"] for params in written] == ["2026-12-23T00:00:00.000000Z"]


def test_a_timeout_reaches_the_transaction_or_the_statement(rig, monkeypatch) -> None:
    repo, graph = rig
    seen: list[Any] = []

    if isinstance(repo, _Neo4j):
        def execute_write(work: Any, **kwargs: Any) -> Any:
            seen.append(kwargs)
            graph.held = True
            return work(graph)

        monkeypatch.setattr(repo, "execute_write", execute_write)
        execute_copy_fenced(repo, NS, EPOCH, (), graph.work, timeout_s=7.0)
        execute_copy_fenced(repo, NS, EPOCH, (), graph.work)
        assert seen == [{"timeout_s": 7.0}, {}]
        return

    def execute(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        if query == "WRITE":
            seen.append(kwargs)
            return []
        return graph.execute(query, params)

    monkeypatch.setattr(repo, "execute", execute)
    execute_copy_fenced(
        repo, NS, EPOCH, (), lambda tx: tx.execute("WRITE", timeout_s=7.0), timeout_s=7.0
    )
    execute_copy_fenced(repo, NS, EPOCH, (), lambda tx: tx.execute("WRITE"))
    assert seen == [{"timeout_s": 7.0}, {}]


def test_a_claim_lost_while_waiting_for_the_lock_writes_nothing(rig) -> None:
    graph = rig[1]
    with revocation_scope(lambda: graph.locks == 0):
        with pytest.raises(SagaOwnershipRevoked):
            _admit(rig)
    assert graph.locks == 1
    assert graph.written == []


def test_an_approval_with_no_stored_epoch_writes_nothing() -> None:
    result = write_approved_candidate(
        object(), candidate_uuid="c", approval_token="t", namespace=NS, subject_uuid="s",
        write=None, read_epoch=None,  # type: ignore[arg-type]
    )
    assert result == {"status": "not_written"}


def test_the_resolve_refusal_says_what_still_works() -> None:
    assert "keep_both still works" in resolve_refusal_detail("source_rederive_pending")
    assert "retry after" not in resolve_refusal_detail("source_rederive_pending")
    for reason in ("epoch_moved", "erasing_ops", "source_marked"):
        assert resolve_refusal_detail(reason) == f"{reason}; retry after the erasure finishes"


def test_only_the_repair_job_skips_the_flag_and_only_listed_writers_claim_new_text() -> None:
    src = Path(publish_fence.__file__).resolve().parents[1]
    repairs: set[str] = set()
    new_text: set[str] = set()
    for path in src.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.keyword) and node.arg == "repairs_flagged":
                repairs.add(path.name)
            names = [getattr(node, "id", None), getattr(node, "attr", None)]
            names += [a.name for a in getattr(node, "names", []) if isinstance(a, ast.alias)]
            if "NEW_TEXT" in names:
                new_text.add(path.name)
    assert repairs == {"memory_queries_rederive.py"}
    assert new_text == {
        "publish_fence.py", "graph_writes.py", "episode_lifecycle_pending.py",
        # ADR 0028 View writers: the shared epoch check, and the writers whose View text is
        # built from counts and ids rather than read from memory.
        "view_write_repository_core.py", "memory_graph_adapter.py", "verifier_sync.py",
        "metric_write_coordinator_reconcile.py",
        # ADR 0028 step 3: writers of fresh caller text that is not read from memory.
        "artifact_repository.py", "candidate_repository.py", "temporal_repository.py",
        "todo_repository_create.py", "todos_and_artifacts_todo_create.py",
        "todos_and_artifacts_artifacts.py", "lifecycle_and_repairs.py",
        "work_artifact_base_write.py", "work_artifact_base_register.py",
        # ADR 0028 step 5: a check note is fresh caller text.
        "tool_event_repository.py",
        # Entity split undo: moves edges as they are now and writes no text read earlier.
        "correlation_queries_split.py",
    }
