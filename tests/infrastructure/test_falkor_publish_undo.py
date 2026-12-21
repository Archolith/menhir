"""#1347: the FalkorDBLite publish undo journal, offline.

The live parity cases are in ``test_publish_rollback_parity_live.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import falkor as fk
from menhir.infrastructure import falkor_publish_undo as undo
from menhir.infrastructure.publish_fence import ClaimFence, PublishFenced

MISSING = undo._MISSING


def _node(uuid: str, labels: list[str] | None = None, **props: Any) -> dict[str, Any]:
    return {"kind": "node", "uuid": uuid, "labels": sorted(labels or ["Entity"]), "start": None,
            "end": None, "props": {"uuid": uuid, **props}}


def _edge(uuid: str, start: str, end: str, **props: Any) -> dict[str, Any]:
    return {"kind": "edge", "uuid": uuid, "labels": ["RELATES_TO"], "start": start, "end": end,
            "props": {"uuid": uuid, **props}}


def _keyed(*records: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {undo.record_key(record): record for record in records}


def _state(twin_existed: bool | None = False) -> undo.JournalState:
    state = undo.JournalState(q_uuid="q", twin_uuid="twin", namespace="ns")
    state.twin_existed = twin_existed
    return state


def test_collect_ids_reads_id_shaped_keys_only() -> None:
    params = {
        "q_uuid": "q",
        "nodes": [{"uuid": "a", "name": "not-an-id", "labels": ["Entity"]}],
        "entity_edges": [{"uuid": "e", "source_node_uuid": "a", "target_node_uuid": "b"}],
        "entity_edge_uuids": ["e", "f"],
        "uuids": ["g"],
        "targets": [{"uuid": "p", "position": 0}],
        "content": "uuid",
    }
    assert undo.collect_ids(params, exclude=("q",)) == {"a", "b", "e", "f", "g", "p"}
    assert undo.mentions_conflicts({"rows": [{"kept_edge_uuid": "e"}]})
    assert not undo.mentions_conflicts(params)


def test_a_statement_owns_only_its_own_changes() -> None:
    state = _state()
    a0 = _node("a", summary="old", weight=1)
    a1 = _node("a", summary="new", weight=1)
    state.record(_keyed(a0), _keyed(a1, _node("c")))
    assert set(state.created) == {"node:c"}
    assert state.owned["node:a"]["props"] == {"summary": ["old", "new"]}

    # Another writer changes ``weight`` between two statements: never the publish's.
    a2 = _node("a", summary="new", weight=2)
    a3 = _node("a", summary="newer", weight=2)
    state.record(_keyed(a2), _keyed(a3))
    assert state.owned["node:a"]["props"] == {"summary": ["old", "newer"]}

    # Another writer changes ``summary`` between two changes by the publish: undo goes back to
    # the other writer's value, not past it.
    state.record(_keyed(_node("a", summary="theirs", weight=2)), _keyed(_node("a", summary="mine", weight=2)))
    assert state.owned["node:a"]["props"]["summary"] == ["theirs", "mine"]


def test_created_edges_are_deleted_wherever_they_are_now() -> None:
    state = _state()
    state.record({}, _keyed(_edge("n", "a", "c")))
    # Another writer moved the new edge to a new endpoint after the publish created it.
    current = _keyed(_edge("n", "s", "c"))
    plan = undo.plan_undo(state, current)
    assert [params for _, params in plan["edges"]] == [{"uuid": "n", "start": "s", "end": "c"}]
    assert plan["edges"][0][0].endswith(" DELETE x")


def test_a_preexisting_fact_moved_by_another_writer_is_restored_not_deleted() -> None:
    state = _state()
    before = _edge("e", "a", "b", fact="Paris", fact_embedding=[1.0, 0.0])
    after = _edge("e", "a", "b", fact="Paris", fact_embedding=[0.0, 1.0], expired_at="t1")
    state.record(_keyed(before), _keyed(after))
    moved = _edge("e", "s", "b", fact="Paris", fact_embedding=[0.0, 1.0], expired_at="t1", weight=1.1)
    plan = undo.plan_undo(state, _keyed(moved))
    assert plan["edges"] == [] and plan["nodes"] == []
    [(cypher, params)] = plan["restores"]
    assert cypher.startswith("MATCH (a)-[x:`RELATES_TO` {uuid: $uuid}]->(b) WHERE a.uuid = $start")
    assert "x.`fact_embedding` = vecf32($p" in cypher and cypher.endswith("REMOVE x.`expired_at`")
    assert params["start"] == "s" and "weight" not in cypher


def test_created_nodes_are_deleted_only_when_nothing_else_links_to_them() -> None:
    state = _state()
    state.record({}, _keyed(_node("c"), _node("d")))
    plan = undo.plan_undo(state, _keyed(_node("c"), _node("d"), _node("twin", ["Episodic"])))
    assert [params["uuid"] for _, params in plan["nodes"]] == ["c", "d"]
    for cypher, params in plan["nodes"]:
        assert "WHERE outside = 0 DETACH DELETE x" in cypher
        assert params["twin_uuid"] == "twin"  # links to the twin, removed last, do not count


def test_restores_handle_vectors_unusual_names_labels_and_other_writers() -> None:
    state = _state()
    before = _node("a", summary="old", name_embedding=[1.0, 0.0], **{"date-of-birth": "1815", "seen": 1})
    after = _node("a", ["Entity", "Person"], summary="new", name_embedding=[0.0, 1.0], seen=2)
    state.record(_keyed(before), _keyed(after))
    # Another writer changed ``seen`` after the publish wrote it; that value stays.
    cur = _node("a", ["Entity", "Person"], summary="new", name_embedding=[0.0, 1.0], seen=3)
    [(cypher, params)] = undo.plan_undo(state, _keyed(cur))["restores"]
    assert cypher.startswith("MATCH (x:`Entity` {uuid: $uuid}) SET ")
    assert "x.`summary` = $p" in cypher and "x.`name_embedding` = vecf32($p" in cypher
    assert "x += $odd" in cypher and params["odd"] == {"date-of-birth": "1815"}
    assert "seen" not in cypher
    assert cypher.endswith("REMOVE x:`Person`")
    # A rerun after a partial undo changes nothing more.
    assert undo.plan_undo(state, _keyed(before))["restores"] == []


def test_conflict_records_are_matched_by_their_natural_key() -> None:
    state = _state()
    old = {"kind": "conflict", "uuid": "older", "labels": ["EdgeInvalidationConflict"], "start": None,
           "end": None, "props": {"uuid": "older", "kept_edge_uuid": "e", "cause_edge_uuid": "n",
                                  "group_id": "ns", "seen_count": 1}}
    new = {**old, "props": {**old["props"], "seen_count": 2}}
    state.record(_keyed(old), _keyed(new))
    [(cypher, params)] = undo.plan_undo(state, _keyed(new))["restores"]
    assert "{kept_edge_uuid: $kept, cause_edge_uuid: $cause}" in cypher
    assert params["kept"] == "e" and params["group"] == "ns"


class _Store:
    """Answers the undo's reads from a list of records and records every statement."""

    def __init__(self, records: list[dict[str, Any]], *, committed: int = 0, twin: int = 1) -> None:
        self.records = records
        self.committed = committed
        self.twin = twin
        self.seen: list[str] = []

    def __call__(self, cypher: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.seen.append(cypher)
        if cypher == undo.COMMITTED_CYPHER:
            return [{"committed": self.committed}]
        if cypher == undo.TWIN_CYPHER:
            return [{"present": self.twin}]
        kind = {undo.NODE_SNAPSHOT_CYPHER: "node", undo.EDGE_SNAPSHOT_CYPHER: "edge",
                undo.CONFLICT_SNAPSHOT_CYPHER: "conflict"}.get(cypher)
        if kind is not None:
            return [
                {"kind": r["kind"], "uuid": r["uuid"], "labels": r["labels"], "start_uuid": r["start"],
                 "end_uuid": r["end"], "props": r["props"]}
                for r in self.records
                if r["kind"] == kind and r["uuid"] in params["ids"]
            ]
        if "DETACH DELETE x" in cypher:
            return [{"deleted": 1}]
        return []


def test_undo_reads_back_a_statement_that_never_reported_and_removes_the_twin_last() -> None:
    state = _state()
    state.apply({"stmt": 1, "ids": ["c"], "conflicts": False, "before": {}})
    store = _Store([_node("c")])
    cleaned: list[tuple[str, str]] = []
    assert undo.undo_publish(state, store, lambda q, t: cleaned.append((q, t))) is True
    # The barrier first: a commit statement still in flight finishes before the committed check.
    assert store.seen[:2] == [undo.BARRIER_CYPHER, undo.COMMITTED_CYPHER]
    assert any("DETACH DELETE x" in cypher for cypher in store.seen)
    assert cleaned == [("q", "twin")]
    assert store.seen[-1] == undo.DELETE_TWIN_CYPHER
    assert "linked = 0" in undo.DELETE_TWIN_CYPHER  # a twin the queue node links is never deleted


def test_undo_leaves_a_committed_publish_and_a_twin_that_already_existed() -> None:
    store = _Store([], committed=1)
    assert undo.undo_publish(_state(), store, lambda q, t: pytest.fail("committed")) is False
    assert store.seen == [undo.BARRIER_CYPHER, undo.COMMITTED_CYPHER]
    store = _Store([])
    undo.undo_publish(_state(twin_existed=True), store, lambda q, t: pytest.fail("not created"))
    assert undo.DELETE_TWIN_CYPHER not in store.seen


def _rows_query(records: list[dict[str, Any]], *, twin: int = 0) -> Any:
    store = _Store(records, twin=twin)

    async def query(cypher: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return store(cypher, params)

    return query, store


async def test_journal_file_round_trips_and_keeps_awkward_values(tmp_path: Path) -> None:
    records: list[dict[str, Any]] = [_node("a", score=float("nan"), summary="old")]
    query, _store = _rows_query(records)
    journal = undo.PublishUndoJournal(query, q_uuid="q", twin_uuid="twin", namespace="ns", db_path=tmp_path / "g.rdb")
    stmt = await journal.before({"nodes": [{"uuid": "a"}], "q_uuid": "q"})
    records[0] = _node("a", score=float("nan"), summary="new")
    await journal.after(stmt)
    loaded = undo.load_journal(journal.path)
    assert loaded.twin_existed is False
    assert loaded.owned["node:a"]["props"] == {"summary": ["old", "new"]}
    with journal.path.open("a", encoding="utf-8") as handle:
        handle.write('{"stmt": 2, "bef')  # torn last line
    assert undo.load_journal(journal.path).owned["node:a"]["props"] == {"summary": ["old", "new"]}
    # An event appended after the torn line (an undo's read-back) still reads, on its own line.
    undo.append_event(journal.path, {"undo_failed": True})
    loaded = undo.load_journal(journal.path)
    assert loaded.failed_attempts == 1 and loaded.owned["node:a"]["props"] == {"summary": ["old", "new"]}
    journal.discard()
    assert not journal.path.exists()
    journal.append({"stmt": 9, "after": {}})  # a late write after the discard
    assert not journal.path.exists()  # never brings back a file with no header


async def test_a_value_that_cannot_be_journaled_keeps_the_undo_in_memory(tmp_path: Path) -> None:
    query, _store = _rows_query([_node("a", odd=object())])
    journal = undo.PublishUndoJournal(query, q_uuid="q", twin_uuid="twin", namespace="ns", db_path=tmp_path / "g.rdb")
    path = journal.path
    stmt = await journal.before({"uuid": "a"})
    assert journal.path is None and not path.exists()
    assert stmt in journal.state.pending  # the in-process undo still has it


def _journal_file(db: Path, namespace: str, seq: int, events: list[dict[str, Any]]) -> Path:
    directory = undo.journal_dir(db)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{undo._namespace_tag(namespace)}-{seq:020d}-abcd1234.jsonl"
    header = {"version": undo.JOURNAL_VERSION, "q_uuid": f"q{seq}", "twin_uuid": f"t{seq}",
              "namespace": namespace, "seq": seq}
    path.write_text("\n".join([json.dumps(header), *map(json.dumps, events)]) + "\n", encoding="utf-8")
    return path


def test_recovery_runs_newest_first_sets_aside_unreadable_files_and_keeps_failed_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "g.rdb"
    old = _journal_file(db, "ns", 1, [])
    new = _journal_file(db, "other", 2, [])
    bad = _journal_file(db, "ns", 3, [])
    bad.write_text("not json\n", encoding="utf-8")
    order: list[str] = []

    def fake_undo(state: undo.JournalState, query: Any, cleanup: Any, persist: Any = None) -> bool:
        order.append(state.q_uuid)
        if state.q_uuid == "q1":
            raise OSError("still unavailable")
        return True

    monkeypatch.setattr(undo, "undo_publish", fake_undo)
    counts = undo.recover_publish_undo_journals(db, lambda *_: [], lambda q, t: None)
    assert order == ["q2", "q1"]  # the unreadable newest file is set aside, then newest first
    assert counts == {"undone": 1, "committed": 0, "unreadable": 1, "failed": 1}
    assert old.exists() and not new.exists()
    assert bad.with_name(bad.name + ".unreadable").exists()
    assert undo.namespace_journals(db, "ns") == [old]


class _Locks:
    def __init__(self) -> None:
        import threading

        self.lock = threading.Lock()

    @contextlib.asynccontextmanager
    async def hold_async(self, keys: Any) -> Any:
        yield

    @contextlib.contextmanager
    def hold(self, keys: Any, *, deadline: float | None = None) -> Any:
        if not self.lock.acquire(timeout=max(0.0, (deadline or time.monotonic()) - time.monotonic())):
            raise TimeoutError
        try:
            yield
        finally:
            self.lock.release()


class _Repo:
    def __init__(self, path: Path | None) -> None:
        self.fence_locks = _Locks()
        self.path = path
        self.executed: list[str] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, *, timeout_s: float | None = None
    ) -> list[dict[str, Any]]:
        assert timeout_s is not None  # an undo query is always bounded
        self.executed.append(query)
        return []


class _ResponseError(Exception):
    """Named like redis' server error reply."""


_ResponseError.__name__ = "ResponseError"


class _Graph:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def query(self, cypher: str, params: dict[str, Any]) -> Any:
        self.calls.append(cypher)
        if cypher == "BAD":
            raise _ResponseError("syntax error")
        if cypher == undo.TWIN_CYPHER:
            from types import SimpleNamespace

            return SimpleNamespace(header=[(1, "present")], result_set=[[0]])
        return None


class _Base:
    def __init__(self, graph: _Graph) -> None:
        self.graph = graph


class _Fence:
    claim = ClaimFence("q", "w", "t", "ns", "twin")


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    import menhir.infrastructure.publish_fence as pf

    monkeypatch.setattr(pf, "claim_lock_key", lambda repo, claim, error: "ns")
    monkeypatch.setattr(fk, "cleanup_unlinked_twin", lambda repo, **kw: None)
    repo = _Repo(tmp_path / "g.rdb")
    return fk._build_shared_falkor_session_class(_Base, repo)(_Graph()), repo


async def test_each_statement_is_journaled_and_a_refused_one_changed_nothing(session: Any) -> None:
    sess, _repo = session
    journals: list[undo.PublishUndoJournal] = []

    async def body(tx: Any, publish_fence: Any) -> None:
        journals.append(tx.publish_undo)
        await tx.run([("CREATE (:A {uuid: $uuid})", {"uuid": "a"}), ("CREATE (:B {uuid: $uuid})", {"uuid": "b"})])
        await tx.run("MATCH (q {uuid: $q_uuid}) SET q.x = 1", q_uuid="q")
        with pytest.raises(_ResponseError):
            await tx.run("BAD", uuid="c")
        state = tx.publish_undo.state
        assert state.pending == {}  # every statement was read back, or refused

    await sess.execute_write(body, publish_fence=_Fence())
    [journal] = journals
    assert journal.state.twin_existed is False
    assert not journal.path.exists()  # discarded after the commit
    statements = [c for c in sess.graph.calls if not c.startswith(("UNWIND $ids", "MATCH (n:`Edge", "MATCH (g:Episodic"))]
    assert statements == ["CREATE (:A {uuid: $uuid})", "CREATE (:B {uuid: $uuid})", "MATCH (q {uuid: $q_uuid}) SET q.x = 1", "BAD"]


@pytest.mark.parametrize("error", [RuntimeError("failed"), PublishFenced("erasing_ops"), asyncio.CancelledError()],
                         ids=["failure", "veto", "cancel"])
async def test_every_failed_publish_is_undone_to_the_end(
    session: Any, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    sess, _repo = session
    finished: list[bool] = []

    def slow_undo(state: undo.JournalState, query: Any, cleanup: Any, persist: Any = None) -> bool:
        time.sleep(0.2)
        finished.append(True)
        return True

    monkeypatch.setattr(undo, "undo_publish", slow_undo)

    async def body(tx: Any, publish_fence: Any) -> None:
        await tx.run("CREATE (:A {uuid: $uuid})", uuid="a")
        raise error

    task = asyncio.ensure_future(sess.execute_write(body, publish_fence=_Fence()))
    await asyncio.sleep(0.05)
    task.cancel()  # a second cancel arrives while the undo runs
    with pytest.raises((type(error), asyncio.CancelledError)):
        await task
    assert finished == [True]  # the lock was held until the undo finished
    # The finished undo dropped its journal even though a cancel interrupted the wait for it.
    assert undo.namespace_journals(_repo.path, "ns") == []


async def test_a_namespace_with_an_unfinished_undo_refuses_new_publishes(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sess, repo = session
    _journal_file(repo.path, "ns", 1, [])
    monkeypatch.setattr(undo, "undo_publish", lambda *a: (_ for _ in ()).throw(OSError("unavailable")))

    async def body(tx: Any, publish_fence: Any) -> None:
        pytest.fail("must not publish on top of an unfinished undo")

    with pytest.raises(PublishFenced, match="rollback_pending"):
        await sess.execute_write(body, publish_fence=_Fence())

    monkeypatch.setattr(undo, "undo_publish", lambda *a: True)
    ran: list[bool] = []

    async def ok(tx: Any, publish_fence: Any) -> None:
        ran.append(True)

    await sess.execute_write(ok, publish_fence=_Fence())
    assert ran == [True] and undo.namespace_journals(repo.path, "ns") == []


def test_a_type_change_is_a_change() -> None:
    state = _state()
    state.record(_keyed(_node("a", weight=1)), _keyed(_node("a", weight=1.0)))
    assert state.owned["node:a"]["props"] == {"weight": [1, 1.0]}
    assert not undo._same(True, 1) and undo._same(float("nan"), float("nan"))


def test_an_edge_moved_during_a_statement_is_not_counted_as_created() -> None:
    state = _state()
    state.record(_keyed(_edge("e", "a", "b", fact="x")), _keyed(_edge("e", "s", "b", fact="y")))
    assert state.created == {}
    plan = undo.plan_undo(state, _keyed(_edge("e", "s", "b", fact="y")))
    assert plan["edges"] == []  # restored where it is, not deleted
    [(cypher, params)] = plan["restores"]
    assert "x.`fact` = $p" in cypher and params["start"] == "s"


def test_a_twin_that_already_existed_gets_its_properties_and_context_back() -> None:
    state = _state(twin_existed=True)
    state.apply({"twin_context": [{"kind": "previous_episode", "target": "p1",
                                   "props": {"kind": "previous_episode", "position": 0}}]})
    twin0 = _node("twin", ["Episodic"], content="old")
    twin1 = _node("twin", ["Episodic"], content="new")
    state.record(_keyed(twin0), _keyed(twin1))
    [(cypher, _params)] = undo.plan_undo(state, _keyed(twin1))["restores"]
    assert cypher.startswith("MATCH (x:`Episodic` {uuid: $uuid}) SET x.`content`")
    current = [
        {"kind": "previous_episode", "target": "p1", "props": {"kind": "previous_episode", "position": 3}},
        {"kind": "repair_turn", "target": "t9", "props": {"kind": "repair_turn"}},
    ]
    restore, delete = undo.plan_twin_context(state, current)
    assert "SET x.`position` = $p" in restore[0] and restore[1]["target"] == "p1"
    assert delete[0].endswith("DELETE x") and delete[1]["target"] == "t9"


def test_a_read_back_is_journaled_so_a_retry_does_not_read_it_again(tmp_path: Path) -> None:
    db = tmp_path / "g.rdb"
    path = _journal_file(db, "ns", 1, [{"twin_existed": True, "stmt": 1, "ids": ["c"], "conflicts": False,
                                        "before": {}}])
    store = _Store([_node("c")])

    def failing(cypher: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "DETACH DELETE x" in cypher:
            raise OSError("lost")
        return store(cypher, params)

    assert undo.finish_journals([path], failing, lambda q, t: None)["failed"] == 1
    state = undo.load_journal(path)
    assert state.pending == {} and "node:c" in state.created  # read back once, and kept
    assert state.failed_attempts == 1


def test_a_namespace_hold_turns_permanent_after_repeated_failures_or_an_unreadable_file(
    tmp_path: Path,
) -> None:
    db = tmp_path / "g.rdb"
    assert undo.namespace_hold_reason(db, "ns") is None
    path = _journal_file(db, "ns", 1, [])
    assert undo.namespace_hold_reason(db, "ns") == "rollback_pending"
    for _ in range(undo.UNDO_FAILURE_LIMIT):
        undo.append_event(path, {"undo_failed": True})
    assert undo.namespace_hold_reason(db, "ns") == "rollback_failed"
    path.unlink()
    path.with_name(path.name + ".unreadable").write_text("x", encoding="utf-8")
    assert undo.namespace_hold_reason(db, "ns") == "rollback_unreadable"
    assert undo.namespace_hold_reason(db, "other") is None
    from menhir.infrastructure.fence_reasons import fence_reason_class

    assert fence_reason_class("rollback_failed") == fence_reason_class("rollback_unreadable") == "permanent"
    assert fence_reason_class("rollback_pending") == fence_reason_class("undo_journal_unwritable") == "transient"


async def test_an_undo_with_no_journal_file_still_holds_its_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    import menhir.infrastructure.publish_fence as pf

    monkeypatch.setattr(pf, "claim_lock_key", lambda repo, claim, error: "ns")
    monkeypatch.setattr(fk, "cleanup_unlinked_twin", lambda repo, **kw: None)
    repo = _Repo(None)  # no file: the journal lives in memory only
    sess = fk._build_shared_falkor_session_class(_Base, repo)(_Graph())
    monkeypatch.setattr(undo, "undo_publish", lambda *a: (_ for _ in ()).throw(OSError("unavailable")))

    async def fails(tx: Any, publish_fence: Any) -> None:
        await tx.run("CREATE (:A {uuid: $uuid})", uuid="a")
        raise RuntimeError("failed")

    with pytest.raises(RuntimeError):
        await sess.execute_write(fails, publish_fence=_Fence())
    assert fk.finish_namespace_undos(repo, "ns", wait_s=1) == "rollback_pending"

    async def body(tx: Any, publish_fence: Any) -> None:
        pytest.fail("must not publish on top of an unfinished undo")

    with pytest.raises(PublishFenced, match="rollback_pending"):
        await sess.execute_write(body, publish_fence=_Fence())
    monkeypatch.setattr(undo, "undo_publish", lambda *a: True)
    assert fk.finish_namespace_undos(repo, "ns", wait_s=1) is None


def test_the_early_check_does_not_wait_out_a_running_publish(tmp_path: Path) -> None:
    repo = _Repo(tmp_path / "g.rdb")
    _journal_file(repo.path, "ns", 1, [])
    with repo.fence_locks.hold(["ns"], deadline=time.monotonic() + 1):
        started = time.monotonic()
        assert fk.finish_namespace_undos(repo, "ns", wait_s=0.1) is None  # the publish checks again
        assert time.monotonic() - started < 1


class _SlowGraph(_Graph):
    def __init__(self) -> None:
        super().__init__()
        self.finished: list[str] = []

    async def query(self, cypher: str, params: dict[str, Any]) -> Any:
        if cypher.startswith("SLOW"):
            await asyncio.sleep(0.2)
            self.finished.append(cypher)
            return None
        return await super().query(cypher, params)


async def test_a_cancel_waits_for_the_statement_already_sent_and_reads_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import menhir.infrastructure.publish_fence as pf

    monkeypatch.setattr(pf, "claim_lock_key", lambda repo, claim, error: "ns")
    monkeypatch.setattr(fk, "cleanup_unlinked_twin", lambda repo, **kw: None)
    repo = _Repo(tmp_path / "g.rdb")
    graph = _SlowGraph()
    sess = fk._build_shared_falkor_session_class(_Base, repo)(graph)
    pending_at_undo: list[dict[int, Any]] = []

    def record_undo(state: undo.JournalState, query: Any, cleanup: Any, persist: Any = None) -> bool:
        pending_at_undo.append(dict(state.pending))
        return True

    monkeypatch.setattr(undo, "undo_publish", record_undo)

    async def body(tx: Any, publish_fence: Any) -> None:
        await tx.run("SLOW SET", uuid="a")

    task = asyncio.ensure_future(sess.execute_write(body, publish_fence=_Fence()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert graph.finished == ["SLOW SET"]
    assert pending_at_undo == [{}]  # it was read back before the undo started
