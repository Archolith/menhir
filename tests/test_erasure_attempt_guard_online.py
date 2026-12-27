"""Online checked-delete tests (ADR 0028 step 1, unit 2) against a real fence node, both engines.

Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test ``FalkorLiteRepository``. Every
scenario runs on both engines via the ``engine`` parametrization. Marked ``online`` so CI runs them
(they are skipped locally without infrastructure), matching ``test_erasure_fence_attempts_online.py``.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid as uuidlib
from collections.abc import Callable
from typing import Any

import pytest

from menhir.infrastructure.erasure_attempt_guard import (
    ErasureAttempt,
    ErasureUnsealedTargetError,
    run_checked,
)
from menhir.infrastructure.erasure_fence import (
    ErasureAttemptLostError,
    attempt_entry,
    release_attempt,
    take_attempt,
)
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jTransaction

ENGINES = ["neo4j", "falkor"]

#: Bound on every wait in the tests: a stuck schedule fails the test instead of hanging.
_RACE_WAIT_S = 10.0

#: Bound on the Falkor fence hold taken after a failed ``work``: the hold must be free again.
_HOLD_DEADLINE_S = 2.0


def _owns_true() -> bool:
    return True


def _freeze(value: Any) -> Any:
    """A comparable, hashable rendering of a property value (lists and maps included)."""
    if isinstance(value, dict):
        return tuple(sorted((str(k), _freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _props(raw: Any) -> tuple[tuple[str, Any], ...]:
    """Sorted property items of a node or relationship, without the fence lock nonce."""
    items = raw.items() if isinstance(raw, dict) else []
    return tuple(
        sorted((str(k), _freeze(v)) for k, v in items if k != "lock_nonce")
    )


class _Rig:
    """A fence node on one engine, with the namespace and test tag its data is scoped to."""

    def __init__(self, repo: Any, engine: str) -> None:
        self.repo = repo
        self.engine = engine
        self.tag = f"guard-{uuidlib.uuid4().hex[:8]}"
        self.ns = f"{self.tag}-ns"
        #: The scrub only accepts canonical uuids, so this one cannot carry the tag.
        self.gone = str(uuidlib.uuid4())
        self.adapter = MemoryGraphAdapter(neo4j=repo)

    def fence(self) -> dict[str, Any]:
        rows = self.repo.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) "
            "RETURN coalesce(f.erasure_epoch, 0) AS epoch, "
            "coalesce(f.erasing_ops, []) AS ops, coalesce(f.erasing_attempts, []) AS attempts",
            params={"k": self.ns},
        )
        if not rows:
            return {"epoch": 0, "ops": [], "attempts": []}
        return {
            "epoch": int(rows[0]["epoch"]),
            "ops": list(rows[0]["ops"] or []),
            "attempts": list(rows[0]["attempts"] or []),
        }

    def snapshot(self) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
        """Full sorted snapshot of this rig's data: every node and every relationship between them.

        A node belongs to the rig when it carries the rig's test tag or one of its namespace
        properties equals ``rig.ns``. Nodes are identified by their properties only (``labels(n)``
        and ``properties(n)``, no element ids), so the snapshot works on Neo4j and Falkor alike.
        """
        node_rows = self.repo.execute(
            "MATCH (n) WHERE n.test_tag = $tag OR n.group_id = $ns OR n.namespace = $ns "
            "OR n.namespace_key = $ns "
            "RETURN labels(n) AS labels, properties(n) AS props",
            params={"tag": self.tag, "ns": self.ns},
        )
        # Sorted by repr: values under one property name can differ in type between nodes.
        nodes = sorted(
            (
                (tuple(sorted(str(label) for label in row["labels"])), _props(row["props"]))
                for row in node_rows
            ),
            key=repr,
        )
        rel_rows = self.repo.execute(
            "MATCH (a)-[r]->(b) "
            "WHERE a.test_tag = $tag OR a.group_id = $ns OR a.namespace = $ns "
            "OR a.namespace_key = $ns OR b.test_tag = $tag OR b.group_id = $ns "
            "OR b.namespace = $ns OR b.namespace_key = $ns "
            "RETURN type(r) AS type, properties(a) AS a, properties(b) AS b, "
            "properties(r) AS props",
            params={"tag": self.tag, "ns": self.ns},
        )
        rels = sorted(
            (
                (str(row["type"]), _props(row["a"]), _props(row["b"]), _props(row["props"]))
                for row in rel_rows
            ),
            key=repr,
        )
        return tuple(nodes), tuple(rels)

    def cleanup(self) -> None:
        self.repo.execute(
            "MATCH (n) WHERE n.test_tag = $tag OR n.group_id = $ns OR n.namespace = $ns "
            "OR n.namespace_key = $ns DETACH DELETE n",
            params={"tag": self.tag, "ns": self.ns},
        )


@pytest.fixture(params=ENGINES)
def engine(request) -> str:
    return request.param


@pytest.fixture
def rig(engine, request):
    if engine == "neo4j":
        repo = request.getfixturevalue("test_neo4j_repo")
        r = _Rig(repo, engine)
        try:
            yield r
        finally:
            r.cleanup()
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(
        request.getfixturevalue("tmp_path") / "guard.rdb", database="menhir_guard_test"
    )
    r = _Rig(repo, engine)
    try:
        yield r
    finally:
        try:
            r.cleanup()
        finally:
            repo.close(force=True)


def _seed_nodes(repo: Any, ns: str, n: int = 3) -> None:
    for i in range(n):
        repo.execute(
            "CREATE (:Episodic {uuid: $u, group_id: $ns, namespace: $ns, name: $u, content: $u})",
            params={"u": f"{ns}-m{i}", "ns": ns},
        )


def _delete_episodes(ns: str):
    """Work callable deleting only this namespace's ``:Episodic`` nodes (never the fence)."""

    def work(store: Any) -> list[dict]:
        return store.execute(
            "MATCH (n:Episodic {namespace: $ns}) DETACH DELETE n", params={"ns": ns}
        )

    return work


