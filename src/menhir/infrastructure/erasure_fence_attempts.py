"""Fence attempts: one recorded owner per op on the erasure fence (ADR 0028 step 1, unit 1).

Every run of an erase is an *attempt* (a uuid). The fence node records it in
``erasing_attempts`` as ``"<op_id>:<attempt_id>"`` so that a REPLACED attempt can never seal,
release or (later units) delete: a late statement from the old owner must change nothing, even
after the replacing attempt finished. A replacement claims the journal first, then bumps the
epoch, so a late take from the old owner can never match the epoch it read.

The primitives live here (``take_attempt``, ``release_attempt``, the replay variants and their
errors) and ``erasure_fence`` re-exports them, so the public import surface does not change.
This module never imports ``erasure_fence`` (the dependency runs the other way).

Every take resolves its key set through a *resolver* run afresh in every round: the caller
returns a ``dict[str, bool]`` mapping each fence key to ``require_listed``. ``require_listed``
is True for a fence this take must not close or re-claim: the guarded write only applies where
the fence already lists the op (``A3``), so a key released between the resolve and the write is
refused with ``_Retry`` and simply drops out of the next resolve.

Engine safety is asymmetric in mechanism, not in outcome. On Neo4j the whole round is one
transaction: every key is written or none is. FalkorDB has no rollback, so every take and every
release writes all keys in ONE statement: a single missed guard refuses the whole write and
claims or releases nothing (only ``lock_nonce`` is stamped, and a take may create an empty
fence), so a partial release exists on neither engine. A missed guard is never reported as a
partial release --- the next round re-scans and decides from what it finds.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, TypeVar

from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.erasure_fence_cypher import ERASURE_MARKER_LABEL, FENCE_LABEL
from menhir.infrastructure.erasure_fence_loop_guard import warn_if_on_event_loop

_T = TypeVar("_T")

#: Rows and parameters are opaque mappings of Cypher values; no driver types are imported.
Row = Mapping[str, object]

#: Bound on the compare-and-set rounds; a live contending writer exhausts it and gives up.
MAX_ATTEMPTS = 5


class FenceExecutor(Protocol):
    """A transaction or repository that runs one Cypher statement and returns its rows."""

    def execute(
        self, query: str, params: dict[str, object] | None = None, **kwargs: object
    ) -> list[Row]: ...


class FenceStore(FenceExecutor, Protocol):
    """A fence store: runs statements and write transactions, and owns the per-key locks."""

    fence_locks: LocksHolder

    def execute_write(self, work: Callable[[FenceExecutor], _T], **kwargs: object) -> _T: ...


class LocksHolder(Protocol):
    """The ``fence_locks.hold`` context manager (Falkor only)."""

    def hold(self, keys: Iterable[str | None], **kwargs: object) -> object: ...


#: The caller-owned predicate: does this run still own the PREPARED journal row?
OwnsFn = Callable[[], bool]

#: One fence key -> whether this take must refuse to close or re-claim a fence that does not
#: already list the op (``require_listed`` True).
KeyResolver = Callable[[], "dict[str, bool]"]


class _Retry(Exception):
    """Internal signal: roll the Neo4j transaction back and start the CAS round again."""


class ErasureAttemptLostError(RuntimeError):
    """The owner token no longer owns the PREPARED journal row; nothing was written.

    Unit 2 imports this type. A caller that sees it must treat its own attempt as replaced and
    abandon the operation without touching the graph.
    """


class ErasureAttemptContendedError(RuntimeError):
    """The fence epoch moved under every one of ``max_attempts`` compare-and-set rounds."""


def attempt_entry(op_id: str, attempt_id: str) -> str:
    """The ``erasing_attempts`` entry for ``op_id`` under ``attempt_id``."""
    return f"{op_id}:{attempt_id}"


def _entry_prefix(op_id: str) -> str:
    return f"{op_id}:"


def _ordered_keys(keys: Mapping[str, bool]) -> list[str]:
    """The keys of a resolver result, blank ones dropped, sorted and de-duplicated."""
    return sorted({str(k) for k in keys if k})


def _epoch_of(rows: Iterable[Row]) -> int:
    epoch = 0
    for row in rows:
        epoch = max(epoch, int(row.get("epoch") or 0))
    return epoch


def _read_epochs(tx: FenceExecutor, keys: list[str]) -> dict[str, int]:
    """Read ``erasure_epoch`` of every key; an absent fence reads 0."""
    epochs: dict[str, int] = {}
    for key in sorted(keys):
        rows = tx.execute(
            f"MATCH (f:{FENCE_LABEL} {{namespace_key: $key}}) "
            "RETURN coalesce(f.erasure_epoch, 0) AS epoch",
            {"key": key},
        )
        epochs[key] = _epoch_of(rows)
    return epochs


#: Every item passed its guard, counted by key too, so a duplicate fence cannot stand in for a miss.
_ALL_ITEMS_PASSED = (
    " WITH collect(f) AS passed, count(DISTINCT f.namespace_key) AS passed_keys "
    "WHERE size(passed) = size($items) AND passed_keys = size($items) UNWIND passed AS f"
)


def _take_write_cypher(dialect: CypherDialect) -> str:
    """The guarded write: only where ``erasure_epoch`` still equals the expected epoch, do all three.

    One template renders both engines: Neo4j writes one key per statement (``$key``, ``$epoch``,
    ``$require_listed``), while the native path writes every key in ONE statement (``UNWIND
    $items``: each item carries ``key``, ``epoch`` and ``require_listed``) and proceeds only when
    every item passed its guard (``_ALL_ITEMS_PASSED``).

    ``MERGE`` creates the fence like ``fence_lock_cypher`` does. Before the guard the ``SET``
    only stamps ``lock_nonce``; the conditional ``SET`` after it appends the op (when missing),
    replaces this op's attempt entry, bumps the epoch and stamps ``locked_at`` (plus
    ``last_seal_at`` on the native path, which the orphan sweep reads as
    ``coalesce(last_seal_at, locked_at)``). A mismatched epoch updates zero rows, so nothing
    changes --- not even the timestamps.

    ``require_listed`` adds ``A3``'s guard: an already-listed op is appended idempotently, but
    when this take may not close or re-claim a fence, the write applies only where the op is
    already in ``erasing_ops``. A refused write returns no row, so the caller raises ``_Retry``.
    """
    now_expr = dialect.now("fence_now")
    native = dialect.native
    stamp = f", f.last_seal_at = {now_expr}" if native else ""
    key_expr = "item.key" if native else "$key"
    epoch_expr = "item.epoch" if native else "$epoch"
    listed_expr = "item.require_listed" if native else "$require_listed"
    unwind = "UNWIND $items AS item " if native else ""
    with_item = ", item" if native else ""
    all_passed = _ALL_ITEMS_PASSED if native else ""
    return (
        f"{unwind}MERGE (f:EvidenceNamespaceFence {{namespace_key: {key_expr}}}) "
        f"ON CREATE SET f.generation = 0, f.created_at = {now_expr}, f.erasure_epoch = 0 "
        "SET f.lock_nonce = $fence_nonce "
        f" WITH f{with_item} WHERE coalesce(f.erasure_epoch, 0) = {epoch_expr} "
        f" AND (NOT {listed_expr} OR $op_id IN coalesce(f.erasing_ops, []))"
        f"{all_passed} "
        f" SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1, "
        f" f.locked_at = {now_expr}{stamp}, "
        " f.erasing_ops = CASE WHEN $op_id IN coalesce(f.erasing_ops, []) "
        "   THEN f.erasing_ops ELSE coalesce(f.erasing_ops, []) + [$op_id] END, "
        " f.erasing_attempts = [e IN coalesce(f.erasing_attempts, []) "
        "   WHERE NOT e STARTS WITH $entry_prefix] + [$entry] "
        " RETURN f.namespace_key AS key, f.erasure_epoch AS epoch"
    )


def _take_locked(
    tx: FenceExecutor,
    keys: dict[str, bool],
    op_id: str,
    attempt_id: str,
    expected: dict[str, int],
    *,
    dialect: CypherDialect,
) -> dict[str, int]:
    """CAS round inside a transaction / hold: write every key where its epoch is still ``expected``.

    ``expected`` is the epoch dict the caller read BEFORE its ``owns`` check; it is passed straight
    through as ``$epoch`` (Neo4j) or ``item.epoch`` (native), so the guard compares against that
    read and not against a fresh one. A key whose guarded write returns no row has moved:
    ``_Retry`` is raised, so a Neo4j transaction rolls back (all keys or none) and on FalkorDB the
    single all-or-nothing statement already left every fence unchanged; the caller starts the
    round again. ``keys`` maps each key to its ``require_listed`` flag (``A3``); a key that must
    stay listed but no longer is refuses the same way, and the next resolve drops it. Returns
    each key's new epoch. A zero-key call issues no statement.
    """
    ordered = _ordered_keys(keys)
    if not ordered:
        return {}
    nonce = uuidlib.uuid4().hex
    entry = attempt_entry(op_id, attempt_id)
    params_extra: dict[str, object] = dialect.now_params("fence_now")
    cypher = _take_write_cypher(dialect)
    if dialect.native:
        batches: list[dict[str, object]] = [
            {
                "items": [
                    {"key": key, "epoch": expected[key], "require_listed": bool(keys[key])}
                    for key in ordered
                ],
                "fence_nonce": nonce,
                "op_id": op_id,
                "entry": entry,
                "entry_prefix": _entry_prefix(op_id),
                **params_extra,
            }
        ]
    else:
        batches = [
            {
                "key": key,
                "fence_nonce": nonce,
                "op_id": op_id,
                "entry": entry,
                "entry_prefix": _entry_prefix(op_id),
                "require_listed": bool(keys[key]),
                "epoch": expected[key],
                **params_extra,
            }
            for key in ordered
        ]
    epochs: dict[str, int] = {}
    for batch in batches:
        rows = tx.execute(cypher, batch)
        if not rows:
            raise _Retry()
        if dialect.native:
            for row in rows:
                if row.get("key") is not None:
                    epochs[str(row["key"])] = _epoch_of((row,))
        else:
            epochs[str(batch["key"])] = _epoch_of(rows)
    return {key: epochs[key] for key in sorted(epochs)}


def _require_attempt(attempt_id: str, owns: OwnsFn | None) -> OwnsFn:
    """Refuse an attempt without an id or an ownership check: it would write unguarded."""
    if not attempt_id:
        raise ValueError("attempt_id must not be blank")
    if owns is None:
        raise ValueError("owns is required when attempt_id is given")
    return owns


def _check_owns(owns: OwnsFn) -> None:
    if not owns():
        raise ErasureAttemptLostError("owner token no longer owns the PREPARED journal row")


def _rescan_outside_keys(
    tx: FenceExecutor, op_id: str, taken: dict[str, bool]
) -> list[str]:
    """Keys, sorted, of fences that list the op but lie outside ``taken`` (``A4``).

    After the guarded writes, a fence that started listing the op (or still lists it) and is not
    one of the taken keys means this round cannot be trusted: the caller raises ``_Retry`` and
    resolves again.
    """
    return sorted(set(_listing_keys(tx, op_id)) - set(taken))


def _take_neo4j(
    neo4j: FenceStore,
    op_id: str,
    resolve: KeyResolver,
    attempt_id: str,
    owns: OwnsFn,
    max_attempts: int,
    dialect: CypherDialect,
) -> dict[str, int]:
    """The Neo4j take: resolve, read epochs, check ``owns``, then one CAS write transaction.

    The resolver runs at the top of every round, never once before the loop, so a key released
    between rounds is no longer in the set. An empty resolve checks ``owns`` (so a lost token
    still raises) and returns nothing without writing. Inside the one transaction the round compares the
    epochs, writes every key guarded, then re-scans the fences listing the op and raises ``_Retry``
    if one lies outside the taken keys: all keys or none.
    """
    for _ in range(max_attempts):
        taken = resolve()
        ordered = _ordered_keys(taken)
        if not ordered:
            _check_owns(owns)
            return {}
        expected = _read_epochs(neo4j, ordered)
        _check_owns(owns)

        def work(tx: FenceExecutor) -> dict[str, int]:
            if _read_epochs(tx, ordered) != expected:
                raise _Retry()
            epochs = _take_locked(tx, taken, op_id, attempt_id, expected, dialect=dialect)
            if _rescan_outside_keys(tx, op_id, taken):
                raise _Retry()
            return epochs

        try:
            return neo4j.execute_write(work)
        except _Retry:
            continue
    raise ErasureAttemptContendedError(
        f"take_attempt({op_id}) contended after {max_attempts} rounds"
    )


def _take_falkor(
    neo4j: FenceStore,
    op_id: str,
    resolve: KeyResolver,
    attempt_id: str,
    owns: OwnsFn,
    max_attempts: int,
    dialect: CypherDialect,
) -> dict[str, int]:
    """The Falkor take: resolve, hold the keys, resolve again under the hold, then CAS.

    The first resolve only learns the keys to hold. The hold is not re-entrant, so the keys are
    held once and read again inside it: a key the second resolve does not hold starts the next
    round with the new key set. An empty second resolve checks ``owns`` and returns nothing without
    writing. Every key is written in ONE guarded statement (``UNWIND $items``) that returns rows
    only when every key's guard passed: a single miss claims no fence and ``_Retry`` starts the
    next round.
    """
    for _ in range(max_attempts):
        first = resolve()
        held = _ordered_keys(first)
        if not held:
            _check_owns(owns)
            return {}
        with neo4j.fence_locks.hold(held):
            second = resolve()
            if set(_ordered_keys(second)) - set(held):
                continue
            if not second:
                _check_owns(owns)
                return {}
            expected = _read_epochs(neo4j, _ordered_keys(second))
            _check_owns(owns)
            try:
                return _take_locked(neo4j, second, op_id, attempt_id, expected, dialect=dialect)
            except _Retry:
                continue
    raise ErasureAttemptContendedError(
        f"take_attempt({op_id}) contended after {max_attempts} rounds"
    )


def _run_take(
    neo4j: FenceStore,
    op_id: str,
    resolve: KeyResolver,
    attempt_id: str,
    owns: OwnsFn,
    *,
    max_attempts: int = MAX_ATTEMPTS,
) -> dict[str, int]:
    """Pick the engine once and run the matching take; returns each taken key's new epoch."""
    _require_attempt(attempt_id, owns)
    dialect = dialect_for(neo4j)
    if dialect.native:
        return _take_falkor(neo4j, op_id, resolve, attempt_id, owns, max_attempts, dialect)
    return _take_neo4j(neo4j, op_id, resolve, attempt_id, owns, max_attempts, dialect)


