"""Offline checked-delete tests (ADR 0028 step 1, unit 2) with in-memory fakes.

``run_checked`` wraps an erase write so it runs only from inside one write transaction (Neo4j)
or one ``fence_locks`` hold (Falkor) that re-read the fence entries and confirmed the caller's
own attempt entry is still there. These tests drive the guard directly against a fake store that
models fences and the guard's statements, and drive the six real call sites against the same fake
so a refusal is shown to leave the graph untouched. The real-Neo4j/FalkorDB scenarios live in
``tests/test_erasure_attempt_guard_online.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from menhir.infrastructure.erasure_attempt_guard import (
    ErasureAttempt,
    ErasureUnsealedTargetError,
    run_checked,
)
from menhir.infrastructure.erasure_fence_attempts import (
    ErasureAttemptContendedError,
    ErasureAttemptLostError,
    attempt_entry,
)

pytestmark = pytest.mark.unit

OP = "op-u2-0001"
_ERASED_UUID = "11111111-1111-1111-1111-111111111111"

_LISTING = "WHERE $op_id IN coalesce(f.erasing_ops, [])"
_SCAN = "RETURN f.namespace_key AS key, coalesce(f.erasing_attempts, []) AS attempts"
_LOCK = "SET f.lock_nonce = $nonce RETURN f.namespace_key AS key"


class _Fence:
    """One ``:EvidenceNamespaceFence`` node."""

    def __init__(self) -> None:
        self.epoch = 0
        self.erasing_ops: list[str] = []
        self.erasing_attempts: list[str] = []
        self.lock_nonce: object = None


class _Tx:
    """The transaction ``execute_write`` hands out: distinct from the store, as on real Neo4j."""

    def __init__(self, store: _GuardStore) -> None:
        self._store = store

    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        self._store.via_tx = True
        try:
            return self._store.execute(query, params, **kwargs)
        finally:
            self._store.via_tx = False


class _GuardStore:
    """In-memory fences + a mutation counter. Interprets the guard's statements.

    ``execute`` recognises the three guard reads/locks; every other statement is treated as the
    guarded write's own ``work`` and merely counted (``graph_writes``), so a test can prove a
    refusal never let ``work`` run. ``execute_write`` snapshots and restores on exception, as a
    Neo4j transaction rolls back, and hands ``work`` a separate ``_Tx``: a statement sent to the
    store while the transaction is open escaped it, and fails. ``fence_locks.hold`` really holds for the Falkor-shaped paths.
    """

    cypher_engine = "proof"  # not "falkor": _is_falkor reads this marker

    def __init__(self) -> None:
        self.fences: dict[str, _Fence] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fence_locks = self._Locks(self)
        self.held = False
        #: keys currently held by ``fence_locks.hold`` (the real locks are not re-entrant)
        self.held_keys_now: set[str] = set()
        self.graph_writes = 0
        #: statements the work body ran, in order
        self.work_statements: list[str] = []
        self._in_tx = False
        #: True while a statement arrives through the open ``_Tx``
        self.via_tx = False
        #: True once the store restored a snapshot after a rollback
        self.rolled_back = False

    class _Locks:
        def __init__(self, store: _GuardStore) -> None:
            self._store = store
            self.held_keys: list[tuple[str, ...]] = []

        @contextmanager
        def hold(self, keys: Any, **kwargs: Any) -> Iterator[tuple[str, ...]]:
            ordered = tuple(str(k) for k in keys)
            # The real locks are not re-entrant: a nested hold on a key we already hold would
            # deadlock. Fail loudly instead, so a call site that takes a second hold is caught.
            already_held = sorted(set(ordered) & set(self._store.held_keys_now))
            if already_held:
                raise AssertionError(f"nested fence_locks.hold on already-held keys: {already_held}")
            self.held_keys.append(ordered)
            self._store.held_keys_now.update(ordered)
            self._store.held = True
            try:
                yield ordered
            finally:
                self._store.held_keys_now.difference_update(ordered)
                self._store.held = bool(self._store.held_keys_now)

    def fence(self, key: str) -> _Fence:
        return self.fences.setdefault(key, _Fence())

    def _snapshot(self) -> dict[str, tuple[int, list[str], list[str], object]]:
        return {
            k: (f.epoch, list(f.erasing_ops), list(f.erasing_attempts), f.lock_nonce)
            for k, f in self.fences.items()
        }

    def _restore(self, snap: dict[str, tuple[int, list[str], list[str], object]]) -> None:
        for k in list(self.fences):
            if k not in snap:
                del self.fences[k]
        for k, (epoch, ops, entries, nonce) in snap.items():
            f = self.fences.setdefault(k, _Fence())
            f.epoch, f.erasing_ops, f.erasing_attempts = epoch, ops, entries
            f.lock_nonce = nonce

    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        if self._in_tx and not self.via_tx:
            raise AssertionError(f"statement escaped the open transaction: {query}")
        if self.cypher_engine == "falkor" and _SCAN in query and not self.held:
            raise AssertionError("the fence re-scan ran outside the hold")
        params = dict(params or {})
        self.calls.append((query, params))
        return self._dispatch(query, params)

    def execute_write(self, work: Any, **kwargs: Any) -> Any:
        snap = self._snapshot()
        self._in_tx = True
        try:
            return work(_Tx(self))
        except Exception:
            self._restore(snap)
            self.rolled_back = True
            raise
        finally:
            self._in_tx = False

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        if _LISTING in query and "RETURN f.namespace_key AS key" in query and _SCAN not in query:
            op = params["op_id"]
            return [{"key": k} for k, f in sorted(self.fences.items()) if op in f.erasing_ops]
        if _SCAN in query:
            op = params["op_id"]
            return [
                {"key": k, "attempts": list(f.erasing_attempts)}
                for k, f in sorted(self.fences.items())
                if op in f.erasing_ops
            ]
        if _LOCK in query:
            f = self.fences.get(str(params.get("key")))
            if f is None:
                return []
            f.lock_nonce = params.get("nonce")
            return [{"key": params.get("key")}]
        # Anything else is the guarded write body itself.
        self.graph_writes += 1
        self.work_statements.append(query)
        return []


class _FalkorStore(_GuardStore):
    """The same model, marked Falkor so the native (hold) path runs."""

    cypher_engine = "falkor"


def _list_op(store: _GuardStore, key: str, *, attempt: str) -> _Fence:
    """Record ``OP`` as listed on the fence ``key`` under ``attempt``'s entry (as take_attempt does)."""
    fence = store.fence(key)
    if OP not in fence.erasing_ops:
        fence.erasing_ops.append(OP)
    fence.erasing_attempts = [attempt_entry(OP, attempt)]
    return fence


