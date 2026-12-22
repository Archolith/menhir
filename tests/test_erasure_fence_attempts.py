"""Offline fence-attempt tests (ADR 0028 step 1, unit 1) with in-memory fakes.

These exercise the compare-and-set logic of ``take_attempt`` / ``seal_*`` / ``release_attempt``
without a graph: a fake store interprets the exact statements the primitives issue, and a fake
``owns`` predicate simulates the caller's owner token. The real-Neo4j/FalkorDB scenarios live in
``tests/test_erasure_fence_attempts_online.py``.
"""

from __future__ import annotations

import uuid as uuidlib
from contextlib import contextmanager
from typing import Any

import pytest

from menhir.infrastructure import erasure_fence as ef
from menhir.infrastructure import erasure_fence_attempts as attempts
from menhir.infrastructure.erasure_fence import (
    ErasureAttemptContendedError,
    ErasureAttemptLostError,
    ReleaseResult,
    attempt_entry,
    release_attempt,
    release_memory,
    seal_memory,
    seal_namespace,
    take_attempt,
    take_attempt_for_memory_replay,
    take_attempt_for_namespace_replay,
)

pytestmark = pytest.mark.unit

OP = "op-0001"


class _Fence:
    """One ``:EvidenceNamespaceFence`` node."""

    def __init__(self) -> None:
        self.epoch = 0
        self.erasing_ops: list[str] = []
        self.erasing_attempts: list[str] = []
        #: the seal timestamps the orphan sweep reads; ``None`` until a write stamps them
        self.locked_at: object = None
        self.last_seal_at: object = None