def take_attempt(
    neo4j: FenceStore,
    op_id: str,
    keys: list[str],
    attempt_id: str,
    owns: OwnsFn,
    *,
    max_attempts: int = MAX_ATTEMPTS,
) -> int:
    """Claim the fence for ``attempt_id``: bump the epoch and record the attempt, compare-and-set.

    ``owns`` is a zero-arg callable returning ``True`` while the caller still owns the PREPARED
    journal row. Order: resolve the key set (``keys`` with ``require_listed`` False, so a missing
    fence is created, plus every other fence that already lists the op, which is re-claimed but
    never closed again after a release), read every key's epoch (absent = 0), check ``owns()`` (raising
    ``ErasureAttemptLostError`` and writing nothing when it is gone), then write --- all keys or
    none --- where every key's epoch still equals what was read. A mismatch restarts the
    resolve; ``max_attempts`` rounds in total, then ``ErasureAttemptContendedError``. Returns the
    maximum resulting epoch of ``keys``, or 0 when there are none. A re-claimed fence outside
    ``keys`` never counts: its epoch is unrelated and may be far ahead.
    """
    warn_if_on_event_loop("take_attempt")
    requested = [str(k) for k in keys if k]
    epochs = _run_take(
        neo4j,
        op_id,
        lambda: _target_and_listing_keys(neo4j, op_id, requested),
        attempt_id,
        owns,
        max_attempts=max_attempts,
    )
    return max((epochs[key] for key in requested if key in epochs), default=0)