def _attempt(*, attempt_id: str = "A", sealed: bool = True) -> ErasureAttempt:
    return ErasureAttempt(op_id=OP, attempt_id=attempt_id, sealed=sealed)


def _work(tag: str = "delete") -> Any:
    """A work body that records the store it ran against and mutates the counter."""
    def work(store: _GuardStore) -> str:
        return store.execute(f"MATCH (n) DETACH DELETE n /* {tag} */")
    return work


# ---------------------------------------------------------------------------------------------
# rules a/b/c/d
# ---------------------------------------------------------------------------------------------
def test_rule_d_runs_work_when_our_entry_is_listed() -> None:
    store = _GuardStore()
    _list_op(store, "ns", attempt="A")
    out = run_checked(store, _attempt(), _work())
    assert out == []
    assert store.graph_writes == 1
    assert store.fence("ns").erasing_ops


def test_rule_a_lost_when_a_fence_lists_the_op_without_our_entry() -> None:
    store = _GuardStore()
    _list_op(store, "ns", attempt="B")  # B replaced A
    with pytest.raises(ErasureAttemptLostError):
        run_checked(store, _attempt(attempt_id="A"), _work())
    assert store.graph_writes == 0


def test_rule_b_lost_when_no_fence_lists_a_sealed_attempt() -> None:
    store = _GuardStore()
    store.fence("ns").epoch = 3  # exists but lists nothing
    with pytest.raises(ErasureAttemptLostError):
        run_checked(store, _attempt(sealed=True), _work())
    assert store.graph_writes == 0


def test_rule_c_unsealed_target_when_not_listed_and_required() -> None:
    store = _GuardStore()
    store.fence("ns")
    with pytest.raises(ErasureUnsealedTargetError):
        run_checked(store, _attempt(sealed=False), _work(), require_listed=True)
    assert store.graph_writes == 0


def test_rule_d_runs_when_unsealed_and_listing_not_required() -> None:
    store = _GuardStore()
    store.fence("ns")  # exists, lists nothing for our op
    out = run_checked(store, _attempt(sealed=False), _work(), require_listed=False)
    assert out == []
    assert store.graph_writes == 1