class _SnapshotStore:
    """In-memory fences. Interprets the primitives' statements; records everything executed.

    Plain reads and writes run against the model directly. ``execute_write`` snapshots and restores
    on exception, so a ``_Retry`` out of a seal transaction rolls the whole seal back as Neo4j
    would. ``fence_locks.hold`` is a no-op context manager for the Falkor-shaped paths.
    """

    cypher_engine = "proof"  # not "falkor": _is_falkor reads this marker

    def __init__(self) -> None:
        self.fences: dict[str, _Fence] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.markers: dict[str, set[str]] = {}
        #: rows the target-key pre-read returns, keyed by a target uuid
        self.target_keys: dict[str, str] = {}
        self.fence_locks = self._Locks(self)
        self.log: list[tuple[str, bool]] = []
        #: labels of the writes executed so far, in order (``"take"``, ``"marker"``, ...)
        self.writes_since: list[str] = []
        #: True while ``execute_write`` is running ``work`` (the in-transaction re-read is inside)
        self._in_tx = False
        #: True while a ``fence_locks.hold`` context is active
        self.held = False
        #: Optional hook run right after an unlocked listing read (a fence appearing mid-release)
        self.after_listing: Any = None
    class _Locks:
        def __init__(self, store: _SnapshotStore) -> None:
            self._store = store

        @contextmanager
        def hold(self, keys: Any, **kwargs: Any):  # noqa: ANN201
            self._store.held = True
            try:
                yield tuple(sorted({str(k) for k in keys}))
            finally:
                self._store.held = False

    def fence(self, key: str) -> _Fence:
        return self.fences.setdefault(key, _Fence())

    def _snapshot(self) -> dict[str, tuple[int, list[str], list[str], object, object]]:
        return {
            k: (f.epoch, list(f.erasing_ops), list(f.erasing_attempts), f.locked_at, f.last_seal_at)
            for k, f in self.fences.items()
        }

    def _restore(self, snap: dict[str, tuple[int, list[str], list[str], object, object]]) -> None:
        # Mutate the existing fence objects in place so test aliases stay valid.
        for k in list(self.fences):
            if k not in snap:
                del self.fences[k]
        for k, (epoch, ops, entries, locked_at, last_seal_at) in snap.items():
            f = self.fences.setdefault(k, _Fence())
            f.epoch, f.erasing_ops, f.erasing_attempts = epoch, ops, entries
            f.locked_at, f.last_seal_at = locked_at, last_seal_at

    # -- execution ----------------------------------------------------------
    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        params = dict(params or {})
        self.calls.append((query, params))
        return self._dispatch(query, params)

    def execute_write(self, work: Any, **kwargs: Any) -> Any:
        snap = self._snapshot()
        self._in_tx = True
        try:
            return work(self)
        except Exception:
            self._restore(snap)
            raise
        finally:
            self._in_tx = False

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:  # noqa: C901
        key = params.get("key")
        if "WITH f WHERE coalesce(f.erasure_epoch, 0) = $epoch" in query:
            self.log.append(("write", self.held))
            return self._take_write(key, params)
        if "WHERE NOT e STARTS WITH $entry_prefix" in query:
            self.log.append(("write", self.held))
            return self._release_memory_write(key, params)
        if "WHERE e <> $entry]" in query:
            self.log.append(("write", self.held))
            return self._release_write(key, params)
        if "SET f.lock_nonce = $nonce RETURN f.namespace_key AS key" in query:
            # The lock-only statement: it takes the node write lock and returns the key row.
            self.log.append(("write", self.held))
            return [{"key": key}] if key in self.fences else []
        if "SET f.lock_nonce = $fence_nonce" in query:
            # The legacy seal bump of ``_lock_and_bump``: bump the epoch, append the op, no entry.
            self.log.append(("write", self.held))
            return self._legacy_bump_write(key, params)
        if "SET m.released_epoch" in query or "SET m.sealed_epoch" in query:
            self.log.append(("write", self.held))
            self._stamp_markers(params)
            return []
        if "RETURN DISTINCT m.namespace_key AS key" in query:
            self.log.append(("read", self.held))
            op = params["op_id"]
            keys = {k for k, f in self.fences.items() if op in f.erasing_ops}
            keys |= {self.target_keys[u] for u in self.markers.get(op, set()) if u in self.target_keys}
            return [{"key": k} for k in sorted(keys)]
        if "RETURN f.namespace_key AS key, coalesce(f.erasing_attempts, []) AS attempts" in query:
            self.log.append(("read", self.held))
            op = params["op_id"]
            return [
                {"key": k, "attempts": list(f.erasing_attempts)}
                for k, f in self.fences.items()
                if op in f.erasing_ops
            ]
        if "RETURN coalesce(f.erasure_epoch, 0) AS epoch" in query:
            self.log.append(("read", self.held))
            f = self.fences.get(key)
            return [{"epoch": f.epoch}] if f is not None else []
        if "RETURN f.namespace_key AS key" in query and "coalesce(f.erasing_ops, [])" in query:
            self.log.append(("read", self.held))
            op = params["op_id"]
            rows = [{"key": k} for k, f in self.fences.items() if op in f.erasing_ops]
            if not self.held and self.after_listing is not None:
                self.after_listing()
            return rows
        if "AS uuid" in query and "MATCH (n:" in query:
            self.log.append(("read", self.held))
            return [
                {"key": self.target_keys[u], "uuid": u}
                for u in params.get("targets", [])
                if u in self.target_keys
            ]
        if "MERGE (m:ErasureMarker" in query:
            self.log.append(("write", self.held))
            for it in params.get("items", []):
                self.markers.setdefault(params["op_id"], set()).add(it["uuid"])
            return []
        return []

    def _take_write(self, key: str | None, params: dict[str, Any]) -> list[dict]:
        # MERGE creates the fence with erasure_epoch = 0, then the guard compares to $epoch.
        f = self.fences.get(key) if key is not None else None
        if f is None:
            if params["epoch"] != 0:
                return []
            f = self.fence(key)
        elif f.epoch != params["epoch"]:
            return []
        f.epoch += 1
        if params["op_id"] not in f.erasing_ops:
            f.erasing_ops.append(params["op_id"])
        prefix = params["entry_prefix"]
        f.erasing_attempts = [e for e in f.erasing_attempts if not e.startswith(prefix)]
        f.erasing_attempts.append(params["entry"])
        # Only the conditional SET after the guard stamps the timestamps, as the real write does.
        f.locked_at = "stamped"
        f.last_seal_at = "stamped"
        self.writes_since.append("take")
        return [{"key": key, "epoch": f.epoch}]

    def _legacy_bump_write(self, key: str | None, params: dict[str, Any]) -> list[dict]:
        """The legacy seal bump: MERGE the fence, bump the epoch, append the op, no attempt entry."""
        f = self.fences.get(key) if key is not None else None
        if f is None:
            f = self.fence(key)
        f.epoch += 1
        if params["op_id"] not in f.erasing_ops:
            f.erasing_ops.append(params["op_id"])
        self.writes_since.append("legacy_bump")
        return [{"key": key, "epoch": f.epoch}]

    def _release_memory_write(self, key: str | None, params: dict[str, Any]) -> list[dict]:
        f = self.fences.get(key) if key is not None else None
        if f is None or params["op_id"] not in f.erasing_ops:
            return []
        f.erasing_ops = [o for o in f.erasing_ops if o != params["op_id"]]
        f.erasing_attempts = [
            e for e in f.erasing_attempts if not e.startswith(params["entry_prefix"])
        ]
        f.epoch += 1
        self.writes_since.append("release_memory")
        return [{"key": key, "epoch": f.epoch}]

    def _release_write(self, key: str | None, params: dict[str, Any]) -> list[dict]:
        f = self.fences.get(key) if key is not None else None
        if f is None or params["op_id"] not in f.erasing_ops or params["entry"] not in f.erasing_attempts:
            return []
        f.erasing_ops = [o for o in f.erasing_ops if o != params["op_id"]]
        f.erasing_attempts = [e for e in f.erasing_attempts if e != params["entry"]]
        f.epoch += 1
        self.writes_since.append("release")
        return [{"key": key, "epoch": f.epoch}]

    def _stamp_markers(self, params: dict[str, Any]) -> None:
        op = params.get("op_id")
        if op:
            self.writes_since.append("marker")


class _CountingStore(_SnapshotStore):
    """A store that records the epoch pre-reads issued OUTSIDE a write transaction.

    A pre-read is an epoch-read statement issued while ``_in_tx`` is False: the read the CAS
    compares against, as opposed to the re-read inside ``execute_write``.
    """

    def __init__(self) -> None:
        super().__init__()
        self.pre_reads: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict]:
        if not self._in_tx and "RETURN coalesce(f.erasure_epoch, 0) AS epoch" in query:
            self.pre_reads.append(query)
        return super().execute(query, params, **kwargs)

    def execute_write(self, work: Any, **kwargs: Any) -> Any:
        return super().execute_write(work, **kwargs)


def _owns_true() -> bool:
    return True


def _owns_false() -> bool:
    return False