@dataclass
class ReleaseResult:
    """What an attempt-scoped release did.

    ``released`` lists the namespace keys whose fence dropped the op; ``attempt_lost`` is True
    when a fence still listed the op but under a different (or no) attempt entry, which is left
    untouched. ``released=[]`` with ``attempt_lost=False`` means no fence lists the op; it does
    not prove this attempt is current.
    """

    released: list[str] = field(default_factory=list)
    attempt_lost: bool = False


def _release_attempt_cypher(dialect: CypherDialect) -> str:
    """The guarded release write: only where the fence still lists the op AND our entry.

    One template renders both engines: Neo4j releases one key per statement (``$key``), while the
    native path releases every key in ONE statement (``UNWIND $items``: each item carries ``key``)
    and proceeds only when every item passed its guard (``_ALL_ITEMS_PASSED``).

    Shaped like the take: the ``SET`` before the guard only stamps ``lock_nonce`` (the node write
    lock), the conditional ``SET`` after it removes the op and the entry, bumps the epoch and
    stamps ``locked_at``. A fence that no longer lists the op, or lists it under another attempt
    entry, updates zero rows, so nothing changes --- not even the timestamps; on the native path
    one missed guard refuses the whole statement. On the native path the primary markers are
    stamped in the same statement.
    """
    now_expr = dialect.now("fence_now")
    native = dialect.native
    key_expr = "item.key" if native else "$key"
    unwind = "UNWIND $items AS item " if native else ""
    all_passed = _ALL_ITEMS_PASSED if native else ""
    stamp = (
        "WITH f OPTIONAL MATCH (m:ErasureMarker {op_id: $op_id}) "
        "WHERE m.namespace_key = f.namespace_key AND m.sealed_epoch IS NOT NULL "
        "WITH f, collect(m) AS primaries "
        "FOREACH (m IN primaries | SET m.released_epoch = f.erasure_epoch, m.cascade_done = true) "
    ) if native else ""
    return (
        f"{unwind}MATCH (f:EvidenceNamespaceFence {{namespace_key: {key_expr}}}) "
        "SET f.lock_nonce = $nonce "
        " WITH f WHERE $op_id IN coalesce(f.erasing_ops, []) "
        " AND $entry IN coalesce(f.erasing_attempts, [])"
        f"{all_passed} "
        f" SET f.locked_at = {now_expr}, "
        " f.erasing_ops = [o IN f.erasing_ops WHERE o <> $op_id], "
        " f.erasing_attempts = [e IN coalesce(f.erasing_attempts, []) WHERE e <> $entry], "
        " f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1 "
        f"{stamp}RETURN f.namespace_key AS key, f.erasure_epoch AS epoch"
    )