def test_sealed_false_with_a_foreign_fence_is_refused() -> None:
    """Rule a while another attempt's fence lists the op: refused even for a late cleanup."""
    store = _GuardStore()
    _list_op(store, "ns", attempt="B")
    with pytest.raises(ErasureAttemptLostError):
        run_checked(store, _attempt(sealed=False), _work(), require_listed=False)
    assert store.graph_writes == 0


# ---------------------------------------------------------------------------------------------
# partial replacement: two fences, one with our entry
# ---------------------------------------------------------------------------------------------
def test_partly_replaced_op_is_refused_and_nothing_written() -> None:
    store = _GuardStore()
    _list_op(store, "a", attempt="A")  # ours
    _list_op(store, "b", attempt="B")  # replaced here
    with pytest.raises(ErasureAttemptLostError):
        run_checked(store, _attempt(attempt_id="A"), _work())
    assert store.graph_writes == 0
    assert store.fences["a"].erasing_attempts == [attempt_entry(OP, "A")]
    assert store.fences["b"].erasing_attempts == [attempt_entry(OP, "B")]


# ---------------------------------------------------------------------------------------------
# the six guarded writes: A sealed, B took over -> A refused, graph unchanged; B works
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("store_cls", [_GuardStore, _FalkorStore], ids=["neo4j", "falkor"])
@pytest.mark.parametrize("released", [False, True], ids=["b-takes", "b-takes-and-releases"])
def test_a_refused_after_b_takeover_leaves_the_graph_unchanged(store_cls, released) -> None:
    store = store_cls()
    f = _list_op(store, "ns", attempt="B")  # B took over (A's entry replaced)
    if released:
        f.erasing_ops = []
        f.erasing_attempts = []
    before = store._snapshot()
    with pytest.raises(ErasureAttemptLostError):
        run_checked(store, _attempt(attempt_id="A"), _work())
    assert store.graph_writes == 0
    assert store._snapshot() == before


def test_b_own_call_works_while_listed() -> None:
    store = _GuardStore()
    _list_op(store, "ns", attempt="B")
    out = run_checked(store, _attempt(attempt_id="B"), _work())
    assert out == []
    assert store.graph_writes == 1


# ---------------------------------------------------------------------------------------------
# failure inside work: Neo4j rolls back, Falkor releases the hold
# ---------------------------------------------------------------------------------------------
def test_failure_inside_work_rolls_back_on_neo4j() -> None:
    store = _GuardStore()
    _list_op(store, "ns", attempt="A")
    store.fence("ns").epoch = 5

    def boom(_store: _GuardStore) -> None:
        _store.execute("SET n.x = 1")
        store.fence("ns").epoch = 6
        raise RuntimeError("work failed")

    with pytest.raises(RuntimeError):
        run_checked(store, _attempt(attempt_id="A"), boom)
    assert store.rolled_back is True
    assert store.fence("ns").epoch == 5  # nothing survived the rollback


def test_failure_inside_work_releases_the_hold_on_falkor() -> None:
    store = _FalkorStore()
    _list_op(store, "ns", attempt="A")

    def boom(_store: _FalkorStore) -> None:
        _store.execute("SET n.x = 1")
        raise RuntimeError("work failed")

    with pytest.raises(RuntimeError):
        run_checked(store, _attempt(attempt_id="A"), boom)
    assert store.held is False  # the hold was released


def test_falkor_runs_the_recheck_and_work_under_the_hold() -> None:
    store = _FalkorStore()
    _list_op(store, "ns", attempt="A")
    seen: list[bool] = []

    def work(s: _FalkorStore) -> None:
        seen.append(s.held)

    run_checked(store, _attempt(attempt_id="A"), work, extra_keys=["extra"])
    assert seen == [True]
    # The listing read is unlocked; the hold covers the extra key and the namespace, and the
    # re-scan and the work run under it.
    assert store.fence_locks.held_keys == [("extra", "ns")]
    assert store.held is False