# ---------------------------------------------------------------------------------------------
# take_attempt: CAS semantics
# ---------------------------------------------------------------------------------------------
def test_take_replaces_an_existing_entry_for_the_same_op() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]
    f.epoch = 7

    epoch = take_attempt(store, OP, ["ns"], "B", _owns_true)

    assert epoch == 8
    assert f.erasing_attempts == [attempt_entry(OP, "B")]
    assert f.erasing_ops == [OP]


def test_late_take_from_a_replaced_attempt_changes_nothing() -> None:
    """A replaced by B: A's take runs late; the epoch it read no longer matches."""
    store = _SnapshotStore()
    f = store.fence("ns")
    # B already took the fence and released it (epoch moved on).
    f.epoch = 2
    f.erasing_ops = []
    f.erasing_attempts = []

    # A's own take reads epoch 2, then B releases (epoch -> 3) between read and write is
    # simulated by mutating via a re-entrant owns that bumps the epoch once.
    bumped = {"done": False}

    def owns() -> bool:
        if not bumped["done"]:
            bumped["done"] = True
            f.epoch += 1  # B's release lands after A read the epoch
        return True

    with pytest.raises(ErasureAttemptContendedError):
        take_attempt(store, OP, ["ns"], "A", owns, max_attempts=1)

    assert f.epoch == 3
    assert f.erasing_ops == []
    assert f.erasing_attempts == []


def test_contended_take_reads_exactly_max_attempts_times() -> None:
    assert attempts.MAX_ATTEMPTS == 5
    for limit, kwargs in ((attempts.MAX_ATTEMPTS, {}), (3, {"max_attempts": 3})):
        store = _CountingStore()
        f = store.fence("ns")
        f.epoch = 0
        owns_calls = {"n": 0}

        def owns() -> bool:
            owns_calls["n"] += 1
            f.epoch += 1  # always moves: never matches
            return True

        with pytest.raises(ErasureAttemptContendedError):
            take_attempt(store, OP, ["ns"], "A", owns, **kwargs)

        # One owns check and one pre-read epoch statement per round, and no more. The store is
        # Neo4j-shaped (``held`` is never True), so the pre-reads are counted by the store itself.
        assert owns_calls["n"] == limit
        assert len(store.pre_reads) == limit
        # Every round's in-transaction re-read is a read too: two reads per round, no writes.
        assert store.log.count(("read", False)) == 2 * limit
        assert store.log.count(("write", False)) == 0

def test_two_key_take_writes_nothing_when_one_key_moved_then_retry_succeeds() -> None:
    store = _SnapshotStore()
    a, b = store.fence("a"), store.fence("b")
    a.epoch, b.epoch = 0, 0
    moved = {"done": False}

    def owns() -> bool:
        if not moved["done"]:
            moved["done"] = True
            b.epoch += 1  # only b moved between the read and the write
        return True

    epoch = take_attempt(store, OP, ["a", "b"], "A", owns)

    # Round 1 saw b move and rolled back (nothing written on either key); round 2 succeeded.
    assert epoch == 2
    assert a.epoch == 1  # 0 + our bump; not bumped twice
    assert a.erasing_ops == [OP] and a.erasing_attempts == [attempt_entry(OP, "A")]
    assert b.epoch == 2  # 1 (moved) + 1 (our bump)
    assert b.erasing_ops == [OP] and b.erasing_attempts == [attempt_entry(OP, "A")]
    # Exactly one successful round: two take-writes total, none from the rolled-back round.
    assert store.log.count(("write", False)) == 2


# ---------------------------------------------------------------------------------------------
# release_attempt
# ---------------------------------------------------------------------------------------------
def test_release_attempt_removes_op_and_entry_for_the_owning_attempt() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")
    f.epoch = 3
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]

    out = release_attempt(store, OP, "B")

    assert out == ReleaseResult(released=["ns"], attempt_lost=False)
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert f.epoch == 4


def test_release_attempt_from_a_replaced_attempt_is_lost_and_changes_nothing() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")
    f.epoch = 3
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]

    out = release_attempt(store, OP, "A")  # A was replaced by B

    assert out == ReleaseResult(released=[], attempt_lost=True)
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "B")]
    assert f.epoch == 3


def test_release_attempt_on_a_legacy_fence_is_lost_and_changes_nothing() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")
    f.epoch = 5
    f.erasing_ops = [OP]
    f.erasing_attempts = []  # legacy fence: op held, no attempt entry

    out = release_attempt(store, OP, "A")

    assert out == ReleaseResult(released=[], attempt_lost=True)
    assert f.erasing_ops == [OP]
    assert f.epoch == 5


def test_release_attempt_when_op_is_listed_nowhere_is_idempotent() -> None:
    store = _SnapshotStore()
    store.fence("ns").epoch = 2

    out = release_attempt(store, OP, "A")

    assert out == ReleaseResult(released=[], attempt_lost=False)
    assert store.fence("ns").epoch == 2


def test_release_attempt_all_or_none_when_one_key_is_lost() -> None:
    store = _SnapshotStore()
    ours = store.fence("ours")
    ours.epoch = 1
    ours.erasing_ops = [OP]
    ours.erasing_attempts = [attempt_entry(OP, "A")]
    other = store.fence("other")
    other.epoch = 1
    other.erasing_ops = [OP]
    other.erasing_attempts = [attempt_entry(OP, "B")]  # replaced here

    out = release_attempt(store, OP, "A")

    assert out == ReleaseResult(released=[], attempt_lost=True)
    assert ours.erasing_ops == [OP] and ours.erasing_attempts == [attempt_entry(OP, "A")]
    assert other.erasing_ops == [OP]


