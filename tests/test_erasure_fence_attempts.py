"""Offline fence-attempt tests (ADR 0028 step 1, unit 1) with in-memory fakes.

These exercise the compare-and-set logic of ``take_attempt`` / ``seal_*`` / ``release_attempt``
without a graph: a fake store interprets the exact statements the primitives issue, and a fake
``owns`` predicate simulates the caller's owner token. The real-Neo4j/FalkorDB scenarios live in
``tests/test_erasure_fence_attempts_online.py``.
"""

from __future__ import annotations

import threading
import uuid as uuidlib
from contextlib import contextmanager
from time import monotonic
from typing import Any

import pytest

from menhir.infrastructure import erasure_fence as ef
from menhir.infrastructure import erasure_fence_attempts as attempts
from menhir.infrastructure import cypher_dialect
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
from menhir.infrastructure.falkor import NamespaceFenceLocks

pytestmark = pytest.mark.unit

OP = "op-0001"

#: Bound on every fence-lock wait: an impossible schedule fails the test instead of hanging.
_LOCK_WAIT_S = 5.0


@pytest.fixture(autouse=True)
def _falkor_by_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Send the Falkor-shaped fake down the native seal path (production checks the class)."""
    monkeypatch.setattr(
        ef, "_is_falkor", lambda store: getattr(store, "cypher_engine", None) == "falkor"
    )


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
    would. ``fence_locks.hold`` takes the production ``NamespaceFenceLocks`` with a deadline, so a
    schedule the real locks forbid times out here too.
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
        #: the keys of the active ``fence_locks.hold`` context, empty outside one
        self.held_keys: frozenset[str] = frozenset()
        #: Optional hook run once, right before the next ``fence_locks.hold`` takes its locks
        self.before_hold: Any = None
        #: Optional hook run right after an unlocked listing read (a fence appearing mid-release)
        self.after_listing: Any = None
        #: Optional hook run right after every target-key pre-read (the seal reads it twice)
        self.after_target_read: Any = None

    class _Locks:
        def __init__(self, store: _SnapshotStore) -> None:
            self._store = store
            self._real = NamespaceFenceLocks()

        @contextmanager
        def hold(self, keys: Any, **kwargs: Any):  # noqa: ANN201
            keys = list(keys)
            hook, self._store.before_hold = self._store.before_hold, None
            if hook is not None:
                hook()
            with self._real.hold(keys, deadline=monotonic() + _LOCK_WAIT_S) as ordered:
                self._store.held_keys = frozenset(ordered)
                try:
                    yield ordered
                finally:
                    self._store.held_keys = frozenset()

    @property
    def held(self) -> bool:
        """True while a ``fence_locks.hold`` context is active."""
        return bool(self.held_keys)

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
        markers = {op: set(uuids) for op, uuids in self.markers.items()}
        self._in_tx = True
        try:
            return work(self)
        except Exception:
            self._restore(snap)
            self.markers = markers
            raise
        finally:
            self._in_tx = False

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:  # noqa: C901
        key = params.get("key")
        if "WITH f WHERE coalesce(f.erasure_epoch, 0) = $epoch" in query:
            self.log.append(("write", self.held))
            return self._take_write(key, params)
        if "SET f.lock_nonce = $fence_nonce" in query:
            # The legacy seal bump of ``_lock_and_bump``: bump the epoch, append the op, no entry.
            # Checked BEFORE the release-memory pattern: ``_BUMP_AND_APPEND`` (A6) now also drops
            # this op's attempt entries, so its statement carries ``WHERE NOT e STARTS WITH`` too.
            self.log.append(("write", self.held))
            return self._legacy_bump_write(key, params)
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
        if "MERGE (m:ErasureMarker" in query:
            # Checked BEFORE the bare ``SET m.*`` pattern: the Falkor native seal merges the markers
            # and stamps the primary fields in ONE statement (``MERGE ... WITH m WHERE ... SET m``).
            self.log.append(("write", self.held))
            for it in params.get("items", []):
                self.markers.setdefault(params["op_id"], set()).add(it["uuid"])
            if "SET m.sealed_epoch" in query:
                self._stamp_markers(params)
            return []
        if "SET m.released_epoch" in query or "SET m.sealed_epoch" in query:
            self.log.append(("write", self.held))
            self._stamp_markers(params)
            return []
        if "RETURN DISTINCT m.namespace_key AS key" in query:
            self.log.append(("read", self.held))
            op = params["op_id"]
            keys = {self.target_keys[u] for u in self.markers.get(op, set()) if u in self.target_keys}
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
            rows = [
                {"key": self.target_keys[u], "uuid": u}
                for u in params.get("targets", [])
                if u in self.target_keys
            ]
            # Runs after every target-key pre-read (the seal reads it before and inside its lock).
            if self.after_target_read is not None:
                self.after_target_read()
            return rows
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
        # The ``$require_listed`` guard: a take that may not close or re-claim a fence applies only
        # where the fence already lists the op. A refused write returns no row and changes nothing
        # --- not even the MERGE-created fence, which is dropped again.
        if params.get("require_listed") and params["op_id"] not in f.erasing_ops:
            if key is not None and not f.erasing_ops and not f.erasing_attempts and f.epoch == 0:
                del self.fences[key]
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
        """The legacy seal bump: MERGE the fence, bump the epoch, append the op, no attempt entry.

        ``_BUMP_AND_APPEND`` (A6) also drops this op's stale attempt entries: the sweep reuses it,
        so a legacy bump must clear ``"<op>:*"`` entries the same way the release does.
        """
        f = self.fences.get(key) if key is not None else None
        if f is None:
            f = self.fence(key)
        f.epoch += 1
        if params["op_id"] not in f.erasing_ops:
            f.erasing_ops.append(params["op_id"])
        f.erasing_attempts = [
            e for e in f.erasing_attempts if not e.startswith(params["entry_prefix"])
        ]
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
        # Per round: the listing read, the epoch pre-read and the in-transaction re-read.
        assert store.log.count(("read", False)) == 3 * limit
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
        The ``$require_listed`` guard is honoured the same way: a take that may not close or
        re-claim a fence applies only where the fence already lists the op, so a fence released
        between the resolve and the write refuses the write (no row, nothing changed).
        """
        key = str(params.get("key"))
        f = self.fences.get(key)
        if (f.epoch if f is not None else 0) != params["epoch"]:
            return []
        if params.get("require_listed") and (
            f is None or params["op_id"] not in f.erasing_ops
        ):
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
    native = attempts._take_write_cypher(cypher_dialect.FALKOR)
    portable = attempts._take_write_cypher(cypher_dialect.NEO4J)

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
    check and every write must happen inside ``fence_locks.hold``. Every statement that names one
    fence key, and every marker written, must have exactly that key held.
    """

    cypher_engine = "falkor"

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        touched = {str(params["key"])} if "key" in params else set()
        touched |= {str(item["key"]) for item in params.get("items", [])}
        assert touched <= self.held_keys, f"{sorted(touched - self.held_keys)} touched unheld"
        return super()._dispatch(query, params)


def _assert_held_after_the_first_resolve(store: _FalkorStyleStore) -> None:
    """Only the first listing read, which learns the keys to hold, runs outside the hold."""
    assert store.log[0] == ("read", False)
    assert len(store.log) > 1
    assert [held for _, held in store.log[1:]] == [True] * (len(store.log) - 1)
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
    _assert_held_after_the_first_resolve(store)
    # The second listing read, the epoch read and the guarded write, in that order, all held.
    assert store.log[1:] == [("read", True), ("read", True), ("write", True)]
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
    # The first unlocked listing read only learns the keys to hold. Under the hold the take
    # resolves again (the hold is not re-entrant), then reads the epochs, checks owns and writes:
    # both held reads and the write happen under the lock.
    assert store.log[0] == ("read", False)
    assert store.log[1:] == [("read", True), ("read", True), ("write", True)]
    assert [held for _, held in store.log[1:]] == [True, True, True]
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
    _assert_held_after_the_first_resolve(store)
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
    held_round = [("read", True), ("read", True), ("write", True)]
    assert store.log == [("read", False), *held_round] * 2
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


# ---------------------------------------------------------------------------------------------
# B3: the guarded statements carry the new guards, and the release locks before it re-scans
# ---------------------------------------------------------------------------------------------
_LISTED_GUARD = "AND (NOT $require_listed OR $op_id IN coalesce(f.erasing_ops, []))"
_RELEASE_OP_GUARD = "WITH f WHERE $op_id IN coalesce(f.erasing_ops, [])"
_RELEASE_ENTRY_GUARD = "AND $entry IN coalesce(f.erasing_attempts, [])"
_RELEASE_EPOCH_BUMP = "f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1"


def test_take_statement_has_the_epoch_and_listed_guards() -> None:
    """The guarded take: the epoch guard (CAS) AND the ``require_listed`` guard, both before SET."""
    for dialect in (cypher_dialect.NEO4J, cypher_dialect.FALKOR):
        cypher = attempts._take_write_cypher(dialect)
        assert _GUARD in cypher
        assert _LISTED_GUARD in cypher
        # Both guards sit between the lock-nonce SET and the conditional SET that writes the state.
        assert cypher.index(_GUARD) < cypher.index(_LISTED_GUARD) < cypher.index(
            "SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1"
        )
        # The lock-nonce SET comes first: it takes the node write lock before the guard is evaluated.
        assert cypher.index("SET f.lock_nonce = $fence_nonce") < cypher.index(_GUARD)


@pytest.mark.parametrize("dialect", [cypher_dialect.NEO4J, cypher_dialect.FALKOR], ids=["neo4j", "falkor"])
def test_take_statement_initialises_a_new_fence_like_the_legacy_lock(dialect: Any) -> None:
    now = dialect.now("fence_now")
    created = f"ON CREATE SET f.generation = 0, f.created_at = {now}, f.erasure_epoch = 0 "
    assert created in ef.fence_lock_cypher("$key", now_expression=now)
    assert created in attempts._take_write_cypher(dialect)


def test_release_statement_has_the_op_and_entry_guards_and_the_epoch_bump() -> None:
    """The guarded release: op AND entry guards, then the state write that bumps the epoch."""
    for dialect in (cypher_dialect.NEO4J, cypher_dialect.FALKOR):
        cypher = attempts._release_attempt_cypher(dialect)
        assert _RELEASE_OP_GUARD in cypher
        assert _RELEASE_ENTRY_GUARD in cypher
        assert _RELEASE_EPOCH_BUMP in cypher
        # The first (lock-nonce) SET takes the node lock; both guards precede the second SET.
        first_set = cypher.index("SET f.lock_nonce = $nonce")
        assert first_set < cypher.index(_RELEASE_OP_GUARD) < cypher.index(_RELEASE_ENTRY_GUARD)
        assert cypher.index(_RELEASE_ENTRY_GUARD) < cypher.index(_RELEASE_EPOCH_BUMP)
        assert cypher.index(_RELEASE_OP_GUARD) < cypher.index(_RELEASE_EPOCH_BUMP)


def test_release_locks_the_fences_before_it_re_scans() -> None:
    """The Neo4j release locks every listing fence, then re-scans the entries under those locks."""
    store = _SnapshotStore()
    f = store.fence("ns")
    f.epoch = 3
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]

    release_attempt(store, OP, "A")

    queries = [q for q, _ in store.calls]
    listing = next(
        i for i, q in enumerate(queries) if "coalesce(f.erasing_ops, [])" in q and "RETURN f.namespace_key AS key" in q
    )
    lock = next(i for i, q in enumerate(queries) if "SET f.lock_nonce = $nonce RETURN f.namespace_key AS key" in q)
    scan = next(i for i, q in enumerate(queries) if "coalesce(f.erasing_attempts, []) AS attempts" in q)
    write = next(i for i, q in enumerate(queries) if "WHERE e <> $entry]" in q)
    # Order: learn the keys, lock them, re-scan the entries (under the locks), then write guarded.
    assert listing < lock < scan < write


# ---------------------------------------------------------------------------------------------
# B4: offline counterexamples on BOTH the Neo4j-style and Falkor-style stores
# ---------------------------------------------------------------------------------------------
_STORE_CLASSES = [_Neo4jStyleStore, _FalkorStyleStore]


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
def test_namespace_replay_empty_resolve_returns_zero_and_a_replaced_attempts_release_is_lost(
    store_cls: type,
) -> None:
    """B4a (old): an EMPTY resolve returns 0, and a replaced attempt's release is lost.

    ``take_attempt_for_namespace_replay`` for B resolves an EMPTY key set (nothing lists the op
    yet) and returns 0 without writing. Inside B's ``owns`` callback the fence starts listing the
    op under B's entry, and A --- a replaced attempt --- releases it twice. Both of A's releases
    are no-ops: A does not hold the entry, so the fence stays closed and its epoch is unchanged.
    """
    store = store_cls()
    f = store.fence("ns")
    f.epoch = 5
    released: list[ReleaseResult] = []

    def owns() -> bool:
        # B lists the keys (B's entry, one bump) --- the op is now on the fence under B.
        f.erasing_ops = [OP]
        f.erasing_attempts = [attempt_entry(OP, "B")]
        f.epoch = 6
        # A releases "after B listed the keys", and again inside B's owns: both are no-ops.
        released.append(release_attempt(store, OP, "A"))
        released.append(release_attempt(store, OP, "A"))
        return True

    epoch = take_attempt_for_namespace_replay(store, OP, "B", owns)

    assert epoch == 0  # the resolve was empty: nothing written, no fence closed
    assert released == [
        ReleaseResult(released=[], attempt_lost=True),
        ReleaseResult(released=[], attempt_lost=True),
    ]
    # The fence stays closed (B still lists the op) and A's releases did not move the epoch.
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "B")]
    assert f.epoch == 6
    assert store.writes_since == []


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
def test_memory_replay_empty_resolve_returns_zero_and_a_replaced_attempts_release_is_lost(
    store_cls: type,
) -> None:
    """B4b (old): the same for a listing fence WITHOUT a marker on a memory replay.

    ``take_attempt_for_memory_replay`` for B resolves nothing (no markers, no listing fence) and
    returns 0. Inside B's ``owns`` a fence starts listing the op under B (no marker is created),
    and A releases twice: both no-ops, so the fence --- a plain listing fence, ``require_listed``
    True --- stays closed and its epoch is unchanged.
    """
    store = store_cls()
    f = store.fence("ns")
    f.epoch = 2
    released: list[ReleaseResult] = []

    def owns() -> bool:
        f.erasing_ops = [OP]
        f.erasing_attempts = [attempt_entry(OP, "B")]
        f.epoch = 3
        released.append(release_attempt(store, OP, "A"))
        released.append(release_attempt(store, OP, "A"))
        return True

    epoch = take_attempt_for_memory_replay(store, OP, "B", owns)

    assert epoch == 0
    assert released == [
        ReleaseResult(released=[], attempt_lost=True),
        ReleaseResult(released=[], attempt_lost=True),
    ]
    assert f.erasing_ops == [OP]  # the listing fence stays closed, no marker was written
    assert f.erasing_attempts == [attempt_entry(OP, "B")]
    assert f.epoch == 3
    assert store.markers == {}


# ---------------------------------------------------------------------------------------------
# B4a/B4b counterexamples: A releases the fence BETWEEN B's resolve and B's epoch read, and
# again inside B's ``owns`` callback. The ``$require_listed`` guard is what refuses B's write.
# ---------------------------------------------------------------------------------------------
_EPOCH_READ = "RETURN coalesce(f.erasure_epoch, 0) AS epoch"


class _ReleaseRaceOnEpochReadStore(_Neo4jStyleStore):
    """Runs ``hook`` once, right before the first epoch read.

    The replay takes and the memory seal resolve the key set (a listing read), then read the epochs
    of those keys. A release that lands in that window is the counterexample: the resolve saw the
    fence listing the op, the epoch read sees the fence already open, so only ``$require_listed``
    can refuse the write.
    """

    def __init__(self) -> None:
        super().__init__()
        self.hook: Any = None

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        if self.hook is not None and _EPOCH_READ in query:
            hook, self.hook = self.hook, None
            hook()
        return super()._dispatch(query, params)


def _race_after_the_resolve(store_cls: type, race: Any) -> Any:
    """A store where ``race(store)`` runs once, after the first resolve.

    FalkorDB reads the epochs under the fence locks, which a release needs too, so there the race
    lands right before the hold.
    """
    if store_cls is _FalkorStyleStore:
        falkor = _FalkorStyleStore()
        falkor.before_hold = lambda: race(falkor)
        return falkor
    neo4j = _ReleaseRaceOnEpochReadStore()
    neo4j.hook = lambda: race(neo4j)
    return neo4j


def _release_a(store: _SnapshotStore, released: list[ReleaseResult]) -> None:
    """A's real release: it holds the fence, so it succeeds and opens the fence."""
    released.append(release_attempt(store, OP, "A"))


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
def test_namespace_replay_release_between_resolve_and_epoch_read_refuses_b(store_cls: type) -> None:
    """B4a: A releases between B's resolve and B's epoch read; B's write is refused, fence open.

    A holds the fence (``erasing_ops=[OP]``, ``erasing_attempts=[entry A]``, epoch e). B's
    ``take_attempt_for_namespace_replay`` resolves the key (non-empty). A then releases --- the
    real ``release_attempt(store, OP, "A")`` succeeds, bumps the epoch to e+1 and opens the fence
    (``erasing_ops`` empty) --- at the moment BETWEEN B's resolve and B's epoch read. A's release
    is called a second time inside B's ``owns`` callback; that second one is a no-op
    (``released=[]``, ``attempt_lost=False``) since nothing lists the op.

    Expected: B returns 0, the fence stays open, ``erasing_attempts`` has no B entry, the epoch
    equals e+1 after A's release and does not change afterwards, and B writes nothing.
    """
    released: list[ReleaseResult] = []
    store = _race_after_the_resolve(store_cls, lambda s: _release_a(s, released))
    f = store.fence("ns")
    f.epoch = 4
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]
    owns_calls = {"n": 0}

    def owns() -> bool:
        # A's release is called a second time inside B's owns: nothing lists the op, so it is a
        # no-op (released=[], attempt_lost=False). Only once, on the first owns check.
        owns_calls["n"] += 1
        if owns_calls["n"] == 1:
            released.append(release_attempt(store, OP, "A"))
        return True

    epoch = take_attempt_for_namespace_replay(store, OP, "B", owns)

    assert epoch == 0
    assert released == [
        ReleaseResult(released=["ns"], attempt_lost=False),
        ReleaseResult(released=[], attempt_lost=False),
    ]
    # The fence stays open: A's release emptied erasing_ops and no B entry was written.
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert f.epoch == 5  # e + 1 from A's release, unchanged afterwards
    # B wrote nothing: the only write was A's release.
    assert "take" not in store.writes_since
    assert "release" in store.writes_since