def _seed_fence(rig: _Rig, op: str, attempt: str | None) -> None:
    take_attempt(rig.repo, op, [rig.ns], "seed", _owns_true)
    rig.repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) "
        "SET f.erasing_attempts = $entries",
        params={"k": rig.ns, "entries": [attempt_entry(op, attempt)] if attempt else []},
    )


# ---------------------------------------------------------------------------------------------
# the six real guarded methods: a replaced attempt changes nothing, the owner's call does the work
# ---------------------------------------------------------------------------------------------
class _GuardedCase:
    """One real guarded erase method: its seed, its call under an attempt, and its effect check."""

    def __init__(
        self,
        name: str,
        seed: Callable[[_Rig], None],
        call: Callable[[_Rig, ErasureAttempt], Any],
        effect: Callable[[_Rig, Any], None],
    ) -> None:
        self.name = name
        self.seed = seed
        self.call = call
        self.effect = effect


def _seed_memory(rig: _Rig) -> None:
    rig.repo.execute(
        "CREATE (:Episodic {uuid: $q, group_id: $ns, namespace: $ns, "
        "processing_state: 'READY', content: 'a memory', test_tag: $tag})",
        params={"q": f"{rig.tag}-q", "ns": rig.ns, "tag": rig.tag},
    )


def _call_memory(rig: _Rig, attempt: ErasureAttempt) -> dict[str, object]:
    return rig.adapter.delete_memory_detailed(
        f"{rig.tag}-q", scope_namespace=rig.ns, attempt=attempt
    )


def _effect_memory(rig: _Rig, result: dict[str, object]) -> None:
    assert result["touched"] is True, result
    assert _node_count(rig, f"{rig.tag}-q") == 0