def test_release_memory_also_drops_the_attempt_entry_and_sweep_covers_it() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")
    f.epoch = 2
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]

    released = release_memory(store, OP)

    assert released == ["ns"]
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert f.epoch == 3


def test_legacy_release_memory_releases_an_op_with_no_attempt_entry() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")
    f.epoch = 1
    f.erasing_ops = [OP]
    f.erasing_attempts = []

    assert release_memory(store, OP) == ["ns"]
    assert f.erasing_ops == []


# ---------------------------------------------------------------------------------------------
# seals take the attempt
# ---------------------------------------------------------------------------------------------
def _seed_seal(store: _SnapshotStore, target: str, key: str) -> None:
    store.target_keys[target] = key
    store.fence(key)


def test_seal_namespace_records_the_attempt() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")

    out = seal_namespace(store, OP, "ns", attempt_id="A", owns=_owns_true)

    assert out.namespace_keys == ["ns"] and out.sealed_epoch == 1
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "A")]


def test_seal_namespace_from_a_lost_attempt_writes_nothing() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")
    f.epoch = 1
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]

    with pytest.raises(ErasureAttemptLostError):
        seal_namespace(store, OP, "ns", attempt_id="A", owns=_owns_false)

    assert f.epoch == 1
    assert f.erasing_attempts == [attempt_entry(OP, "B")]


def test_seal_memory_records_the_attempt_and_markers() -> None:
    store = _SnapshotStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")

    out = seal_memory(store, OP, [target], attempt_id="A", owns=_owns_true)

    assert out.namespace_keys == ["ns"]
    f = store.fence("ns")
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "A")]
    assert target in store.markers.get(OP, set())


def test_seal_memory_from_a_replaced_attempt_writes_no_fence_and_no_marker() -> None:
    store = _SnapshotStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")
    f = store.fence("ns")
    f.epoch = 1
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]

    def owns() -> bool:
        # The epoch moves on every round, so the CAS guard never matches.
        f.epoch += 1
        return True

    with pytest.raises(ErasureAttemptContendedError):
        seal_memory(store, OP, [target], attempt_id="A", owns=owns)

    assert f.erasing_attempts == [attempt_entry(OP, "B")]
    assert store.markers.get(OP, set()) == set()


def test_seal_memory_attempt_id_none_is_unchanged() -> None:
    store = _SnapshotStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")

    out = seal_memory(store, OP, [target])

    assert out.namespace_keys == ["ns"]
    f = store.fence("ns")
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == []


# ---------------------------------------------------------------------------------------------
# replay variants
# ---------------------------------------------------------------------------------------------
def test_memory_replay_takes_marker_keys_and_listing_fences() -> None:
    store = _SnapshotStore()
    target = uuidlib.uuid4().hex
    store.target_keys[target] = "ns"
    store.markers[OP] = {target}
    store.fence("ns")

    epoch = take_attempt_for_memory_replay(store, OP, "A", _owns_true)

    assert epoch == 1
    f = store.fence("ns")
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "A")]


def test_namespace_replay_writes_nothing_when_no_fence_lists_the_op() -> None:
    store = _SnapshotStore()
    f = store.fence("ns")  # exists but does not list the op
    f.epoch = 3

    epoch = take_attempt_for_namespace_replay(store, OP, "A", _owns_true)

    assert epoch == 0
    assert f.epoch == 3
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert not any("WITH f WHERE coalesce(f.erasure_epoch, 0) = $epoch" in q for q, _ in store.calls)


def test_namespace_replay_takes_only_listing_fences() -> None:
    store = _SnapshotStore()
    listing = store.fence("listing")
    listing.erasing_ops = [OP]
    listing.epoch = 1
    idle = store.fence("idle")
    idle.epoch = 9

    epoch = take_attempt_for_namespace_replay(store, OP, "A", _owns_true)

    assert epoch == 2
    assert listing.erasing_attempts == [attempt_entry(OP, "A")]
    assert idle.epoch == 9 and idle.erasing_attempts == []


def test_namespace_replay_raises_when_owns_is_lost_even_with_no_fence() -> None:
    store = _SnapshotStore()
    store.fence("ns").epoch = 1

    with pytest.raises(ErasureAttemptLostError):
        take_attempt_for_namespace_replay(store, OP, "A", _owns_false)


# ---------------------------------------------------------------------------------------------
# fence-lock detection includes the new property
# ---------------------------------------------------------------------------------------------
def test_is_fence_lock_query_detects_the_attempt_write() -> None:
    assert ef.is_fence_lock_query(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $key}) "
        "SET f.erasing_attempts = [e IN coalesce(f.erasing_attempts, []) ] + [$entry]"
    )


# ---------------------------------------------------------------------------------------------
# guarded write: the pre-read epoch is the guard, and a no-row write rolls the round back
# ---------------------------------------------------------------------------------------------
_GUARD = "WITH f WHERE coalesce(f.erasure_epoch, 0) = $epoch"