def test_namespace_replay_release_inside_owns_refuses_b_and_next_round_resolves_empty() -> None:
    """B4a variant: A releases inside B's ``owns`` (after B read the epochs); the epoch CAS
    guard refuses B's write and the next round resolves empty.

    A holds the fence. B's ``take_attempt_for_namespace_replay`` resolves the key and reads the
    epochs (e). Inside B's ``owns`` callback A releases: the real ``release_attempt`` succeeds,
    bumps the epoch to e+1 and opens the fence. B's guarded write then compares against the
    epoch it read (e), which no longer matches, so it returns no row and the round rolls back.
    The next round resolves empty (nothing lists the op) and returns 0.
    """
    store = _Neo4jStyleStore()
    f = store.fence("ns")
    f.epoch = 4
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]
    released: list[ReleaseResult] = []

    owns_calls = {"n": 0}

    def owns() -> bool:
        # A releases inside B's owns, after B read the epochs: the epoch CAS guard refuses B.
        owns_calls["n"] += 1
        if owns_calls["n"] == 1:
            released.append(release_attempt(store, OP, "A"))
        return True

    epoch = take_attempt_for_namespace_replay(store, OP, "B", owns)

    assert epoch == 0
    assert released == [ReleaseResult(released=["ns"], attempt_lost=False)]
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert f.epoch == 5  # e + 1 from A's release, unchanged afterwards
    assert "take" not in store.writes_since
    assert "release" in store.writes_since


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
def test_memory_replay_release_between_resolve_and_epoch_read_refuses_b(store_cls: type) -> None:
    """B4b: the same for a listing fence WITHOUT a marker on a memory replay.

    A holds the fence (``erasing_ops=[OP]``, ``erasing_attempts=[entry A]``, epoch 2). B's
    ``take_attempt_for_memory_replay`` resolves the listing fence (no marker, so ``require_listed``
    True). A releases between B's resolve and B's epoch read: the real ``release_attempt``
    succeeds, bumps the epoch to 3 and opens the fence. A's release is called a second time
    inside B's ``owns`` callback: a no-op (``released=[]``, ``attempt_lost=False``).

    Expected: B returns 0, the fence stays open, no marker is created, the epoch equals 3 after
    A's release and does not change afterwards, and B writes nothing.
    """
    released: list[ReleaseResult] = []
    store = _race_after_the_resolve(store_cls, lambda s: _release_a(s, released))
    f = store.fence("ns")
    f.epoch = 2
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]
    owns_calls = {"n": 0}

    def owns() -> bool:
        # A's release is called a second time inside B's owns: nothing lists the op, so it is a
        # no-op (released=[], attempt_lost=False). Only once, on the first owns check.
        owns_calls["n"] += 1
        if owns_calls["n"] == 1:
            released.append(release_attempt(store, OP, "A"))
        return True

    epoch = take_attempt_for_memory_replay(store, OP, "B", owns)

    assert epoch == 0
    assert released == [
        ReleaseResult(released=["ns"], attempt_lost=False),
        ReleaseResult(released=[], attempt_lost=False),
    ]
    # The fence stays open: A's release emptied erasing_ops and no B entry was written.
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert f.epoch == 3  # e + 1 from A's release, unchanged afterwards
    assert store.markers == {}  # no marker was created
    # B wrote nothing: the only write was A's release.
    assert "take" not in store.writes_since
    assert "release" in store.writes_since