def _seed_gone(rig: _Rig) -> None:
    """No node for the erased uuid; only a fact edge that still carries its text."""
    rig.repo.execute(
        "CREATE (a:Entity {uuid: $a, name: 'a', group_id: $ns, namespace: $ns, test_tag: $tag}) "
        "CREATE (b:Entity {uuid: $b, name: 'b', group_id: $ns, namespace: $ns, test_tag: $tag}) "
        "CREATE (a)-[:RELATES_TO {uuid: $edge, fact: 'text about gone', episodes: [$gone], "
        "namespace: $ns, group_id: $ns}]->(b)",
        params={
            "a": f"{rig.tag}-a",
            "b": f"{rig.tag}-b",
            "edge": f"{rig.tag}-edge",
            "gone": rig.gone,
            "ns": rig.ns,
            "tag": rig.tag,
        },
    )


def _call_gone_scoped(rig: _Rig, attempt: ErasureAttempt) -> dict[str, object]:
    gone = rig.gone
    return rig.adapter.delete_memory_detailed(
        gone, erased_uuids=[gone], scope_namespace=rig.ns, attempt=attempt
    )


def _call_gone_unscoped(rig: _Rig, attempt: ErasureAttempt) -> dict[str, object]:
    gone = rig.gone
    return rig.adapter.delete_memory_detailed(
        gone, erased_uuids=[gone], scope_namespace=None, attempt=attempt
    )


def _effect_gone(rig: _Rig, result: dict[str, object]) -> None:
    assert result["derived_edges_deleted"] == 1, result
    assert _edge_count(rig, f"{rig.tag}-edge") == 0


def _seed_namespace(rig: _Rig) -> None:
    """A :Todo with a :TodoLocation child plus an :Episodic, all in the namespace."""
    rig.repo.execute(
        "CREATE (t:Todo {uuid: $todo, namespace: $ns, test_tag: $tag}) "
        "CREATE (t)-[:HAS_LOCATION]->(:TodoLocation {uuid: $loc, test_tag: $tag}) "
        "CREATE (:Episodic {uuid: $q, group_id: $ns, namespace: $ns, "
        "processing_state: 'READY', content: 'a memory', test_tag: $tag})",
        params={
            "todo": f"{rig.tag}-todo",
            "loc": f"{rig.tag}-tloc",
            "q": f"{rig.tag}-q",
            "ns": rig.ns,
            "tag": rig.tag,
        },
    )


def _call_namespace(rig: _Rig, attempt: ErasureAttempt) -> int:
    return rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=attempt)


def _effect_namespace(rig: _Rig, result: int) -> None:
    assert result >= 3, result
    for uuid in (f"{rig.tag}-todo", f"{rig.tag}-tloc", f"{rig.tag}-q"):
        assert _node_count(rig, uuid) == 0, uuid


def _seed_turn(rig: _Rig) -> None:
    rig.repo.execute(
        "CREATE (:TurnEvidence {turn_id: $t, turn_key: $t, namespace: $ns, role: 'user', "
        "text: 'a text', test_tag: $tag})",
        params={"t": f"{rig.tag}-turn", "ns": rig.ns, "tag": rig.tag},
    )


def _call_turn(rig: _Rig, attempt: ErasureAttempt) -> int:
    return rig.adapter.purge_turn_evidence(rig.ns, attempt=attempt)


def _effect_turn(rig: _Rig, result: int) -> None:
    assert result == 1, result
    assert _node_count(rig, f"{rig.tag}-turn") == 0


def _seed_scrub(rig: _Rig) -> None:
    """A survivor whose merge_audit copied the erased uuid."""
    entry = json.dumps(
        {
            "survivor_uuid": f"{rig.tag}-s",
            "absorbed_uuid": rig.gone,
            "snapshot": {"k": ["x", rig.gone]},
        }
    )
    rig.repo.execute(
        "CREATE (:Entity {uuid: $s, name: 's', group_id: $ns, namespace: $ns, test_tag: $tag, "
        "merge_audit: [$entry]})",
        params={"s": f"{rig.tag}-s", "ns": rig.ns, "tag": rig.tag, "entry": entry},
    )


def _call_scrub(rig: _Rig, attempt: ErasureAttempt) -> dict[str, object]:
    return rig.adapter.scrub_merge_audit_for_episodes(
        [rig.gone], namespace=rig.ns, attempt=attempt
    )