class _Neo4jStyleStore(_SnapshotStore):
    """The same model, but the guarded write can return no row while the epoch has moved.

    ``_SnapshotStore._take_write`` refuses to write when ``$epoch`` no longer matches, so it can
    never show the case where the guard passes on a stale read. Here the guard compares against
    the epoch the fake holds at write time, and the ``$epoch`` parameter is only recorded: a
    write that returns no row is a moved key, and ``execute_write`` restores the snapshot, so the
    whole round rolls back as a Neo4j transaction would.
    """
    def __init__(self) -> None:
        super().__init__()
        #: keys whose epoch moves once, right after the in-transaction re-check read of that key
        self.move_after_recheck: set[str] = set()
        #: the ``$epoch`` parameter of every guarded write, in execution order
        self.guard_epochs: list[tuple[str, object]] = []
        #: True while a write transaction is open (the re-check read is the first read inside it)
        self._in_tx = False
        #: keys whose epoch the simulated contending writer bumped inside the open transaction
        self._moved: list[str] = []

    def execute_write(self, work: Any, **kwargs: Any) -> Any:
        self._in_tx = True
        try:
            return super().execute_write(work, **kwargs)
        except Exception:
            # A committed write by another client survives our rollback: re-apply the bumps the
            # contending writer made inside the transaction that just rolled back.
            for key in self._moved:
                self.fence(key).epoch += 1
            self._moved.clear()
            raise
        finally:
            self._in_tx = False

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        if _GUARD in query:
            key = str(params.get("key"))
            self.guard_epochs.append((key, params.get("epoch")))
            return self._guarded_write(params)
        rows = super()._dispatch(query, params)
        key = str(params.get("key"))
        if (
            self._in_tx
            and "RETURN coalesce(f.erasure_epoch, 0) AS epoch" in query
            and key in self.move_after_recheck
        ):
            # A contending writer lands after the re-check read and before the guarded write.
            self.move_after_recheck.discard(key)
            self.fence(key).epoch += 1
            self._moved.append(key)
        return rows

    def _guarded_write(self, params: dict[str, Any]) -> list[dict]:
        """The guarded take write: apply only where the fence's CURRENT epoch equals ``$epoch``.

        A mismatch updates no row and changes nothing, as the conditional ``SET`` does in Neo4j.
        """
        key = str(params.get("key"))
        f = self.fences.get(key)
        if (f.epoch if f is not None else 0) != params["epoch"]:
            return []
        if f is None:
            f = self.fence(key)
        f.epoch += 1
        if params["op_id"] not in f.erasing_ops:
            f.erasing_ops.append(params["op_id"])
        prefix = params["entry_prefix"]
        f.erasing_attempts = [e for e in f.erasing_attempts if not e.startswith(prefix)]
        f.erasing_attempts.append(params["entry"])
        self.writes_since.append("take")
        return [{"key": key, "epoch": f.epoch}]


def test_two_key_take_rolls_back_when_the_guarded_write_returns_no_row() -> None:
    store = _Neo4jStyleStore()
    a, b = store.fence("a"), store.fence("b")
    a.epoch, b.epoch = 0, 0
    # b moves after the pre-read and after the in-transaction re-check, so the guarded write for
    # b is the statement that returns no row.
    store.move_after_recheck = {"b"}

    epoch = take_attempt(store, OP, ["a", "b"], "A", _owns_true)

    # Round 1 wrote a, then b's guarded write returned no row: the transaction rolled back, so
    # a carries no trace of that round. Round 2 succeeded and bumped both keys.
    assert epoch == 2
    assert a.epoch == 1  # 0 + our bump; the rolled-back bump is gone
    assert a.erasing_ops == [OP] and a.erasing_attempts == [attempt_entry(OP, "A")]
    assert b.epoch == 2  # 1 (moved) + 1 (our bump)
    assert b.erasing_ops == [OP] and b.erasing_attempts == [attempt_entry(OP, "A")]
    # Round 1's guarded write for b returned no row, so the transaction rolled back and a carries
    # no trace of that round; round 2 wrote both keys.
    assert [key for key, _ in store.guard_epochs] == ["a", "b", "a", "b"]
    # The guard is the pre-read epoch: round 1 passed 0 for both keys (b's guarded write then
    # returned no row), and round 2 passed the epochs it re-read (0 for a, 1 for b).
    assert [epoch for _, epoch in store.guard_epochs] == [0, 0, 0, 1]

def test_guarded_write_epoch_param_is_the_pre_read_epoch() -> None:
    store = _Neo4jStyleStore()
    a, b = store.fence("a"), store.fence("b")
    a.epoch, b.epoch = 3, 5
    store.move_after_recheck = {"b"}  # b's stored epoch moves between the pre-read and the write

    epoch = take_attempt(store, OP, ["a", "b"], "A", _owns_true)

    # Round 1 passes the PRE-READ epochs, including b=5 even though the fake now holds 6: the
    # guarded write for b returns no row, rolling the round back. Round 2 re-reads 3 and 6.
    assert store.guard_epochs == [("a", 3), ("b", 5), ("a", 3), ("b", 6)]
    assert epoch == 7  # max(3 + 1, 6 + 1)
    assert a.epoch == 4 and b.epoch == 7
    assert a.erasing_attempts == [attempt_entry(OP, "A")]
    assert b.erasing_attempts == [attempt_entry(OP, "A")]


def test_take_write_cypher_stamps_last_seal_at_only_on_the_native_path() -> None:
    native = attempts._take_write_cypher(native=True)
    portable = attempts._take_write_cypher(native=False)

    assert "last_seal_at" in native
    assert "last_seal_at" not in portable
    assert _GUARD in native and _GUARD in portable