def test_memory_replay_release_inside_owns_refuses_b_and_next_round_resolves_empty() -> None:
    """B4b variant: A releases inside B's ``owns`` (after B read the epochs); the epoch CAS
    guard refuses B's write and the next round resolves empty.

    A holds the fence (epoch 2). B's ``take_attempt_for_memory_replay`` resolves the listing fence
    and reads the epochs (2). Inside B's ``owns`` callback A releases: the real ``release_attempt``
    succeeds, bumps the epoch to 3 and opens the fence. B's guarded write then compares against
    the epoch it read (2), which no longer matches, so it returns no row and the round rolls back.
    The next round resolves empty (no marker, nothing lists the op) and returns 0.
    """
    store = _Neo4jStyleStore()
    f = store.fence("ns")
    f.epoch = 2
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]
    released: list[ReleaseResult] = []

    owns_calls = {"n": 0}

    def owns() -> bool:
        # A releases inside B's owns, after B read the epochs: the epoch CAS guard refuses B.
        owns_calls["n"] += 1
        if owns_calls["n"] == 1:
            released.append(release_attempt(store, OP, "A"))
        return True

    epoch = take_attempt_for_memory_replay(store, OP, "B", owns)

    assert epoch == 0
    assert released == [ReleaseResult(released=["ns"], attempt_lost=False)]
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert f.epoch == 3  # e + 1 from A's release, unchanged afterwards
    assert store.markers == {}  # no marker was created
    assert "take" not in store.writes_since
    assert "release" in store.writes_since


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
@pytest.mark.parametrize("target_key", ["a-target", "z-target"])
def test_memory_seal_never_recloses_a_listing_fence_released_before_the_epoch_read(
    store_cls: type, target_key: str
) -> None:
    """B's memory seal resolves A's listing fence; A releases it before B reads the epochs.

    The epochs B compares are read after the release, so they match: only ``require_listed`` keeps
    the seal from closing the fence again. The target fence is sealed, the released one stays open.
    """
    released: list[ReleaseResult] = []
    store = _race_after_the_resolve(store_cls, lambda s: _release_a(s, released))
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, target_key)
    listing = store.fence("listing")
    listing.epoch = 4
    listing.erasing_ops = [OP]
    listing.erasing_attempts = [attempt_entry(OP, "A")]

    out = seal_memory(store, OP, [target], attempt_id="B", owns=_owns_true)

    assert released == [ReleaseResult(released=["listing"], attempt_lost=False)]
    assert out.namespace_keys == [target_key]
    assert listing.erasing_ops == [] and listing.erasing_attempts == []
    assert listing.epoch == 5  # A's release only
    assert store.fence(target_key).erasing_attempts == [attempt_entry(OP, "B")]
    # One bump: the round that still expected the released fence wrote nothing on either engine.
    assert store.fence(target_key).epoch == 1