def _effect_scrub(rig: _Rig, result: dict[str, object]) -> None:
    assert result["merge_audits_tombstoned"] == 1, result
    rows = rig.repo.execute(
        "MATCH (s:Entity {uuid: $s}) RETURN s.merge_audit AS audit",
        params={"s": f"{rig.tag}-s"},
    )
    assert rows, "the survivor is gone"
    entries = [json.loads(str(entry)) for entry in (rows[0]["audit"] or [])]
    assert [entry.get("erased") for entry in entries] == [True], entries


_GUARDED_CASES = [
    _GuardedCase("memory_delete", _seed_memory, _call_memory, _effect_memory),
    _GuardedCase("already_gone_scoped", _seed_gone, _call_gone_scoped, _effect_gone),
    _GuardedCase("already_gone_unscoped", _seed_gone, _call_gone_unscoped, _effect_gone),
    _GuardedCase("namespace_delete", _seed_namespace, _call_namespace, _effect_namespace),
    _GuardedCase("turn_purge", _seed_turn, _call_turn, _effect_turn),
    _GuardedCase("scrub", _seed_scrub, _call_scrub, _effect_scrub),
]


def _node_count(rig: _Rig, uuid: str) -> int:
    rows = rig.repo.execute(
        "MATCH (n) WHERE n.uuid = $u OR n.turn_id = $u RETURN count(n) AS c", params={"u": uuid}
    )
    return int(rows[0]["c"]) if rows else 0


def _edge_count(rig: _Rig, uuid: str) -> int:
    rows = rig.repo.execute(
        "MATCH ()-[r]->() WHERE r.uuid = $u RETURN count(r) AS c", params={"u": uuid}
    )
    return int(rows[0]["c"]) if rows else 0


@pytest.mark.online
@pytest.mark.parametrize("case", _GUARDED_CASES, ids=lambda case: case.name)
def test_a_replaced_attempt_changes_nothing(rig, case: _GuardedCase) -> None:
    op = uuidlib.uuid4().hex
    case.seed(rig)
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
    take_attempt(rig.repo, op, [rig.ns], "B", _owns_true)  # B replaced A
    snapshot = rig.snapshot()

    with pytest.raises(ErasureAttemptLostError):
        case.call(rig, ErasureAttempt(op, "A"))
    assert rig.snapshot() == snapshot


@pytest.mark.online
@pytest.mark.parametrize("case", _GUARDED_CASES, ids=lambda case: case.name)
def test_a_replaced_attempt_changes_nothing_after_b_released(rig, case: _GuardedCase) -> None:
    op = uuidlib.uuid4().hex
    case.seed(rig)
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
    take_attempt(rig.repo, op, [rig.ns], "B", _owns_true)  # B replaced A
    release_attempt(rig.repo, op, "B")
    snapshot = rig.snapshot()

    with pytest.raises(ErasureAttemptLostError):
        case.call(rig, ErasureAttempt(op, "A"))
    assert rig.snapshot() == snapshot


@pytest.mark.online
@pytest.mark.parametrize("case", _GUARDED_CASES, ids=lambda case: case.name)
def test_the_owning_attempt_does_the_work(rig, case: _GuardedCase) -> None:
    op = uuidlib.uuid4().hex
    case.seed(rig)
    take_attempt(rig.repo, op, [rig.ns], "B", _owns_true)
    before = rig.snapshot()

    result = case.call(rig, ErasureAttempt(op, "B"))

    case.effect(rig, result)
    assert rig.snapshot() != before


# ---------------------------------------------------------------------------------------------
# rules a/b/c/d against a real fence
# ---------------------------------------------------------------------------------------------
@pytest.mark.online
def test_rule_d_runs_when_our_entry_is_listed(rig) -> None:
    op = uuidlib.uuid4().hex
    _seed_nodes(rig.repo, rig.ns)
    _seed_fence(rig, op, "A")
    before = rig.snapshot()
    out = run_checked(rig.repo, ErasureAttempt(op, "A"), _delete_episodes(rig.ns))
    assert out == []
    assert rig.snapshot() != before  # the guarded delete ran
    assert rig.fence()["attempts"] == [attempt_entry(op, "A")]  # the fence survived it