# ---------------------------------------------------------------------------------------------
# review round 1
# ---------------------------------------------------------------------------------------------
class _FalkorStyleStore(_SnapshotStore):
    """The same model, marked as Falkor: ``fence_locks.hold`` really holds.

    ``_is_falkor`` reads the ``cypher_engine`` marker, so the take, the replay variants, the
    attempt seal and the release all run the native path, where the epoch read, the ``owns``
    check and every write must happen inside ``fence_locks.hold``.
    """

    cypher_engine = "falkor"


def _assert_every_statement_held(store: _FalkorStyleStore) -> None:
    assert store.log, "the store ran no statement"
    assert [held for _, held in store.log] == [True] * len(store.log)
    assert store.held is False


def test_falkor_take_reads_checks_owns_and_writes_under_the_hold() -> None:
    store = _FalkorStyleStore()
    f = store.fence("ns")
    f.epoch = 2
    seen: list[bool] = []

    def owns() -> bool:
        seen.append(store.held)
        return True

    epoch = take_attempt(store, OP, ["ns"], "A", owns)

    assert epoch == 3
    assert seen == [True]
    _assert_every_statement_held(store)
    # The epoch read, the owns check and the guarded write, in that order, all under the hold.
    assert store.log == [("read", True), ("write", True)]
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "A")]


def test_falkor_namespace_replay_takes_under_the_hold() -> None:
    store = _FalkorStyleStore()
    listing = store.fence("listing")
    listing.erasing_ops = [OP]
    listing.epoch = 1
    seen: list[bool] = []

    def owns() -> bool:
        seen.append(store.held)
        return True

    epoch = take_attempt_for_namespace_replay(store, OP, "A", owns)

    assert epoch == 2
    assert seen == [True]
    # The unlocked listing read only learns the keys; the take (epoch read, owns, write) is held.
    assert store.log[0] == ("read", False)
    assert store.log[1:] == [("read", True), ("write", True)]
    assert [held for _, held in store.log[1:]] == [True, True]
    assert store.held is False
    assert listing.erasing_attempts == [attempt_entry(OP, "A")]

def test_falkor_seal_namespace_with_attempt_takes_under_the_hold() -> None:
    store = _FalkorStyleStore()
    f = store.fence("ns")
    seen: list[bool] = []

    def owns() -> bool:
        seen.append(store.held)
        return True

    out = seal_namespace(store, OP, "ns", attempt_id="A", owns=owns)

    assert out.namespace_keys == ["ns"] and out.sealed_epoch == 1
    assert seen == [True]
    _assert_every_statement_held(store)
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "A")]


def test_falkor_release_attempt_scans_and_writes_under_the_hold() -> None:
    store = _FalkorStyleStore()
    f = store.fence("ns")
    f.epoch = 3
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]
    out = release_attempt(store, OP, "B")
    assert out == ReleaseResult(released=["ns"], attempt_lost=False)
    # The first scan learns the keys to hold; the second scan and the write are under the hold.
    assert store.log == [("read", False), ("read", True), ("write", True)]
    assert [held for _, held in store.log[1:]] == [True, True]
    assert store.held is False
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert f.epoch == 4


def test_falkor_release_retries_with_a_new_key_set_when_a_fence_appears() -> None:
    store = _FalkorStyleStore()
    f = store.fence("ns")
    f.epoch = 3
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]
    other = store.fence("other")
    other.epoch = 1
    injected = {"done": False}

    def inject() -> None:
        # A second fence starts listing the op between the unlocked listing read and the hold.
        if not injected["done"]:
            injected["done"] = True
            other.erasing_ops = [OP]
            other.erasing_attempts = [attempt_entry(OP, "B")]

    store.after_listing = inject

    out = release_attempt(store, OP, "B")

    assert out == ReleaseResult(released=["ns", "other"], attempt_lost=False)
    # Round 1: unlocked listing, held re-scan that sees the new fence, no write. Round 2: the
    # listing now returns both keys, so the re-scan and both writes are under the hold.
    assert store.log == [
        ("read", False),
        ("read", True),
        ("read", False),
        ("read", True),
        ("write", True),
        ("write", True),
    ]
    assert [held for _, held in store.log[1:]] == [True, False, True, True, True]
    assert store.held is False
    assert f.erasing_ops == [] and f.erasing_attempts == []
    assert other.erasing_ops == [] and other.erasing_attempts == []


def test_falkor_release_reports_attempt_lost_when_a_fence_lacks_our_entry() -> None:
    store = _FalkorStyleStore()
    f = store.fence("ns")
    f.epoch = 3
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]
    other = store.fence("other")
    other.epoch = 1
    injected = {"done": False}

    def inject() -> None:
        # A fence listing the op without our entry appears after the unlocked listing read.
        if not injected["done"]:
            injected["done"] = True
            other.erasing_ops = [OP]
            other.erasing_attempts = [attempt_entry(OP, "A")]

    store.after_listing = inject

    out = release_attempt(store, OP, "B")

    assert out == ReleaseResult(released=[], attempt_lost=True)
    assert store.log == [("read", False), ("read", True)]
    assert store.held is False
    assert f.erasing_ops == [OP] and f.erasing_attempts == [attempt_entry(OP, "B")]
    assert f.epoch == 3
    assert other.erasing_ops == [OP] and other.erasing_attempts == [attempt_entry(OP, "A")]
    assert other.epoch == 1