def _namespace_replay(store: Any, target: str, attempt: str, owns: Any) -> object:
    return take_attempt_for_namespace_replay(store, OP, attempt, owns)


def _memory_replay(store: Any, target: str, attempt: str, owns: Any) -> object:
    return take_attempt_for_memory_replay(store, OP, attempt, owns)


def _memory_seal(store: Any, target: str, attempt: str, owns: Any) -> object:
    return seal_memory(store, OP, [target], attempt_id=attempt, owns=owns)


@pytest.mark.parametrize("take", [_namespace_replay, _memory_replay, _memory_seal])
def test_falkor_release_waits_for_a_take_in_progress_and_is_then_lost(take: Any) -> None:
    """A releases while B holds the locks: A waits, re-reads the entries and finds B's."""
    store = _FalkorStyleStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")
    f = store.fence("ns")
    f.epoch, f.erasing_ops, f.erasing_attempts = 4, [OP], [attempt_entry(OP, "A")]
    released: list[ReleaseResult] = []
    a_scanned = threading.Event()
    a_release = threading.Thread(target=_release_a, args=(store, released))

    def owns() -> bool:
        # A learns the keys to lock, then blocks on them until B is done.
        store.before_hold = a_scanned.set
        a_release.start()
        assert a_scanned.wait(_LOCK_WAIT_S)
        assert released == []
        return True

    take(store, target, "B", owns)
    a_release.join(_LOCK_WAIT_S)

    assert released == [ReleaseResult(released=[], attempt_lost=True)]
    assert f.erasing_ops == [OP] and f.erasing_attempts == [attempt_entry(OP, "B")]
    assert f.epoch == 5  # B's take only


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
def test_seal_namespace_also_reclaims_another_fence_that_lists_the_op(store_cls: type) -> None:
    """A fence the old attempt left listing the op must not make every later seal contend."""
    store = store_cls()
    other = store.fence("other")
    other.epoch, other.erasing_ops, other.erasing_attempts = 100, [OP], [attempt_entry(OP, "A")]

    out = seal_namespace(store, OP, "ns", attempt_id="B", owns=_owns_true)

    assert out.namespace_keys == ["ns"]
    # The caller raises the floor of "ns" to this: the other fence's 101 would refuse new writes.
    assert out.sealed_epoch == store.fence("ns").epoch == 1
    assert other.epoch == 101
    assert store.fence("ns").erasing_attempts == [attempt_entry(OP, "B")]
    assert other.erasing_attempts == [attempt_entry(OP, "B")]
    assert release_attempt(store, OP, "B") == ReleaseResult(released=["ns", "other"])