def _fence_lock_cypher() -> str:
    """Lock one fence node: ``MATCH`` by key and set ONLY ``lock_nonce`` (no guard on entries).

    The ``SET`` takes the node write lock, so the scan that follows in the same transaction reads
    the entries under that lock instead of on read-committed data. The label is written literally
    so the on-loop writer census derives this statement and its callers.
    """
    return (
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) "
        "SET f.lock_nonce = $nonce "
        "RETURN f.namespace_key AS key"
    )


def _listing_keys(tx: FenceExecutor, op_id: str) -> list[str]:
    """Keys of EVERY fence that lists the op, whatever attempt entry it holds (or none)."""
    rows = tx.execute(
        f"MATCH (f:{FENCE_LABEL}) WHERE $op_id IN coalesce(f.erasing_ops, []) "
        "RETURN f.namespace_key AS key",
        {"op_id": op_id},
    )
    return sorted({str(row["key"]) for row in rows if row.get("key") is not None})


def _target_and_listing_keys(
    tx: FenceExecutor, op_id: str, target_keys: Iterable[str]
) -> dict[str, bool]:
    """Target keys (``require_listed`` False) plus every other fence listing the op (True)."""
    taken: dict[str, bool] = {key: False for key in target_keys}
    for key in _listing_keys(tx, op_id):
        taken.setdefault(key, True)
    return taken