def test_falkor_refused_take_leaves_the_timestamps_untouched() -> None:
    store = _FalkorStyleStore()
    f = store.fence("ns")
    f.epoch = 1
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]
    f.locked_at = "sentinel-locked"
    f.last_seal_at = "sentinel-sealed"
    bumps = {"n": 0}

    def owns() -> bool:
        # The epoch moves inside the hold, between the read and the guarded write.
        bumps["n"] += 1
        f.epoch += 1
        return True

    with pytest.raises(ErasureAttemptContendedError):
        take_attempt(store, OP, ["ns"], "A", owns, max_attempts=2)
    assert bumps["n"] == 2
    assert f.epoch == 3  # only the two bumps; the refused writes bumped nothing
    assert f.locked_at == "sentinel-locked"
    assert f.last_seal_at == "sentinel-sealed"
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "B")]
    assert store.writes_since == []
    # Every round's epoch read and refused write happened under the hold; the owns check too.
    assert store.log == [("read", True), ("write", True)] * 2
    assert store.held is False


# ---------------------------------------------------------------------------------------------
# T3: C1/C2 interleavings inside A's ``owns`` callback
# ---------------------------------------------------------------------------------------------
def _b_take(f: _Fence) -> None:
    """B takes the fence: bump the epoch, list the op, record B's attempt entry."""
    f.epoch += 1
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "B")]


def _b_release(f: _Fence) -> None:
    """B releases the fence: drop the op and the entry, bump the epoch again."""
    f.epoch += 1
    f.erasing_ops = []
    f.erasing_attempts = []


def _b_interleaving(f: _Fence, *, release: bool, on_b: Any = None) -> Any:
    """An ``owns`` for A that lets B take the fence (and optionally release) on its first call.

    B's take is the journal claim plus the fence write: the epoch bumps and the entry becomes
    B's. ``release=True`` adds B's release, which empties the op and the entry and bumps the
    epoch once more. The first call returns True (A still owns the journal row when it checks);
    every later call returns False, so a retried round sees the token gone. ``on_b``, when given,
    runs right after B's take/release with the fence state B left.
    """
    calls = {"n": 0}

    def owns() -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            _b_take(f)
            if release:
                _b_release(f)
            if on_b is not None:
                on_b(f)
            return True
        return False
    return owns


def _assert_b_state(f: _Fence, *, epoch: int, ops: list[str], entries: list[str]) -> None:
    """B's fence state is exactly what B left: A wrote no entry and no timestamp."""
    assert f.epoch == epoch
    assert f.erasing_ops == ops
    assert f.erasing_attempts == entries
    assert f.locked_at is None
    assert f.last_seal_at is None


@pytest.mark.parametrize("release", [False, True], ids=["b-takes", "b-takes-and-releases"])
def test_take_attempt_loses_when_b_takes_inside_a_owns_callback(release: bool) -> None:
    store = _Neo4jStyleStore()
    f = store.fence("ns")
    f.epoch = 1
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]

    with pytest.raises(ErasureAttemptLostError):
        take_attempt(store, OP, ["ns"], "A", _b_interleaving(f, release=release))

    if release:
        _assert_b_state(f, epoch=3, ops=[], entries=[])
    else:
        _assert_b_state(f, epoch=2, ops=[OP], entries=[attempt_entry(OP, "B")])
    assert store.writes_since == []


@pytest.mark.parametrize("release", [False, True], ids=["b-takes", "b-takes-and-releases"])
def test_seal_namespace_loses_when_b_takes_inside_a_owns_callback(release: bool) -> None:
    store = _Neo4jStyleStore()
    f = store.fence("ns")
    f.epoch = 1
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]

    with pytest.raises(ErasureAttemptLostError):
        seal_namespace(store, OP, "ns", attempt_id="A", owns=_b_interleaving(f, release=release))

    if release:
        _assert_b_state(f, epoch=3, ops=[], entries=[])
    else:
        _assert_b_state(f, epoch=2, ops=[OP], entries=[attempt_entry(OP, "B")])
    assert store.writes_since == []


class _CommittedTakeoverStore(_Neo4jStyleStore):
    """A Neo4j-shaped store where B's takeover is a separate committed transaction.

    ``execute_write`` restores the snapshot when A's transaction raises, as a Neo4j transaction
    rolls back, and re-applies the fence state B left on top: B's take (and release) committed
    outside A's transaction, so A's rollback cannot wipe it.
    """

    def __init__(self) -> None:
        super().__init__()
        #: the fence B took over, and the state B left (epoch, erasing_ops, erasing_attempts)
        self.b_key: str | None = None
        self.b_state: tuple[int, list[str], list[str]] | None = None

    def execute_write(self, work: Any, **kwargs: Any) -> Any:
        try:
            return super().execute_write(work, **kwargs)
        except Exception:
            if self.b_state is not None:
                epoch, ops, entries = self.b_state
                f = self.fence(str(self.b_key))
                f.epoch, f.erasing_ops, f.erasing_attempts = epoch, list(ops), list(entries)
            raise


def _record_b_state(store: _CommittedTakeoverStore, key: str) -> Any:
    """An ``on_b`` hook that records the fence state B left, for ``execute_write`` to re-apply."""

    def record(f: _Fence) -> None:
        store.b_key = key
        store.b_state = (f.epoch, list(f.erasing_ops), list(f.erasing_attempts))

    return record