@pytest.mark.online
def test_rule_a_lost_when_b_took_over_and_graph_unchanged(rig) -> None:
    op = uuidlib.uuid4().hex
    _seed_nodes(rig.repo, rig.ns)
    _seed_fence(rig, op, "B")  # B replaced A
    snapshot = rig.snapshot()

    with pytest.raises(ErasureAttemptLostError):
        run_checked(rig.repo, ErasureAttempt(op, "A"), _delete_episodes(rig.ns))
    assert rig.snapshot() == snapshot


@pytest.mark.online
def test_rule_b_lost_when_no_fence_lists_a_sealed_attempt(rig) -> None:
    op = uuidlib.uuid4().hex
    _seed_nodes(rig.repo, rig.ns)
    snapshot = rig.snapshot()
    with pytest.raises(ErasureAttemptLostError):
        run_checked(rig.repo, ErasureAttempt(op, "A", sealed=True), _delete_episodes(rig.ns))
    assert rig.snapshot() == snapshot


@pytest.mark.online
def test_rule_c_unsealed_target_raises(rig) -> None:
    op = uuidlib.uuid4().hex
    _seed_nodes(rig.repo, rig.ns)
    snapshot = rig.snapshot()
    with pytest.raises(ErasureUnsealedTargetError):
        run_checked(
            rig.repo,
            ErasureAttempt(op, "A", sealed=False),
            _delete_episodes(rig.ns),
            require_listed=True,
        )
    assert rig.snapshot() == snapshot


@pytest.mark.online
def test_a_failure_inside_work_rolls_back_on_neo4j_and_frees_the_hold_on_falkor(rig) -> None:
    """A failure after ``work`` deleted something: Neo4j rolls back, Falkor releases the hold."""
    op = uuidlib.uuid4().hex
    _seed_nodes(rig.repo, rig.ns)
    _seed_fence(rig, op, "A")
    before = rig.snapshot()
    delete = _delete_episodes(rig.ns)

    def work(store: Any) -> list[dict]:
        delete(store)
        raise RuntimeError("boom after the delete")

    with pytest.raises(RuntimeError, match="boom after the delete"):
        run_checked(rig.repo, ErasureAttempt(op, "A"), work)

    if rig.engine == "neo4j":
        assert rig.snapshot() == before  # the whole transaction rolled back
    else:
        assert rig.snapshot() != before  # Falkor has no rollback: the delete stayed
        with rig.repo.fence_locks.hold([rig.ns], deadline=time.monotonic() + _HOLD_DEADLINE_S):
            pass  # the hold was released when ``work`` raised


def _wait_until_tagged_blocked(driver: Any, database: str, tag: str) -> bool:
    """True once the transaction tagged ``tag`` reports a status starting with ``Blocked by``.

    Only B's take is tagged: A runs through the repository, which sets no transaction metadata.
    Nothing else touches this test's fence, so the lock B waits on is A's uncommitted guarded run.
    """
    deadline = time.monotonic() + _RACE_WAIT_S
    with driver.session(database=database) as monitor:
        while time.monotonic() < deadline:
            rows = monitor.run(
                "SHOW TRANSACTIONS YIELD transactionId, status, metaData "
                "RETURN transactionId, status, metaData.guard_race AS who"
            ).data()
            if any(
                row["who"] == tag and str(row["status"]).startswith("Blocked by") for row in rows
            ):
                return True
            time.sleep(0.05)
    return False


class _TaggedWriteStore:
    """A fence store whose write transactions carry a ``guard_race`` tag in their metadata.

    ``take_attempt`` needs only ``execute`` (the epoch pre-read) and ``execute_write`` (the CAS
    round). The write transaction is opened here, on the test's own driver, so ``SHOW
    TRANSACTIONS`` can name it; the class declares no ``cypher_engine`` marker, so the take runs
    the Neo4j path.
    """

    def __init__(self, driver: Any, database: str, repo: Any, tag: str) -> None:
        self._driver = driver
        self._database = database
        self._repo = repo
        self._tag = tag

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: object
    ) -> list[dict[str, Any]]:
        return self._repo.execute(query, params, **kwargs)

    def execute_write(self, work: Callable[[Any], Any], **kwargs: object) -> Any:
        with self._driver.session(database=self._database) as session:
            tx = session.begin_transaction(metadata={"guard_race": self._tag})
            try:
                result = work(Neo4jTransaction(tx))
                tx.commit()
                return result
            except Exception:
                tx.rollback()
                raise