def _namespace_seal(store: Any, target: str, attempt: str, owns: Any) -> object:
    return seal_namespace(store, OP, "ns", attempt_id=attempt, owns=owns)


@pytest.mark.parametrize("take", [_namespace_seal, _memory_seal])
def test_falkor_take_locks_a_fence_that_starts_listing_the_op_before_the_hold(take: Any) -> None:
    """The late fence is not held yet, so the round must start again and hold it first."""
    store = _FalkorStyleStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")

    def a_lists_late() -> None:
        late = store.fence("late")
        late.epoch, late.erasing_ops, late.erasing_attempts = 4, [OP], [attempt_entry(OP, "A")]

    store.before_hold = a_lists_late

    take(store, target, "B", _owns_true)

    for key, epoch in (("ns", 1), ("late", 5)):
        assert store.fence(key).erasing_attempts == [attempt_entry(OP, "B")]
        assert store.fence(key).epoch == epoch  # one bump: the first round wrote nothing


def test_neo4j_seal_marks_the_same_keys_it_fenced() -> None:
    """The target moves to another namespace and back inside one round: nothing mixed commits."""
    store = _Neo4jStyleStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")
    reads = {"n": 0}

    def move_and_return() -> None:
        reads["n"] += 1
        store.target_keys[target] = "ns-2" if reads["n"] == 1 else "ns"

    store.after_target_read = move_and_return

    out = seal_memory(store, OP, [target], attempt_id="A", owns=_owns_true)

    assert out.namespace_keys == ["ns"]
    marked = [params["items"] for _, params in store.calls if "items" in params]
    assert marked == [[{"key": "ns", "uuid": target}]]