# ---------------------------------------------------------------------------------------------
# contention: a fence appears outside the locked/held set, then the round restarts
# ---------------------------------------------------------------------------------------------
def test_contended_run_raises_after_max_attempts() -> None:
    """Every round sees a fence outside the locked set: the guard gives up."""
    store = _GuardStore()

    calls = {"n": 0}
    real_execute = store.execute

    def execute(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        rows = real_execute(query, params, **kwargs)
        # After each lock statement, plant a new listing fence that the round did not lock.
        if _LOCK in query:
            calls["n"] += 1
            store.fence(f"late-{calls['n']}").erasing_ops = [OP]
            store.fence(f"late-{calls['n']}").erasing_attempts = [attempt_entry(OP, "A")]
        return rows

    _list_op(store, "ns", attempt="A")
    store.execute = execute  # type: ignore[method-assign]
    with pytest.raises(ErasureAttemptContendedError):
        run_checked(store, _attempt(attempt_id="A"), _work())
    assert store.graph_writes == 0


def test_contended_run_raises_after_max_attempts_on_falkor() -> None:
    """The Falkor path: every round's re-scan sees a fence outside the held set, so it gives up."""
    store = _FalkorStore()

    calls = {"n": 0}
    real_execute = store.execute

    def execute(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        # Before each re-scan answers, plant a new listing fence the round did not hold.
        if _SCAN in query:
            calls["n"] += 1
            _list_op(store, f"late-{calls['n']}", attempt="A")
        return real_execute(query, params, **kwargs)

    _list_op(store, "ns", attempt="A")
    store.execute = execute
    with pytest.raises(ErasureAttemptContendedError):
        run_checked(store, _attempt(attempt_id="A"), _work())
    assert store.graph_writes == 0
    assert store.held is False  # every hold was released


@pytest.mark.parametrize("store_cls", [_GuardStore, _FalkorStore], ids=["neo4j", "falkor"])
def test_contended_first_round_retries_then_runs_work_once(store_cls) -> None:
    """A fence outside the locked/held set on the first re-scan only: the next round succeeds.

    The hook adds a second listing fence (carrying our entry) the first time the re-scan runs, so
    the first round sees a fence it did not lock/hold and restarts. The second round locks/holds
    both fences and runs ``work`` exactly once.
    """
    store = store_cls()
    _list_op(store, "ns", attempt="A")

    scans = {"n": 0}
    real_execute = store.execute

    def execute(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        if _SCAN in query:
            scans["n"] += 1
            if scans["n"] == 1:
                _list_op(store, "late", attempt="A")
        return real_execute(query, params, **kwargs)

    store.execute = execute
    work_calls: list[str] = []

    def work(s: _GuardStore) -> list[dict]:
        work_calls.append("ran")
        return s.execute("MATCH (n) DETACH DELETE n /* delete */")

    out = run_checked(store, _attempt(attempt_id="A"), work)
    assert out == []
    assert len(work_calls) == 1
    assert store.graph_writes == 1
    assert scans["n"] == 2  # the first round restarted, the second one ran the work
    assert store.held is False


# ---------------------------------------------------------------------------------------------
# the six real call sites, driven against the fake store
# ---------------------------------------------------------------------------------------------
class _CallSiteStore(_GuardStore):
    """Adds the reads the six repository methods issue before their guarded write.

    ``erase_target_namespace_keys`` returns the namespace the caller names (``self.namespace``);
    the merge-audit scrub's candidate read returns one row so its compare-and-set write runs.
    """

    def __init__(self, namespace: str = "ns") -> None:
        super().__init__()
        self.namespace = namespace
        self.scrub_entries = [
            '{"survivor_uuid": "keep", "absorbed_uuid": "' + _ERASED_UUID + '"}'
        ]

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        if "AS namespace_keys" in query:
            return [{"namespace_keys": [self.namespace]}]
        if "RETURN s.uuid AS uuid, s.merge_audit AS merge_audit" in query:
            return [{"uuid": "survivor", "merge_audit": list(self.scrub_entries)}]
        rows = super()._dispatch(query, params)
        # The memory cascade reports one row when it matched; no row means it missed (#1324).
        return [{"memory_touched": 1}] if "AS actual_namespace_keys" in query else rows


def _memory_repo(store: _CallSiteStore):
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    return MemoryQueryRepository(store)


def _turn_repo(store: _CallSiteStore):
    from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

    return TurnEvidenceRepository(store)


def _falkor_turn_repo(store: _CallSiteStore):
    from menhir.infrastructure.falkor_backend.turn_evidence import (
        FalkorTurnEvidenceRepository,
    )

    return FalkorTurnEvidenceRepository(store)


def _call_memory_delete(repo: Any, attempt: ErasureAttempt | None) -> Any:
    return repo.delete_memory_with_scalar_cascade(
        "target-uuid", operation_id="op-x", attempt=attempt
    )


def _call_already_gone_scoped(repo: Any, attempt: ErasureAttempt | None) -> Any:
    store = repo.neo4j
    store.namespace = ""  # forces the "target already gone" branch with a scope
    return repo.delete_memory_with_scalar_cascade(
        "target-uuid", operation_id="op-x", scope_namespace="ns", attempt=attempt
    )


def _call_already_gone_unscoped(repo: Any, attempt: ErasureAttempt | None) -> Any:
    repo.neo4j.namespace = ""  # no namespace resolves -> already gone, unscoped
    return repo.delete_memory_with_scalar_cascade(
        "target-uuid", operation_id="op-x", attempt=attempt
    )


def _call_namespace_delete(repo: Any, attempt: ErasureAttempt | None) -> Any:
    return repo.delete_namespace_with_scalar_cascade("gid", "ns", operation_id="op-x", attempt=attempt)


def _call_scrub(repo: Any, attempt: ErasureAttempt | None) -> Any:
    return repo.scrub_merge_audit_for_episodes(
        [_ERASED_UUID], [], namespace="ns", attempt=attempt
    )


def _call_turn_purge(repo: Any, attempt: ErasureAttempt | None) -> Any:
    return repo.purge_namespace("ns", attempt=attempt)


def _call_turn_purge_falkor(repo: Any, attempt: ErasureAttempt | None) -> Any:
    return repo.purge_namespace("ns", attempt=attempt)


CALL_SITES = [
    pytest.param(_call_memory_delete, id="memory-delete"),
    pytest.param(_call_already_gone_scoped, id="already-gone-scoped"),
    pytest.param(_call_already_gone_unscoped, id="already-gone-unscoped"),
    pytest.param(_call_namespace_delete, id="namespace-delete"),
    pytest.param(_call_scrub, id="scrub"),
    pytest.param(_call_turn_purge, id="turn-purge"),
    pytest.param(_call_turn_purge_falkor, id="turn-purge-falkor"),
]


def _repo_for(call_site: Any, store: _CallSiteStore) -> Any:
    if call_site is _call_turn_purge:
        return _turn_repo(store)
    if call_site is _call_turn_purge_falkor:
        return _falkor_turn_repo(store)
    return _memory_repo(store)


@pytest.mark.parametrize("call_site", CALL_SITES)
@pytest.mark.parametrize("store_cls", [_CallSiteStore, type("_FalkorCallSite", (_CallSiteStore,), {"cypher_engine": "falkor"})],
                         ids=["neo4j", "falkor"])
@pytest.mark.parametrize("released", [False, True], ids=["b-takes", "b-takes-and-releases"])
def test_call_site_refused_when_b_took_over(call_site, store_cls, released) -> None:
    store = store_cls(namespace="ns")
    fence = _list_op(store, "ns", attempt="B")  # B replaced A
    if released:
        # B released its attempt: the fence lists nothing for the op any more.
        fence.erasing_ops = []
        fence.erasing_attempts = []
    repo = _repo_for(call_site, store)
    before = store._snapshot()
    with pytest.raises(ErasureAttemptLostError):
        call_site(repo, _attempt(attempt_id="A"))
    assert store._snapshot() == before, "the graph changed on a refused write"
    assert store.graph_writes == 0, "a guarded write reached the store on a refused call"


@pytest.mark.parametrize("call_site", CALL_SITES)
@pytest.mark.parametrize("store_cls", [_CallSiteStore, type("_FalkorCallSite", (_CallSiteStore,), {"cypher_engine": "falkor"})],
                         ids=["neo4j", "falkor"])
def test_call_site_runs_when_our_entry_is_listed(call_site, store_cls) -> None:
    store = store_cls(namespace="ns")
    _list_op(store, "ns", attempt="A")
    repo = _repo_for(call_site, store)
    call_site(repo, _attempt(attempt_id="A"))
    assert store.graph_writes >= 1, "the guarded write never ran"


#: The call sites that pass ``require_listed=True`` to ``run_checked``: each needs the op to be
#: listed on a fence, so an unsealed attempt with no listing fence must be refused.
LISTED_CALL_SITES = [
    pytest.param(_call_memory_delete, id="memory-delete"),
    pytest.param(_call_namespace_delete, id="namespace-delete"),
    pytest.param(_call_turn_purge, id="turn-purge"),
    pytest.param(_call_turn_purge_falkor, id="turn-purge-falkor"),
]


@pytest.mark.parametrize("call_site", LISTED_CALL_SITES)
@pytest.mark.parametrize(
    "store_cls",
    [_CallSiteStore, type("_FalkorCallSite", (_CallSiteStore,), {"cypher_engine": "falkor"})],
    ids=["neo4j", "falkor"],
)
def test_call_sites_requiring_a_listed_op_refuse_an_unsealed_attempt(call_site, store_cls) -> None:
    """``require_listed=True`` call sites refuse an unsealed attempt when no fence lists the op.

    The store has no fence listing the op, so the guard's rule c applies: the call must raise
    ``ErasureUnsealedTargetError`` and no guarded write may reach the store.
    """
    store = store_cls(namespace="ns")
    repo = _repo_for(call_site, store)
    before = store._snapshot()
    with pytest.raises(ErasureUnsealedTargetError):
        call_site(repo, ErasureAttempt(op_id=OP, attempt_id="A", sealed=False))
    assert store._snapshot() == before, "the graph changed on a refused write"
    assert store.graph_writes == 0, "a guarded write reached the store on a refused call"


@pytest.mark.parametrize("call_site", CALL_SITES)
def test_call_site_without_attempt_skips_the_guard(call_site) -> None:
    """``attempt=None`` is today's path: no guard read/lock, the write runs unguarded."""
    store = _CallSiteStore(namespace="ns")
    repo = _repo_for(call_site, store)
    call_site(repo, None)
    assert store.graph_writes >= 1
    guard_queries = [q for q, _ in store.calls if _SCAN in q or _LOCK in q]
    assert guard_queries == []


# ---------------------------------------------------------------------------------------------
# C11: without an attempt the store sees the same statements and hold keys
# ---------------------------------------------------------------------------------------------
#: Keys whose values are generated per call (clock, nonces, ids) and are normalised away.
_GENERATED_KEYS = frozenset({
    "erasure_now", "fence_now", "now", "lock_nonce", "nonce", "operation_id",
    "op_id", "entry", "entry_prefix", "repair_key", "view_uuid", "uuid",
})
_PLACEHOLDER = "<generated>"


def _normalise_value(value: Any) -> Any:
    """Replace generated values (uuids, nonces, clock instants) with a placeholder."""
    if isinstance(value, str):
        if len(value) == 32 and all(c in "0123456789abcdef" for c in value):
            return _PLACEHOLDER
        if len(value) == 36 and value.count("-") == 4:
            return _PLACEHOLDER
        return value
    if isinstance(value, dict):
        return {k: _normalise_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalise_value(v) for v in value]
    return value


def _normalise_params(params: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (_PLACEHOLDER if k in _GENERATED_KEYS else _normalise_value(v))
        for k, v in params.items()
    }


def _work_calls(store: _GuardStore) -> list[tuple[str, dict[str, Any]]]:
    """The store's statements with the guard's own reads/locks dropped, params normalised."""
    return [
        (q, _normalise_params(p))
        for q, p in store.calls
        if not (_LISTING in q or _SCAN in q or _LOCK in q)
    ]


@pytest.mark.parametrize("call_site", CALL_SITES)
@pytest.mark.parametrize(
    "store_cls",
    [_CallSiteStore, type("_FalkorCallSite", (_CallSiteStore,), {"cypher_engine": "falkor"})],
    ids=["neo4j", "falkor"],
)
def test_call_site_without_attempt_matches_the_guarded_statements_and_params(
    call_site, store_cls
) -> None:
    """``attempt=None`` and a listed attempt send the same statements and params.

    The guard's own reads/locks are dropped and generated values normalised, so the two paths
    must be observationally identical apart from the fence re-check.
    """
    plain = store_cls(namespace="ns")
    call_site(_repo_for(call_site, plain), None)

    guarded = store_cls(namespace="ns")
    _list_op(guarded, "ns", attempt="A")
    call_site(_repo_for(call_site, guarded), _attempt(attempt_id="A"))
    assert _work_calls(guarded) == _work_calls(plain)
    if store_cls.cypher_engine == "falkor":
        # The guard holds today's keys plus the call site's namespace key, and nothing else.
        plain_holds = plain.fence_locks.held_keys
        guarded_holds = guarded.fence_locks.held_keys
        assert guarded_holds[-1] == tuple(sorted(set(plain_holds[-1] if plain_holds else ()) | {"ns"}))
        assert all(isinstance(k, str) and len(k) > 1 for k in guarded_holds[-1])