def _listing_replay_keys(tx: FenceExecutor, op_id: str) -> dict[str, bool]:
    """The resolver for a replay: every fence that lists the op, all ``require_listed`` True."""
    return {key: True for key in _listing_keys(tx, op_id)}


def _scan_held(tx: FenceExecutor, op_id: str, entry: str) -> tuple[list[str], bool]:
    """Split the fences listing the op into (ours, any-lost): ours hold ``entry``, the rest lost."""
    held = tx.execute(
        f"MATCH (f:{FENCE_LABEL}) WHERE $op_id IN coalesce(f.erasing_ops, []) "
        "RETURN f.namespace_key AS key, coalesce(f.erasing_attempts, []) AS attempts",
        {"op_id": op_id},
    )
    keys: list[str] = []
    lost = False
    for row in held:
        if row.get("key") is None:
            continue
        attempts = {str(e) for e in (row.get("attempts") or [])}
        if entry in attempts:
            keys.append(str(row["key"]))
        else:
            lost = True
    return keys, lost


def _lock_fences(tx: FenceExecutor, keys: list[str], nonce: str) -> None:
    """Lock every key in sorted order, one statement per key, before any entry is read."""
    cypher = _fence_lock_cypher()
    for key in sorted(keys):
        tx.execute(cypher, {"key": key, "nonce": nonce})