class _EntryLostAfterFirstReleaseStore(_FalkorStyleStore):
    """After the first release write, the next fence loses A's entry to a writer without locks."""

    def _release_write(self, key: str | None, params: dict[str, Any]) -> list[dict]:
        rows = super()._release_write(key, params)
        self.fence("b").erasing_attempts = [attempt_entry(OP, "B")]
        return rows


def test_falkor_release_reports_a_partial_release_as_lost() -> None:
    store = _EntryLostAfterFirstReleaseStore()
    for key in ("a", "b"):
        f = store.fence(key)
        f.epoch, f.erasing_ops, f.erasing_attempts = 1, [OP], [attempt_entry(OP, "A")]

    assert release_attempt(store, OP, "A") == ReleaseResult(released=["a"], attempt_lost=True)
    assert store.fence("a").erasing_ops == []
    assert store.fence("b").erasing_ops == [OP]


@pytest.mark.parametrize(
    "call",
    [
        lambda s: take_attempt(s, OP, ["ns"], "", _owns_true),
        lambda s: take_attempt(s, OP, ["ns"], "A", None),
        lambda s: take_attempt_for_namespace_replay(s, OP, "A", None),
        lambda s: take_attempt_for_memory_replay(s, OP, "", _owns_true),
        lambda s: seal_namespace(s, OP, "ns", attempt_id="A"),
        lambda s: seal_namespace(s, OP, "ns", owns=_owns_true),
        lambda s: seal_memory(s, OP, ["t"], attempt_id="", owns=_owns_true),
        lambda s: seal_memory(s, OP, ["t"], attempt_id="A"),
        lambda s: seal_memory(s, OP, ["t"], owns=_owns_true),
        lambda s: release_attempt(s, OP, ""),
    ],
)
def test_an_attempt_needs_both_an_id_and_an_ownership_check(call: Any) -> None:
    store = _SnapshotStore()
    with pytest.raises(ValueError):
        call(store)
    assert store.calls == []