@pytest.mark.parametrize("release", [False, True], ids=["b-takes", "b-takes-and-releases"])
def test_seal_memory_loses_when_b_takes_inside_a_owns_callback(release: bool) -> None:
    store = _CommittedTakeoverStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")
    f = store.fence("ns")
    f.epoch = 1
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]

    owns = _b_interleaving(f, release=release, on_b=_record_b_state(store, "ns"))
    with pytest.raises(ErasureAttemptLostError):
        seal_memory(store, OP, [target], attempt_id="A", owns=owns)
    if release:
        _assert_b_state(f, epoch=3, ops=[], entries=[])
    else:
        _assert_b_state(f, epoch=2, ops=[OP], entries=[attempt_entry(OP, "B")])
    assert store.writes_since == []


# ---------------------------------------------------------------------------------------------
# T1: release race --- B takes over after A's scan and before A's guarded write
# ---------------------------------------------------------------------------------------------
class _ReleaseRaceStore(_Neo4jStyleStore):
    """A Neo4j-shaped store where B's take can land after A's scan, before A's guarded write.

    The guarded release statement is evaluated at write time: the guard (the op is still in
    ``erasing_ops`` AND A's entry is still in ``erasing_attempts``) is checked against the fence
    the fake holds when the statement runs, so a takeover that landed after A's scan makes A's
    write return no row. ``execute_write`` restores the snapshot on the ``_Retry`` that follows,
    as a Neo4j transaction rolls back, and re-applies B's committed takeover on top.
    """

    def __init__(self) -> None:
        super().__init__()
        #: the fence B takes over, and the hook that runs right after A's scan statement
        self.race_key: str | None = None
        self.after_scan: Any = None
        #: the fence state B left, re-applied after A's rolled-back transaction
        self._b_state: tuple[int, list[str], list[str]] | None = None

    def execute_write(self, work: Any, **kwargs: Any) -> Any:
        writes = len(self.writes_since)
        try:
            return super().execute_write(work, **kwargs)
        except Exception:
            del self.writes_since[writes:]
            if self._b_state is not None:
                epoch, ops, entries = self._b_state
                f = self.fence(str(self.race_key))
                f.epoch, f.erasing_ops, f.erasing_attempts = epoch, list(ops), list(entries)
            raise

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        if "WHERE e <> $entry]" in query:
            return self._guarded_release(params)
        rows = super()._dispatch(query, params)
        if (
            self._in_tx
            and self.after_scan is not None
            and "RETURN f.namespace_key AS key, coalesce(f.erasing_attempts, []) AS attempts" in query
        ):
            hook, self.after_scan = self.after_scan, None
            hook()
        return rows

    def _guarded_release(self, params: dict[str, Any]) -> list[dict]:
        """The guarded release write: apply only where the op AND our entry are still listed."""
        key = str(params.get("key"))
        f = self.fences.get(key)
        if (
            f is None
            or params["op_id"] not in f.erasing_ops
            or params["entry"] not in f.erasing_attempts
        ):
            return []
        f.erasing_ops = [o for o in f.erasing_ops if o != params["op_id"]]
        f.erasing_attempts = [e for e in f.erasing_attempts if e != params["entry"]]
        f.epoch += 1
        self.writes_since.append("release")
        return [{"key": key, "epoch": f.epoch}]


def _b_takeover(store: _ReleaseRaceStore, key: str) -> Any:
    """A hook that lets B take ``key`` over: B's entry replaces A's and the epoch bumps."""
    f = store.fence(key)

    def take_over() -> None:
        _b_take(f)
        store._b_state = (f.epoch, list(f.erasing_ops), list(f.erasing_attempts))

    return take_over


def test_release_attempt_is_lost_when_b_takes_over_after_a_scans() -> None:
    store = _ReleaseRaceStore()
    f = store.fence("ns")
    f.epoch = 3
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]
    store.race_key = "ns"
    store.after_scan = _b_takeover(store, "ns")

    out = release_attempt(store, OP, "A")

    assert out == ReleaseResult(released=[], attempt_lost=True)
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "B")]
    assert f.epoch == 4
    assert store.writes_since == []


def test_release_attempt_is_lost_when_b_takes_over_a_second_listing_fence() -> None:
    store = _ReleaseRaceStore()
    first = store.fence("a")
    first.epoch = 3
    first.erasing_ops = [OP]
    first.erasing_attempts = [attempt_entry(OP, "A")]
    second = store.fence("b")
    second.epoch = 5
    second.erasing_ops = [OP]
    second.erasing_attempts = [attempt_entry(OP, "A")]
    store.race_key = "b"
    store.after_scan = _b_takeover(store, "b")

    out = release_attempt(store, OP, "A")

    assert out == ReleaseResult(released=[], attempt_lost=True)
    # A's guarded write for "a" succeeded, then "b" returned no row: the transaction rolled back,
    # so "a" carries no trace of A's release and B's takeover of "b" survives.
    assert first.erasing_ops == [OP]
    assert first.erasing_attempts == [attempt_entry(OP, "A")]
    assert first.epoch == 3
    assert second.erasing_ops == [OP]
    assert second.erasing_attempts == [attempt_entry(OP, "B")]
    assert second.epoch == 6
    assert store.writes_since == []
