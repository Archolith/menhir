"""Checked deletes: every graph write of an erase re-checks its own attempt first (ADR 0028 step 1, unit 2).

Unit 1 records which attempt owns a fence. This module turns that record into a guard: it wraps an
existing erase statement so the statement runs only from inside one write transaction (Neo4j) or one
``fence_locks`` hold (Falkor) that has re-read the fence entries under the lock and confirmed the
caller's own attempt entry is still there. The re-check and the write commit together, so a write
whose attempt was replaced by a retry changes nothing.

The primitives (``_listing_keys``, ``_scan_held``, ``_lock_fences``, ``_Retry``, ``MAX_ATTEMPTS`` and
the two error types) are reused from ``erasure_fence_attempts``; the guard never copies them.

Exempt: the View rebuild runs after the attempt's release, without the attempt
(``repair_erased_projections``). It finds its receipts by the erase's op id and reads only surviving
rows. Until View writers check the fence, a later erase that deletes one of those rows during the
rebuild can still race its View write.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TypeVar

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.erasure_fence_attempts import (
    MAX_ATTEMPTS,
    ErasureAttemptContendedError,
    ErasureAttemptLostError,
    FenceExecutor,
    FenceStore,
    _listing_keys,
    _lock_fences,
    _Retry,
    _scan_held,
    attempt_entry,
)
from menhir.infrastructure.namespace_erase_members import (
    ErasureMembersChangedError,
    MembersGateClosed,
    NamespaceMembers,
)

#: Rounds of select, check and gated delete before ``ErasureMembersChangedError``.
MEMBERS_ROUNDS = 3

_T = TypeVar("_T")


@dataclass(frozen=True)
class ErasureAttempt:
    """The caller's own attempt on the fence, as recorded by ``take_attempt``.

    Accepted by decision: the erase records its attempt id before it deletes, and every graph
    delete re-checks that id under the fence lock. ``sealed=False`` means this attempt's seal found
    no node to seal, so no fence lists the op: with ``sealed=False`` a late already-gone cleanup or
    scrub can run after a replacement finished; it only removes text derived from ids erased for
    good, so it can do no harm.
    """

    op_id: str
    attempt_id: str
    sealed: bool = True
    # ``members`` (ADR 0028 decision 6): when set, the namespace delete and the turn purge delete only
    # if every node they would remove is on this list; None keeps today's guarded path. The memory
    # deletes and the scrub ignore it.
    members: NamespaceMembers | None = None


class ErasureUnsealedTargetError(RuntimeError):
    """The target exists but this attempt sealed nothing; an ordinary failure (a retry seals again).

    Distinct from ``ErasureAttemptLostError``: nothing was replaced, so the caller may simply seal
    and try again. Raised only for ``run_checked(..., require_listed=True)`` when ``sealed`` is
    False and no fence lists the op.
    """


class ErasureTargetMovedError(RuntimeError):
    """The target still exists but the delete matched nothing under the namespace it was read in.

    An ordinary failure: the erase stays unfinished, and a retry reads the namespace and seals again.
    """


#: Body of the guarded write: receives the transaction/repository the statement must run on.
Work = Callable[[FenceExecutor], _T]


def _decide(
    ours: list[str],
    lost: bool,
    sealed: bool,
    require_listed: bool,
) -> None:
    """Refuse the write unless the re-scanned fence entries prove this attempt still owns the op.

    ``ours`` are the listing fences that hold this attempt's entry, ``lost`` is True when some
    listing fence does not. Raises ``ErasureAttemptLostError`` (rules a/b) or
    ``ErasureUnsealedTargetError`` (rule c); returns None when the write may proceed (rule d).
    """
    if lost:
        # a. some fence lists the op under another (or no) attempt entry.
        raise ErasureAttemptLostError(
            "another fence lists the op without this attempt's entry"
        )
    if not ours:
        if sealed:
            # b. no fence lists the op and this attempt claims to have sealed.
            raise ErasureAttemptLostError("no fence lists the op for a sealed attempt")
        if require_listed:
            # c. no fence lists the op, sealed is False, and the caller needs a listed target.
            raise ErasureUnsealedTargetError(
                "the target exists but this attempt sealed no fence to delete under"
            )
    # d. otherwise run the work.


def _run_neo4j(store: FenceStore, attempt: ErasureAttempt, work: Work[_T], listing_extra: list[str],
               require_listed: bool) -> _T:
    """Read, lock and re-scan under one write transaction, then run ``work`` inside it.

    The lock is taken with ``_lock_fences`` (``lock_nonce`` only). A re-scan that lists a fence
    outside the locked set raises ``_Retry``: the transaction rolls back and the round starts
    again, at most ``MAX_ATTEMPTS`` rounds. The check and the delete commit together.
    """
    entry = attempt_entry(attempt.op_id, attempt.attempt_id)
    for _ in range(MAX_ATTEMPTS):
        try:
            return store.execute_write(lambda tx: _run_neo4j_round(
                tx, attempt, work, listing_extra, require_listed, entry
            ))
        except _Retry:
            continue
    raise ErasureAttemptContendedError(
        f"run_checked({attempt.op_id}) contended after {MAX_ATTEMPTS} rounds"
    )


def _run_neo4j_round(
    tx: FenceExecutor,
    attempt: ErasureAttempt,
    work: Work[_T],
    listing_extra: list[str],
    require_listed: bool,
    entry: str,
) -> _T:
    keys = set(_listing_keys(tx, attempt.op_id)) | set(listing_extra)
    _lock_fences(tx, sorted(keys), uuidlib.uuid4().hex)
    ours, lost = _scan_held(tx, attempt.op_id, entry)
    if not set(ours) <= keys:
        raise _Retry()
    _decide(ours, lost, attempt.sealed, require_listed)
    return work(tx)


def _run_falkor(
    store: FenceStore,
    attempt: ErasureAttempt,
    work: Work[_T],
    listing_extra: list[str],
    require_listed: bool,
) -> _T:
    """Hold the fences for the listing keys plus ``extra_keys``, re-scan under the hold, run ``work``.

    The hold is kept until ``work`` returns, so ``work`` must never take ``fence_locks`` again
    (the locks are not re-entrant). No check inside the statement is needed: the store has one
    owner process, its statements have no timeout and it runs writes one after another, so the
    hold alone serialises the re-check and every write it guards.
    """
    entry = attempt_entry(attempt.op_id, attempt.attempt_id)
    for _ in range(MAX_ATTEMPTS):
        keys = sorted(set(_listing_keys(store, attempt.op_id)) | set(listing_extra))
        with store.fence_locks.hold(keys):
            ours, lost = _scan_held(store, attempt.op_id, entry)
            if not set(ours) <= set(keys):
                continue
            _decide(ours, lost, attempt.sealed, require_listed)
            return work(store)
    raise ErasureAttemptContendedError(
        f"run_checked({attempt.op_id}) contended after {MAX_ATTEMPTS} rounds"
    )


def run_checked(
    store: FenceStore,
    attempt: ErasureAttempt,
    work: Work[_T],
    *,
    extra_keys: Iterable[str | None] = (),
    require_listed: bool = False,
) -> _T:
    """Run an erase write only if this attempt still owns its fence, checked under the locks.

    ``extra_keys`` are additional fences to lock/hold alongside the ones that list the op (for
    example the namespace a statement also writes). ``require_listed`` states whether the caller
    needs the op to be listed at all: it raises ``ErasureUnsealedTargetError`` when ``sealed`` is
    False and no fence lists the op. It checks the op, not that the target's own namespace is closed.

    On Neo4j the whole check runs inside ONE ``store.execute_write`` transaction, so a refusal rolls
    the transaction back and the graph is unchanged. On Falkor the check runs under the
    ``fence_locks`` hold, which is released on a failure inside ``work``. ``work`` is called with
    the transaction (Neo4j) or the store (Falkor) and must not take ``fence_locks`` itself.
    """
    listing_extra = [str(k) for k in extra_keys if k]
    if dialect_for(store).native:  # native is True for FalkorDB
        return _run_falkor(store, attempt, work, listing_extra, require_listed)
    return _run_neo4j(store, attempt, work, listing_extra, require_listed)


def run_checked_members(
    store: FenceStore,
    attempt: ErasureAttempt,
    work: Work[_T],
    *,
    extra_keys: Iterable[str | None] = (),
    require_listed: bool = False,
) -> _T:
    """``run_checked`` for a delete that must stay within ``attempt.members`` (ADR 0028 decision 6).

    ``work`` selects, checks (``check_rows``) and deletes under the statement's gate. When the gate
    finds a different doomed set it writes nothing and ``work`` raises ``MembersGateClosed``: on Neo4j
    the exception rolls the whole transaction back, then the whole ``run_checked`` starts again, so
    the next round re-reads and the check refuses anything unlisted. After ``MEMBERS_ROUNDS`` rounds
    the doomed set is still changing: ``ErasureMembersChangedError``, an ordinary failure.
    """
    for _ in range(MEMBERS_ROUNDS):
        try:
            return run_checked(
                store, attempt, work, extra_keys=extra_keys, require_listed=require_listed
            )
        except MembersGateClosed:
            continue
    raise ErasureMembersChangedError(
        f"the doomed set of {attempt.op_id} changed in {MEMBERS_ROUNDS} rounds in a row"
    )