def _release_neo4j(
    neo4j: FenceStore, op_id: str, entry: str, max_attempts: int
) -> ReleaseResult:
    """The Neo4j release: lock every listing fence, re-scan under the locks, then write guarded.

    A listing fence without our entry means the attempt is lost and nothing is written. A fence
    of ours outside the locked set, or a guarded write that returns no row, raises ``_Retry``: the
    transaction rolls back (all keys or none) and the round starts again.
    """
    for _ in range(max_attempts):
        try:
            return neo4j.execute_write(
                lambda tx: _release_neo4j_round(tx, op_id, entry)
            )
        except _Retry:
            continue
    raise ErasureAttemptContendedError(
        f"release_attempt({op_id}) contended after {max_attempts} rounds"
    )


def _release_neo4j_round(tx: FenceExecutor, op_id: str, entry: str) -> ReleaseResult:
    """One Neo4j round: (1) read the keys, (2) lock them, (3) re-scan, (4) write guarded."""
    keys = _listing_keys(tx, op_id)
    if not keys:
        return ReleaseResult()
    _lock_fences(tx, keys, uuidlib.uuid4().hex)
    ours, lost = _scan_held(tx, op_id, entry)
    if lost:
        return ReleaseResult(released=[], attempt_lost=True)
    if not set(ours) <= set(keys):
        raise _Retry()
    return _release_attempt_locked(tx, op_id, entry, ours, dialect=dialect_for(tx))


def _release_falkor(
    neo4j: FenceStore, op_id: str, entry: str, max_attempts: int
) -> ReleaseResult:
    """The Falkor release: hold the keys, re-scan under the hold, decide from that scan only.

    The first scan only learns the keys to hold. A second scan that shows a listing fence outside
    the held keys starts the next round with the new key set; ``max_attempts`` rounds, then
    ``ErasureAttemptContendedError``. The guarded release writes every key in ONE all-or-nothing
    statement: a no-row write released nothing, so the next round re-scans and decides again
    from what it finds. A partial release does not exist.
    """
    for _ in range(max_attempts):
        keys = _listing_keys(neo4j, op_id)
        if not keys:
            return ReleaseResult()
        with neo4j.fence_locks.hold(keys):
            ours, lost = _scan_held(neo4j, op_id, entry)
            if lost:
                return ReleaseResult(released=[], attempt_lost=True)
            if not set(ours) <= set(keys):
                continue
            try:
                return _release_attempt_locked(
                    neo4j, op_id, entry, ours, dialect=dialect_for(neo4j)
                )
            except _Retry:
                continue
    raise ErasureAttemptContendedError(
        f"release_attempt({op_id}) contended after {max_attempts} rounds"
    )


def release_attempt(
    neo4j: FenceStore,
    op_id: str,
    attempt_id: str,
    *,
    max_attempts: int = MAX_ATTEMPTS,
) -> ReleaseResult:
    """Release the fence for ``op_id`` iff it still holds this exact attempt entry.

    A fence that lists the op but holds another attempt entry (or none, a legacy fence) is left
    alone and sets ``attempt_lost``. An op listed nowhere is idempotent (``released=[]``,
    ``attempt_lost=False``). If the scan under the locks shows any key lost, nothing is released.
    A release is all or nothing on both engines: Neo4j writes one key per statement inside one
    transaction, FalkorDB writes every key in ONE statement, so a missed guard releases
    nothing and the next round decides again from a new scan. The entries are read under the fence locks (Neo4j: inside the write transaction; Falkor: under
    ``fence_locks.hold``), never on read-committed data.
    """
    warn_if_on_event_loop("release_attempt")
    if not attempt_id:
        raise ValueError("attempt_id must not be blank")
    entry = attempt_entry(op_id, attempt_id)
    if dialect_for(neo4j).native:
        return _release_falkor(neo4j, op_id, entry, max_attempts)
    return _release_neo4j(neo4j, op_id, entry, max_attempts)