@pytest.mark.online
def test_a_holds_the_fence_open_while_b_waits_to_take(test_neo4j_repo, request) -> None:
    """Neo4j only: A's guarded run locks the fence node; B's take blocks until A commits.

    A runs its whole check-and-delete inside one write transaction, so the lock it takes on the
    fence node is held until A commits. B's real ``take_attempt`` must block on that node lock and
    only get the fence after A has committed its delete -- proven with ``SHOW TRANSACTIONS``, not
    a sleep. B's take then replaces A's entry, so a second guarded run from A loses.
    """
    neo4j = pytest.importorskip("neo4j")
    rig = _Rig(test_neo4j_repo, "neo4j")
    request.addfinalizer(rig.cleanup)
    op = uuidlib.uuid4().hex
    tag = uuidlib.uuid4().hex
    database = os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j")
    driver = neo4j.GraphDatabase.driver(
        os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"),
        auth=(
            os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
            os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        ),
    )
    a_in_tx = threading.Event()
    a_commit = threading.Event()
    b_done = threading.Event()
    outcomes: queue.Queue[tuple[str, Any]] = queue.Queue()
    delete = _delete_episodes(rig.ns)

    def work(store: Any) -> list[dict]:
        rows = delete(store)
        a_in_tx.set()
        if not a_commit.wait(timeout=_RACE_WAIT_S):
            raise RuntimeError("A was never released to commit")
        return rows

    def runner_a() -> None:
        try:
            outcomes.put(("a", run_checked(rig.repo, ErasureAttempt(op, "A"), work)))
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertions below
            outcomes.put(("error", exc))

    def taker_b() -> None:
        try:
            store_b = _TaggedWriteStore(driver, database, rig.repo, tag)
            outcomes.put(("b", take_attempt(store_b, op, [rig.ns], "B", _owns_true)))
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertions below
            outcomes.put(("error", exc))
        finally:
            b_done.set()

    thread_a = threading.Thread(target=runner_a)
    thread_b = threading.Thread(target=taker_b)
    try:
        _seed_nodes(rig.repo, rig.ns, n=2)
        take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
        assert rig.fence()["attempts"] == [attempt_entry(op, "A")]

        thread_a.start()
        assert a_in_tx.wait(timeout=_RACE_WAIT_S), "A never entered its write transaction"
        thread_b.start()
        assert _wait_until_tagged_blocked(driver, database, tag), (
            "B's take never blocked on A's uncommitted fence write"
        )
        assert not b_done.is_set(), "B's take finished while A still held the fence"
        assert thread_a.is_alive(), "A committed before B was seen blocked"
        a_commit.set()
    finally:
        a_commit.set()
        thread_a.join(timeout=_RACE_WAIT_S)
        thread_b.join(timeout=_RACE_WAIT_S)
        driver.close()
    assert not thread_a.is_alive(), "A's guarded run did not finish"
    assert not thread_b.is_alive(), "B's take did not finish"

    results: dict[str, Any] = {}
    while not outcomes.empty():
        kind, value = outcomes.get(timeout=_RACE_WAIT_S)
        results[kind] = value
    assert "error" not in results, results["error"]
    assert results["a"] == [], results
    assert results["b"] >= 2, results  # A's take, then B's bump

    rows = rig.repo.execute(
        "MATCH (n:Episodic {namespace: $ns}) RETURN count(n) AS c", params={"ns": rig.ns}
    )
    assert int(rows[0]["c"]) == 0, rows  # A committed its delete
    assert rig.fence()["attempts"] == [attempt_entry(op, "B")], rig.fence()

    with pytest.raises(ErasureAttemptLostError):
        run_checked(rig.repo, ErasureAttempt(op, "A"), _delete_episodes(rig.ns))