def test_late_seal_target_vanishes_after_the_owns_check_writes_no_fence_and_no_marker() -> None:
    """B4d (Neo4j): the target vanishes after A's ``owns`` check; A writes no fence and no marker.

    The seal re-reads the target ``(uuid, key)`` set right after the queue-node locks and raises
    ``_Retry`` when it changed, so the whole transaction rolls back. With the target gone the next
    round resolves nothing, so the seal returns empty: the fence stays at epoch 0 and lists nothing,
    and no marker is written.
    """
    store = _Neo4jStyleStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")  # fence node exists, epoch 0, lists nothing
    reads = {"n": 0}

    def vanish() -> None:
        reads["n"] += 1
        # read 1: the round's read; read 2: the re-read after ``owns`` and the node locks. Drop the
        # target after read 1 so the re-read sees it gone and the round rolls back.
        store.target_keys.pop(target, None)  # the target node is gone

    store.after_target_read = vanish

    out = seal_memory(store, OP, [target], attempt_id="A", owns=_owns_true)

    assert reads["n"] == 3  # round 1 read twice, round 2 resolved empty
    assert out.namespace_keys == []  # nothing sealed: the round rolled back and resolved empty
    f = store.fence("ns")
    assert f.epoch == 0
    assert f.erasing_ops == []
    assert f.erasing_attempts == []
    assert store.markers.get(OP, set()) == set()


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
def test_partial_seal_then_b_seals_a_second_target_holds_both_and_release_opens_both(
    store_cls: type,
) -> None:
    """B4e: A seals k1, then B seals a target on k2: B takes k1 (listing) and k2 (target)."""
    store = store_cls()
    t1, t2 = uuidlib.uuid4().hex, uuidlib.uuid4().hex
    _seed_seal(store, t1, "k1")
    _seed_seal(store, t2, "k2")

    seal_memory(store, OP, [t1], attempt_id="A", owns=_owns_true)  # A: partial, k1 only
    k1 = store.fence("k1")
    assert k1.erasing_ops == [OP] and k1.erasing_attempts == [attempt_entry(OP, "A")]

    out = seal_memory(store, OP, [t2], attempt_id="B", owns=_owns_true)  # B: k2 target + k1 listing
    assert set(out.namespace_keys) == {"k1", "k2"}
    k1, k2 = store.fence("k1"), store.fence("k2")
    assert k1.erasing_attempts == [attempt_entry(OP, "B")]  # B re-claimed k1
    assert k2.erasing_attempts == [attempt_entry(OP, "B")]

    released = release_attempt(store, OP, "B")
    assert set(released.released) == {"k1", "k2"}
    assert released.attempt_lost is False
    assert k1.erasing_ops == [] and k1.erasing_attempts == []
    assert k2.erasing_ops == [] and k2.erasing_attempts == []


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
def test_seal_with_no_target_left_takes_and_releases_the_listing_fence(store_cls: type) -> None:
    """B4e: with no target left, B takes the listing fence k1 (require_listed) and releases it."""
    store = store_cls()
    k1 = store.fence("k1")
    k1.epoch = 1
    k1.erasing_ops = [OP]
    k1.erasing_attempts = [attempt_entry(OP, "A")]

    # No target resolves to a key: the seal takes only the fence that lists the op.
    out = seal_memory(store, OP, [], attempt_id="B", owns=_owns_true)
    assert out.namespace_keys == ["k1"]
    assert k1.erasing_attempts == [attempt_entry(OP, "B")]

    released = release_attempt(store, OP, "B")
    assert released == ReleaseResult(released=["k1"], attempt_lost=False)
    assert k1.erasing_ops == [] and k1.erasing_attempts == []