def _release_attempt_locked(
    tx: FenceExecutor, op_id: str, entry: str, keys: list[str], *, dialect: CypherDialect
) -> ReleaseResult:
    """Write every re-scanned key with the guarded release statement, all or nothing.

    Neo4j writes one key per statement inside the transaction, so a no-row write raises ``_Retry``
    and the rollback releases every key or none. The native path writes every key in ONE
    all-or-nothing statement (``UNWIND $items``) that returns rows only when every key's guard
    passed: a no-row write releases nothing and raises ``_Retry``, so the caller starts
    the round again and re-scans the loss. Neither engine returns a partial release.
    """
    ordered = sorted(set(keys))
    if not ordered:
        return ReleaseResult()
    nonce = uuidlib.uuid4().hex
    params_extra: dict[str, object] = dialect.now_params("fence_now")
    cypher = _release_attempt_cypher(dialect)
    if dialect.native:
        batches: list[dict[str, object]] = [
            {
                "items": [{"key": key} for key in ordered],
                "op_id": op_id,
                "entry": entry,
                "nonce": nonce,
                **params_extra,
            }
        ]
    else:
        batches = [
            {"key": key, "op_id": op_id, "entry": entry, "nonce": nonce, **params_extra}
            for key in ordered
        ]
    released: set[str] = set()
    for params in batches:
        rows = tx.execute(cypher, params)
        if not rows:
            raise _Retry()
        released.update(str(row["key"]) for row in rows if row.get("key") is not None)
    keys_released = sorted(released)
    if keys_released and not dialect.native:
        tx.execute(
            f"MATCH (m:{ERASURE_MARKER_LABEL} {{op_id: $op_id}}) "
            "WHERE m.sealed_epoch IS NOT NULL "
            f"MATCH (f:{FENCE_LABEL}) WHERE f.namespace_key = m.namespace_key "
            "AND f.namespace_key IN $released "
            "SET m.released_epoch = f.erasure_epoch, m.cascade_done = true",
            {"op_id": op_id, "released": keys_released},
        )
    return ReleaseResult(released=keys_released, attempt_lost=False)


# ---------------------------------------------------------------------------------------------
# Replay variants: finish an attempt's fence bookkeeping without re-sealing or re-deleting.
# ---------------------------------------------------------------------------------------------
def _memory_replay_keys(tx: FenceExecutor, op_id: str) -> dict[str, bool]:
    """Marker keys UNION every fence that still lists the op.

    A marker key is ``require_listed`` False: the replay's closure was already marked, so the
    fence must exist (or be created) to carry this attempt. A fence that lists the op but has no
    marker key is ``require_listed`` True, so a fence released between the resolve and the write
    is refused with ``_Retry`` and drops out of the next resolve. A key that is both a marker key
    and a listing is False.
    """
    marker_keys = {
        str(r["key"])
        for r in tx.execute(
            f"MATCH (m:{ERASURE_MARKER_LABEL} {{op_id: $op_id}}) "
            "RETURN DISTINCT m.namespace_key AS key",
            {"op_id": op_id},
        )
        if r.get("key") is not None
    }
    listing_keys = set(_listing_keys(tx, op_id))
    return {key: key not in marker_keys for key in marker_keys | listing_keys}


def take_attempt_for_memory_replay(
    neo4j: FenceStore, op_id: str, attempt_id: str, owns: OwnsFn
) -> int:
    """Take the attempt over the op's marker keys UNION fences that list the op.

    Skips the seal: a replay that already marked its closure only needs the fence to carry this
    attempt. Marker keys are ``require_listed`` False; a fence that lists the op without a marker
    key is True, so a released one is never closed again. A lost ``owns`` still raises ``ErasureAttemptLostError``.
    """
    warn_if_on_event_loop("take_attempt_for_memory_replay")
    epochs = _run_take(neo4j, op_id, lambda: _memory_replay_keys(neo4j, op_id), attempt_id, owns)
    return max(epochs.values(), default=0)


def take_attempt_for_namespace_replay(
    neo4j: FenceStore, op_id: str, attempt_id: str, owns: OwnsFn
) -> int:
    """Take the attempt over ONLY the fences that still list the op, never creating or closing one.

    A namespace replay has no per-member markers. When no fence lists the op, nothing is written
    and 0 is returned; a lost ``owns`` still raises ``ErasureAttemptLostError``. Because writing
    nothing also leaves an older attempt's in-flight take valid, a caller whose graph step is not
    recorded must use ``seal_namespace`` instead.
    """
    warn_if_on_event_loop("take_attempt_for_namespace_replay")
    epochs = _run_take(neo4j, op_id, lambda: _listing_replay_keys(neo4j, op_id), attempt_id, owns)
    return max(epochs.values(), default=0)