@pytest.mark.parametrize("store_cls", _STORE_CLASSES, ids=["neo4j", "falkor"])
def test_op_less_reseal_then_late_release_is_lost_and_leaves_the_fence_closed(
    store_cls: type,
) -> None:
    """B4f: an op-less re-seal (no attempt_id), then A's late release is lost and opens nothing."""
    store = store_cls()
    f = store.fence("ns")
    f.epoch = 1
    f.erasing_ops = [OP]
    f.erasing_attempts = [attempt_entry(OP, "A")]

    seal_namespace(store, OP, "ns")  # op-less re-seal: legacy bump, drops the entry, no new entry
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == []  # the attempt entry is gone

    out = release_attempt(store, OP, "A")
    assert out == ReleaseResult(released=[], attempt_lost=True)
    assert f.erasing_ops == [OP]  # the fence still holds the op ("closed"): A opened nothing
    assert f.erasing_attempts == []


def test_falkor_attempt_memory_seal_succeeds_with_markers_under_the_hold(monkeypatch) -> None:
    """B4g: the Falkor attempt memory seal writes the marker and the attempt under the hold."""
    monkeypatch.setattr(ef, "_is_falkor", lambda _store: True)
    store = _FalkorStyleStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")
    seen: list[bool] = []

    def owns() -> bool:
        seen.append(store.held)
        return True

    out = seal_memory(store, OP, [target], attempt_id="A", owns=owns)

    assert out.namespace_keys == ["ns"]
    assert seen == [True]  # owns is checked under the hold
    f = store.fence("ns")
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "A")]
    assert target in store.markers.get(OP, set())
    # The target pre-reads run before the hold; every statement inside the hold --- the re-read,
    # the epoch read, owns and both writes --- is held.
    assert all(held for kind, held in store.log if kind == "write")
    assert store.log[-1] == ("write", True)
    assert store.held is False


def test_falkor_attempt_memory_seal_raises_when_targets_change_every_round(monkeypatch) -> None:
    """B4g: a target set that changes on every round exhausts MAX_ATTEMPTS -> ContendedError."""
    monkeypatch.setattr(ef, "_is_falkor", lambda _store: True)
    store = _FalkorStyleStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")
    rounds = {"n": 0}

    def churn() -> None:
        # Every in-hold re-read sees a different key for the target, so the round never matches.
        rounds["n"] += 1
        store.target_keys[target] = f"ns-{rounds['n']}"

    store.after_target_read = churn

    with pytest.raises(ErasureAttemptContendedError):
        seal_memory(store, OP, [target], attempt_id="A", owns=_owns_true)

    assert rounds["n"] >= attempts.MAX_ATTEMPTS
    assert store.markers.get(OP, set()) == set()


def test_falkor_attempt_memory_seal_succeeds_when_targets_change_once(monkeypatch) -> None:
    """B4g: a single target change starts the next round, which then succeeds."""
    monkeypatch.setattr(ef, "_is_falkor", lambda _store: True)
    store = _FalkorStyleStore()
    target = uuidlib.uuid4().hex
    _seed_seal(store, target, "ns")
    reads = {"n": 0}

    def change_once() -> None:
        reads["n"] += 1
        # The 2nd read is the in-hold re-read of round 1: move the target's key once.
        if reads["n"] == 2:
            store.target_keys[target] = "ns-2"

    store.after_target_read = change_once

    out = seal_memory(store, OP, [target], attempt_id="A", owns=_owns_true)

    assert out.namespace_keys == ["ns-2"]  # round 2 sealed under the new key
    f = store.fence("ns-2")
    assert f.erasing_ops == [OP]
    assert f.erasing_attempts == [attempt_entry(OP, "A")]
    assert target in store.markers.get(OP, set())


def test_neo4j_take_retries_when_a_fence_starts_listing_the_op_after_the_resolve() -> None:
    """A late take by A lands on a second fence after B resolved: B's round must not commit."""
    store = _Neo4jStyleStore()
    first, late = store.fence("first"), store.fence("late")
    first.erasing_ops, first.erasing_attempts = [OP], [attempt_entry(OP, "A")]
    calls = {"n": 0}

    def owns() -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            late.erasing_ops, late.erasing_attempts = [OP], [attempt_entry(OP, "A")]
            late.epoch += 1
        return True

    take_attempt_for_namespace_replay(store, OP, "B", owns)

    assert calls["n"] == 2
    assert first.erasing_attempts == [attempt_entry(OP, "B")]
    assert late.erasing_attempts == [attempt_entry(OP, "B")]
    assert first.epoch == 1 and late.epoch == 2  # the first round rolled back


def test_legacy_bump_statement_drops_this_ops_attempt_entries() -> None:
    """An op-less seal must not leave an old attempt's entry that could still release it."""
    assert "WHERE NOT e STARTS WITH $entry_prefix]" in ef._BUMP_AND_APPEND
