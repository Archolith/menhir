"""Live-owner claim lifecycle of the graph-operations saga journal.

Split out of ``graph_operations.py`` (file-size refactor): heartbeat renewal, the claim of an
abandoned PREPARED row before replay, and operator death attestation. ``GraphOperationsJournal``
composes this mixin; every method runs against the facade's ``self.db_path``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.operation_owner import _parse_iso

from menhir.infrastructure.graph_operations_graph_step import (
    InvalidGraphStepRecordError,
    encode_graph_step_record,
    lenient_text,
    merge_graph_step_record,
    parse_bounds,
    parse_graph_step_record,
    validate_graph_step_reasons,
)
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.graph_operations_namespace_block import refuse_memory_claim
from menhir.infrastructure.graph_operations_participants import _reopen_participants
from menhir.infrastructure.graph_operations_transitions import (
    OPERATOR_TOKEN_PREFIX,
    StaleTransitionError,
    _require_token,
)
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.clock import utc_now_iso as _utc_now_iso

ERASURE_RETRY_BASE_SECONDS = 60
ERASURE_RETRY_MAX_SECONDS = 3600
#: A stored retry time further ahead than this was written by a clock that was ahead. It is twice
#: the longest delay, so an ordinary clock difference between processes never voids a full delay.
_RETRY_TIME_PLAUSIBLE_SECONDS = 2 * ERASURE_RETRY_MAX_SECONDS


def erasure_retry_delay_seconds(failures: int) -> int:
    """Backoff before the next retry of an erase that has ended ``failures`` times (>= 1)."""
    # 60 * 2**6 already exceeds the cap, so bounding the exponent changes no result.
    exponent = min(max(int(failures) - 1, 0), 16)
    return min(ERASURE_RETRY_BASE_SECONDS * 2**exponent, ERASURE_RETRY_MAX_SECONDS)


#: Far above any real count; keeps count + 1 inside SQLite's integer range for a damaged value.
_MAX_READABLE_RETRY_COUNT = 1_000_000


def readable_retry_count(value: object) -> int:
    """The stored retry count as a non-negative int; anything unreadable counts as 0.

    NULL, text, a blob, infinity, NaN and a negative number are damage, not a reason to raise: a
    mark that raised here would leave the row unmarked and unretryable for good.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return min(value, _MAX_READABLE_RETRY_COUNT) if value >= 0 else 0
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")) or value < 0:
            return 0
        return min(int(value), _MAX_READABLE_RETRY_COUNT)
    return 0


def _retry_time_is_due(raw: object, now_dt: datetime) -> bool:
    """Whether a stored retry time allows a claim now.

    NULL or unreadable is due. So is a time later than now + ``_RETRY_TIME_PLAUSIBLE_SECONDS``: no
    schedule produces it, so the clock was ahead when the mark was written.
    """
    due_at = _parse_iso(raw)
    if due_at is None:
        return True
    if due_at > now_dt + timedelta(seconds=_RETRY_TIME_PLAUSIBLE_SECONDS):
        return True
    return due_at <= now_dt


def _read_retry_columns(conn, op_id: str) -> tuple[object, object, object]:
    """The ended token, retry count and next retry time of ``op_id``, as stored.

    Text that is not valid UTF-8 comes back as bytes, which every reader here treats as unreadable;
    the default text factory would raise with the stored text in the message.
    """
    with lenient_text(conn):
        row = conn.execute(
            "SELECT erasure_attempt_ended_token, erasure_retry_count, erasure_next_retry_at "
            "FROM graph_operations WHERE op_id = ?",
            (op_id,),
        ).fetchone()
    return (None, None, None) if row is None else (row[0], row[1], row[2])


def _read_reopen_columns(
    conn, op_id: str
) -> tuple[str | bytes | None, str | None, str | None]:
    """``request_json``, ``owner_token`` and ``resolved_by_token`` of a row being re-opened.

    Read leniently: the default text factory quotes undecodable bytes in its error. Bytes in a
    claim token are still refused, or they would be taken for a request or a claim token; an
    ``EXPLICIT_ERASURE`` row's undecodable ``request_json`` is returned as bytes, so the reopen
    can treat it as a damaged request. The caller's transaction is rolled back before the raise,
    which names the column and never its content.
    """
    columns = ("request_json", "owner_token", "resolved_by_token")
    with lenient_text(conn):
        row = conn.execute(
            "SELECT request_json, owner_token, resolved_by_token, operation_kind "
            "FROM graph_operations WHERE op_id = ?",
            (op_id,),
        ).fetchone()
    values = row[:3]
    for column, value in zip(columns, values):
        if isinstance(value, bytes) and not (
            column == "request_json" and row[3] == "EXPLICIT_ERASURE"
        ):
            conn.rollback()
            raise GraphOperationError(f"column '{column}' of graph_operations is not valid UTF-8")
    return values[0], values[1], values[2]


def _refuse_reused_erasure_token(conn, op_id: str, token: str, *owners: str | None) -> None:
    """Raise when ``token`` is one of ``owners`` or already holds a claims row for ``op_id``.

    ``owners`` are the owners the row itself names (current, or the one that quarantined it).

    A mark identifies an attempt only by its token. A token that came back would make an old mark
    valid again for its new attempt, so an erase never hands out one token twice. The caller owns
    the transaction and must roll it back before the raise reaches the caller (done here).
    """
    held = conn.execute(
        "SELECT 1 FROM graph_operation_claims WHERE op_id = ? AND claim_token = ?",
        (op_id, token),
    ).fetchone()
    if token in owners or held is not None:
        conn.rollback()
        raise GraphOperationError(
            f"claim token for {op_id!r} already held this operation; "
            "a retry claim needs a token that never did"
        )


class _GraphOperationsOwnershipMixin:
    """Ownership claims over PREPARED rows: renew, take over, attest death."""

    def record_graph_step_finished(
        self,
        op_id: str,
        *,
        owner_token: str,
        graph_deleted: int,
        bounds: Mapping[str, object],
        incomplete_reasons: "list[str] | tuple[str, ...]" = (),
        replace_invalid: bool = False,
    ) -> bool:
        """Durably record that this op's graph delete returned (PR #1591 review).

        One ``BEGIN IMMEDIATE`` transaction, bound to the owner (compare-and-set): only a row still
        PREPARED, still an ``EXPLICIT_ERASURE`` and still carrying the caller's ``owner_token`` is
        written. A writer that lost its claim (the row was quarantined, committed or taken over)
        must not stamp its observation onto whatever its new owner is doing, so a zero rowcount
        raises :class:`StaleTransitionError` -- the same idiom every other owner-bound journal write
        uses. A non-``EXPLICIT_ERASURE`` row changes nothing and returns False.

        The record is merged into any existing one: the first ``finished_at`` is kept,
        ``graph_deleted`` takes the max, and the reasons are unioned (sorted). ``bounds`` (the frozen
        purge boundary captured at seal time) are FROZEN too: an existing record's valid bounds are
        kept unchanged and never advanced. Reasons outside the closed set (``GRAPH_STEP_REASONS``),
        or bounds that are not ``{"ids": {...}, "sealed_epoch": int}``, are rejected with
        :class:`GraphOperationError` before any write, so the column can never hold free-form text
        (invariant F). Raises :class:`GraphOperationError` when the op does not exist.

        A damaged existing record is refused with :class:`InvalidGraphStepRecordError` and left as it
        is, unless ``replace_invalid`` says an operator accepted repeating the graph step.
        """
        try:
            reasons = validate_graph_step_reasons(incomplete_reasons)
        except ValueError as exc:
            raise GraphOperationError(str(exc)) from exc
        if parse_bounds(bounds) is None:
            raise GraphOperationError(f"invalid graph-step bounds {bounds!r}")
        token = _require_token(owner_token, method="record_graph_step_finished")
        self._ensure_ready()
        now = _utc_now_iso()
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            # A record that is not valid UTF-8 reads as damaged (refused unless replace_invalid),
            # not as a driver error that carries the bytes.
            with lenient_text(conn):
                row = conn.execute(
                    "SELECT operation_kind, erasure_graph_step FROM graph_operations "
                    "WHERE op_id = ?",
                    (op_id,),
                ).fetchone()
            if row is None:
                conn.rollback()
                raise GraphOperationError(f"no operation {op_id!r}")
            if row[0] != "EXPLICIT_ERASURE":
                conn.rollback()
                return False
            try:
                existing = parse_graph_step_record(row[1])
            except InvalidGraphStepRecordError:
                if not replace_invalid:
                    conn.rollback()
                    raise
                existing = None
            merged = merge_graph_step_record(
                existing,
                finished_at=now,
                graph_deleted=int(graph_deleted),
                reasons=reasons,
                bounds=bounds,
            )
            cursor = conn.execute(
                "UPDATE graph_operations SET erasure_graph_step = ?, updated_at = ? "
                "WHERE op_id = ? AND operation_kind = 'EXPLICIT_ERASURE' "
                "  AND state = 'PREPARED' AND owner_token = ?",
                (encode_graph_step_record(merged), now, op_id, token),
            )
            if cursor.rowcount == 0:
                conn.rollback()
                raise StaleTransitionError(
                    f"graph step record for {op_id!r} did not match this owner's PREPARED claim"
                )
            conn.commit()
            return True

    def renew_owner_heartbeat(
        self,
        op_id: str,
        *,
        seconds: int = oo.DEFAULT_LEASE_SECONDS,
        owner_token: str | None = None,
    ) -> bool:
        """Extend this process's claim on a PREPARED operation. Returns whether it still holds it.

        A single conditional UPDATE, so the check and the extension cannot interleave: it renews
        only if the row is still PREPARED AND still carries this process's token. The boolean is
        the point -- long-running saga code must be able to discover that it LOST its claim (the
        row was quarantined, committed, or taken over) and stop before its next side effect,
        rather than carrying on believing it owns work someone else may now be replaying.

        A token that marked its attempt ended (``erasure_attempt_ended_token`` equal to it) does
        not renew: it returns False, so the heartbeat latches ``lost`` and ``owned_mutation``
        (which renews once at entry) refuses that token.
        """
        self._ensure_ready()
        now = _utc_now_iso()
        token = owner_token or oo.process_owner_token()
        with connect_telemetry_db(self.db_path) as conn:
            cursor = conn.execute(
                "UPDATE graph_operations "
                "SET owner_heartbeat_at = ?, owner_lease_expires_at = ?, "
                # A renewal is the owner proving it is alive, which DISPROVES any attestation of its
                # death. Leaving one in place would let it reactivate the moment this fresh lease
                # later expired.
                "    owner_death_attested_by = NULL, owner_death_attested_at = NULL, "
                "    owner_death_attested_for_token = NULL "
                "WHERE op_id = ? AND state = 'PREPARED' AND owner_token = ? "
                # An owner that marked its attempt ended has stated it will write no more under
                # this token, so it may not renew: the heartbeat then reports the claim lost and
                # an owned_mutation entry check (which renews first) refuses it.
                "  AND (erasure_attempt_ended_token IS NULL OR erasure_attempt_ended_token != ?)",
                (now, oo.lease_expiry_iso(seconds=seconds), op_id, token, token),
            )
            conn.commit()
            return cursor.rowcount == 1

    def claim_abandoned_operation(
        self,
        op_id: str,
        *,
        owner_token: str | None = None,
        seconds: int | None = None,
        check_writes_allowed: bool = False,
        namespace_keys: Iterable[str] | None = None,
    ) -> bool:
        """Take ownership of an ABANDONED PREPARED row before replaying it (CF-20c).

        A memory erase covered by an unfinished namespace erase raises
        :class:`NamespaceEraseUnfinishedError` and nothing is claimed; ``namespace_keys`` is used
        for a row that stored none.

        ``seconds`` defaults to the TTL derived from the row's OWN operation_kind, read inside the
        same transaction as the claim.

        Returns True only if this call is the one that took it. The whole point is that the
        transfer happens BEFORE any graph side effect: without it, two reconcilers can both read a
        row as abandoned, both begin mutating, and only discover the conflict at the journal
        transition -- by which time both have already touched the graph.

        One conditional UPDATE under BEGIN IMMEDIATE, so the liveness test and the transfer cannot
        interleave. The WHERE clause is the guard, and each conjunct is load-bearing:

        * ``state = 'PREPARED'`` -- a row that reached a terminal state is finished, not recoverable.
        * ``owner_token IS NOT NULL`` -- an ownerless row is OWNER_UNKNOWN, never ABANDONED. During
          a mixed-version rollout an older binary with no ownership support may still be executing
          it, so claiming it is exactly the double-apply this design exists to prevent.
        * ``owner_lease_expires_at <= now`` -- a live heartbeat is a hard veto. Comparison is done
          in SQL against the stored ISO string so the read and the write are one statement; ISO-8601
          UTC strings from ``_utc_now_iso`` sort lexicographically in timestamp order, which is what
          makes that valid.

        Those conjuncts are NECESSARY but not SUFFICIENT. Expiry alone is a staleness signal, never
        a death certificate, so the same :func:`classify_ownership` rule the observer applies is
        re-evaluated inside this transaction and must return ABANDONED before the UPDATE runs.

        A row this process already owns is NOT claimable through here: it is not abandoned, and a
        reconciler that finds its own live claim should be verifying its own state machine rather
        than re-taking a lease it never lost.

        For an ``EXPLICIT_ERASURE`` row, after the checks above pass, a token that is the current
        owner or already has a ``graph_operation_claims`` row for this op raises
        :class:`GraphOperationError` and nothing is written (a returning token would revive an old
        mark). A successful takeover also records the outgoing owner as ``recorded_owner`` and
        raises ``erasure_retry_count`` by one when the outgoing owner did not mark its attempt
        ended (a crashed attempt, counted once here); a marked attempt was counted by its mark. The
        row's ``erasure_next_retry_at`` is ignored here (a restart may retry before the delay).

        ``check_writes_allowed`` raises :class:`SagaWritesPausedError` inside the claim's
        transaction while recovery holds the gate. The startup dispatcher claims while holding that
        gate itself, so it leaves this off.
        """
        self._ensure_ready()
        token = owner_token or oo.process_owner_token()
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if check_writes_allowed:
                self._assert_saga_writes_allowed(conn)
            now = _utc_now_iso()  # after the lock: waiting for it must not make the time stale
            # Derive the new expiry from the ROW's own kind, inside the same transaction that reads
            # it. A claimant that stamped the single-statement default onto a two-statement
            # operation would hand itself a claim shorter than the work it is about to do.
            kind_row = conn.execute(
                "SELECT operation_kind FROM graph_operations WHERE op_id = ?", (op_id,)
            ).fetchone()
            is_erase = bool(kind_row) and kind_row[0] == "EXPLICIT_ERASURE"
            claim_seconds = (
                seconds if seconds is not None
                else oo.lease_seconds_for_kind(kind_row[0] if kind_row else "")
            )
            # Enforce the SAME rule classification applies, inside the same transaction. Claiming
            # on expiry alone would route straight past the death-evidence requirement and
            # reintroduce exactly the unproven premise it exists to remove.
            row = conn.execute(
                "SELECT owner_token, owner_lease_expires_at, owner_death_attested_by, state, "
                "owner_death_attested_for_token "
                "FROM graph_operations WHERE op_id = ?",
                (op_id,),
            ).fetchone()
            if row is None or row[3] != "PREPARED":
                conn.commit()
                return False
            # Process-level, not token-level: with per-claim tokens (#404 F-3) a row this process
            # still claims carries a token that differs from the one being minted now.
            if oo.same_process(row[0], process_token=token):
                conn.commit()
                return False
            candidate = {
                "owner_token": row[0],
                "owner_lease_expires_at": row[1],
                "owner_death_attested_by": row[2],
                "owner_death_attested_for_token": row[4],
            }
            if oo.classify_ownership(candidate) != oo.ABANDONED:
                conn.commit()
                return False

            if is_erase:
                refuse_memory_claim(conn, op_id, namespace_keys)
            outgoing = row[0]
            count_sql = ""
            count_params: tuple[int, ...] = ()
            if is_erase:
                _refuse_reused_erasure_token(conn, op_id, token, outgoing)
                ended_token, stored_count, _ = _read_retry_columns(conn, op_id)
                if ended_token != outgoing:
                    # The outgoing attempt ended without marking itself, so nobody counted it yet.
                    # A marked one was counted by its mark: counting again would double it.
                    count_sql = ", erasure_retry_count = ?"
                    count_params = (readable_retry_count(stored_count) + 1,)

            cursor = conn.execute(
                "UPDATE graph_operations "
                "SET owner_token = ?, owner_heartbeat_at = ?, owner_lease_expires_at = ?, "
                "    updated_at = ?, "
                # The attestation dies with the owner it named. Carrying it across a transfer would
                # make it evidence about the CLAIMANT: once this new lease later went stale, the
                # stale attestation would declare a possibly-live reconciler ABANDONED and invite a
                # third process to replay underneath it -- the exact false-death path Option 3
                # exists to remove.
                "    owner_death_attested_by = NULL, owner_death_attested_at = NULL, "
                "    owner_death_attested_for_token = NULL, "
                "    erasure_attempt_ended_token = NULL, erasure_next_retry_at = NULL"
                + count_sql
                + " WHERE op_id = ? "
                "  AND state = 'PREPARED' "
                "  AND owner_token IS NOT NULL "
                "  AND owner_token != ? "
                "  AND owner_lease_expires_at IS NOT NULL "
                "  AND owner_lease_expires_at <= ?",
                (
                    token, now, oo.lease_expiry_iso(seconds=claim_seconds), now,
                    *count_params, op_id, token, now,
                ),
            )
            if cursor.rowcount == 1:
                if is_erase and outgoing:
                    # An owner from before the claims table existed has no row there; record it so
                    # the reuse check sees it.
                    conn.execute(
                        "INSERT OR IGNORE INTO graph_operation_claims "
                        "(op_id, claim_token, claim_kind, claimed_at) "
                        "VALUES (?, ?, 'recorded_owner', ?)",
                        (op_id, outgoing, now),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO graph_operation_claims "
                    "(op_id, claim_token, claim_kind, claimed_at) VALUES (?, ?, 'takeover', ?)",
                    (op_id, token, now),
                )
            conn.commit()
            return cursor.rowcount == 1

    def record_erasure_attempt_ended(
        self, op_id: str, *, owner_token: str, count_failure: bool = True
    ) -> bool:
        """Record that the owner's attempt at this erase is over (ADR 0028 decision 6).

        Call it only after the attempt's last graph call; the caller must not write to the graph
        under this token afterwards. A graph call that timed out at the client may still run on the
        server: this mark does not stop it. The fence's attempt id is what stops such a late call;
        do not rely on the mark for it. The mark does not refuse the token's journal writes either
        (commit, quarantine, record), and an ``owned_mutation`` already open notices only at its
        next heartbeat, so mark after leaving it. After the mark the token can no longer renew its lease
        (``renew_owner_heartbeat`` returns False), so a running heartbeat reports the claim lost
        and an ``owned_mutation`` entry check refuses the token. Under one ``BEGIN IMMEDIATE`` it marks a PREPARED
        ``EXPLICIT_ERASURE`` row still carrying ``owner_token``: the ended token is set to that
        owner, the retry count rises by one and the next retry time is set from the backoff
        schedule. A second mark by the same owner changes nothing and returns True, so one ended
        attempt counts once. A missing row, another state or kind, or another owner changes
        nothing and returns False. ``last_error``, ``attempt_count``, the lease and the death
        attestation are not touched. An unreadable stored count (text, blob, infinity, negative)
        counts as 0 and the stored count is the same Python value the delay is computed from. A
        blank token raises (no process-token fallback).

        ``count_failure=False`` (a failed re-send) marks the row without touching the stored count,
        and sets the next retry time from that unchanged count.
        """
        token = _require_token(owner_token, method="record_erasure_attempt_ended")
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = _utc_now_iso()  # after the lock, so the delay starts when the mark is written
            row = conn.execute(
                "SELECT state, operation_kind, owner_token FROM graph_operations WHERE op_id = ?",
                (op_id,),
            ).fetchone()
            if (
                row is None
                or row[0] != "PREPARED"
                or row[1] != "EXPLICIT_ERASURE"
                or row[2] != token
            ):
                conn.rollback()
                return False
            ended_token, stored_count, _ = _read_retry_columns(conn, op_id)
            if ended_token == token:
                conn.rollback()
                return True
            new_count = readable_retry_count(stored_count) + int(count_failure)
            now_dt = _parse_iso(now)
            next_retry = (
                now_dt + timedelta(seconds=erasure_retry_delay_seconds(new_count))
            ).isoformat()
            cursor = conn.execute(
                "UPDATE graph_operations "
                "SET erasure_attempt_ended_token = ?, "
                "    erasure_retry_count = CASE WHEN ? THEN ? ELSE erasure_retry_count END, "
                "    erasure_next_retry_at = ?, updated_at = ? "
                "WHERE op_id = ? AND state = 'PREPARED' "
                "  AND operation_kind = 'EXPLICIT_ERASURE' AND owner_token = ? "
                # Second guard beside BEGIN IMMEDIATE: a mark that lost the race writes nothing,
                # so one ended attempt is never counted or rescheduled twice.
                "  AND (erasure_attempt_ended_token IS NULL OR erasure_attempt_ended_token != ?)",
                (token, int(count_failure), new_count, next_retry, now, op_id, token, token),
            )
            conn.commit()
            return cursor.rowcount == 1

    def claim_ended_erasure(
        self,
        op_id: str,
        *,
        owner_token: str,
        ignore_delay: bool = False,
        namespace_keys: Iterable[str] | None = None,
    ) -> bool:
        """Take a PREPARED erase whose owner reported that its attempt ended (ADR 0028 decision 6).

        The mark is the owner's own statement that the attempt is over, so no liveness inference
        is needed: this works the same when this process owns the row, and a fresh lease does not
        block it. Elapsed time, an expired lease or a due retry time never let a claim in without
        the mark.

        Under one ``BEGIN IMMEDIATE`` it refuses (False, nothing changed) unless the row is a
        PREPARED ``EXPLICIT_ERASURE`` with an owner, whose ended token equals that current owner
        (a mark about one owner is never evidence about another) and whose retry time is due (NULL
        or unreadable counts as due, and so does a time later than now plus twice
        ``ERASURE_RETRY_MAX_SECONDS``, which is a clock that was ahead). Those checks run first,
        so an unmarked or not-yet-due row returns False even for a reused token; a caller cannot
        use the exception to detect reuse. Only when they pass does it raise
        :class:`GraphOperationError` if ``owner_token`` is the current owner or already holds a
        ``graph_operation_claims`` row for this op: a repeated token would make an old mark valid
        again for its new attempt. The single UPDATE is conditioned on both tokens read, installs
        the new owner and a fresh lease, clears the mark, the retry time and the death
        attestation, keeps the retry count, records the outgoing owner as a ``recorded_owner``
        claim (``INSERT OR IGNORE``, so an owner from before the claims table counts as held) and
        records a ``retry`` claim.

        A memory erase covered by an unfinished namespace erase raises
        :class:`NamespaceEraseUnfinishedError`, as in :meth:`claim_abandoned_operation`.

        ``ignore_delay`` (a caller sending the same erase again) skips only the due-time check.
        While recovery holds the gate it raises :class:`SagaWritesPausedError`, checked inside the
        claim's transaction, and claims nothing.
        """
        token = _require_token(owner_token, method="claim_ended_erasure")
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._assert_saga_writes_allowed(conn)
            # After the lock: a mark committed while this call waited would otherwise look further
            # ahead than it is.
            now = _utc_now_iso()
            row = conn.execute(
                "SELECT state, operation_kind, owner_token FROM graph_operations WHERE op_id = ?",
                (op_id,),
            ).fetchone()
            ended_token, _, next_retry_at = _read_retry_columns(conn, op_id)
            if (
                row is None
                or row[0] != "PREPARED"
                or row[1] != "EXPLICIT_ERASURE"
                or row[2] is None
                or ended_token != row[2]
            ):
                conn.rollback()
                return False
            if not ignore_delay and not _retry_time_is_due(next_retry_at, _parse_iso(now)):
                conn.rollback()
                return False
            refuse_memory_claim(conn, op_id, namespace_keys)
            _refuse_reused_erasure_token(conn, op_id, token, row[2])
            cursor = conn.execute(
                "UPDATE graph_operations "
                "SET owner_token = ?, owner_heartbeat_at = ?, owner_lease_expires_at = ?, "
                "    updated_at = ?, erasure_attempt_ended_token = NULL, "
                "    erasure_next_retry_at = NULL, "
                "    owner_death_attested_by = NULL, owner_death_attested_at = NULL, "
                "    owner_death_attested_for_token = NULL "
                "WHERE op_id = ? AND state = 'PREPARED' "
                "  AND owner_token = ? AND erasure_attempt_ended_token = ?",
                (
                    token,
                    now,
                    oo.lease_expiry_iso(seconds=oo.lease_seconds_for_kind("EXPLICIT_ERASURE")),
                    now,
                    op_id,
                    row[2],
                    row[2],
                ),
            )
            if cursor.rowcount == 1:
                # The outgoing owner may predate the claims table: record it so a later claim
                # with its token is refused as "already held".
                conn.execute(
                    "INSERT OR IGNORE INTO graph_operation_claims "
                    "(op_id, claim_token, claim_kind, claimed_at) "
                    "VALUES (?, ?, 'recorded_owner', ?)",
                    (op_id, row[2], now),
                )
                conn.execute(
                    "INSERT INTO graph_operation_claims "
                    "(op_id, claim_token, claim_kind, claimed_at) VALUES (?, ?, 'retry', ?)",
                    (op_id, token, now),
                )
            conn.commit()
            return cursor.rowcount == 1

    def reopen_quarantined_erasure(
        self,
        op_id: str,
        *,
        owner_token: str,
        operator: str,
    ) -> bool:
        """Re-open a quarantined EXPLICIT_ERASURE so an operator can finish it (one atomic claim).

        A quarantined erasure (NEEDS_REVIEW) has already purged part of its subject, so it may not be
        cleared to a terminal state -- the ordinary operator escape refuses FAILED for an erasure and
        PREPARED for everything else (#406 F-7). The only way to finish it is to run the same recovery
        a live startup replay runs, and that needs the row PREPARED and owned. This method performs
        exactly that transition.

        Everything happens under one ``BEGIN IMMEDIATE``:

        * only a NEEDS_REVIEW ``EXPLICIT_ERASURE`` row is touched; any other state or kind changes
          nothing and returns False;
        * ``owner_token`` and ``operator`` must be non-empty AFTER ``strip()``. Unlike the other
          methods in this module there is deliberately no ``owner_token or process_token()`` fallback:
          a blank token is a caller bug that would silently hand the row the process token, so it
          raises instead. The operator name is required for the same reason ``attest_owner_death``
          requires ``attested_by`` -- an unattributed re-open is unauditable;
        * if another op holds ANY participant lock of this row the re-open is refused and nothing
          changes; missing locks for this row's own participants are inserted. A damaged memory
          request takes them from its NODE_UUID subjects plus the locks it already holds; a damaged
          namespace row takes none;
        * the row is set to PREPARED with ``owner_token``, a fresh heartbeat, a lease derived from its
          own ``operation_kind`` (``oo.lease_seconds_for_kind``), ``updated_at``, ``resolved_by_token``
          cleared, and the three death-attestation columns cleared -- the attestation named the writer
          that quarantined it, and carrying it across would be evidence about the new claimant;
        * the retry mark, next retry time and retry count are cleared: an operator reopening
          starts the count again;
        * the claim is recorded in ``graph_operation_claims`` with ``claim_kind = 'operator:<name>'``
          so a later transition that retires the live claim still names the person;
        * a token that is the row's current owner, the token that quarantined it
          (``resolved_by_token``; quarantine clears the owner) or already has a claims row for this op
          raises
          :class:`GraphOperationError` (after the state, kind and participant-lock checks, which
          return False first); nothing is written and lock rows inserted so far are rolled back;
        * the token that quarantined the row is recorded as a ``recorded_owner`` claim, because
          ``resolved_by_token`` is cleared here and an owner from before the claims table has no row.

        The claim is written in the SAME statement/transaction that sets PREPARED, so the row is
        never observable as PREPARED without an owner (#406 F-7). This does NOT relax
        ``clear_needs_review``: it is a separate, erasure-only path.
        """
        token = owner_token if isinstance(owner_token, str) else ""
        if not token.strip():
            raise GraphOperationError(
                "reopen_quarantined_erasure requires an owner_token: the re-opened row must carry a "
                "claim (#406 F-7)"
            )
        name = str(operator or "").strip()
        if not name:
            raise GraphOperationError(
                "reopen_quarantined_erasure requires the operator's name: a re-open must be "
                "attributed"
            )
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = _utc_now_iso()
            row = conn.execute(
                "SELECT state, operation_kind, target_key, target_uuid FROM graph_operations "
                "WHERE op_id = ?",
                (op_id,),
            ).fetchone()
            if row is None or row[0] != "NEEDS_REVIEW" or row[1] != "EXPLICIT_ERASURE":
                conn.commit()
                return False
            kind = str(row[1])
            request_json, held_token, resolved_by = _read_reopen_columns(conn, op_id)
            participants = _reopen_participants(
                conn, op_id, kind, request_json, row[2], row[3]
            )
            # Re-take every participant lock this row owns, identical in effect to
            # _refence_and_quarantine: refuse if another op now holds one, insert any missing.
            for entity_uuid in participants:
                holder = conn.execute(
                    "SELECT op_id FROM graph_operation_locks WHERE entity_uuid = ?",
                    (entity_uuid,),
                ).fetchone()
                if holder is not None and holder[0] != op_id:
                    # Roll back so lock rows inserted for earlier participants are not kept.
                    conn.rollback()
                    return False
                if holder is None:
                    conn.execute(
                        "INSERT INTO graph_operation_locks "
                        "(entity_uuid, op_id, operation_kind, created_at) VALUES (?, ?, ?, ?)",
                        (entity_uuid, op_id, kind, now),
                    )
            _refuse_reused_erasure_token(conn, op_id, token, held_token, resolved_by)
            claim_seconds = oo.lease_seconds_for_kind(kind)
            cursor = conn.execute(
                "UPDATE graph_operations "
                "SET state = 'PREPARED', owner_token = ?, owner_heartbeat_at = ?, "
                "    owner_lease_expires_at = ?, updated_at = ?, resolved_by_token = NULL, "
                "    owner_death_attested_by = NULL, owner_death_attested_at = NULL, "
                "    owner_death_attested_for_token = NULL, "
                "    erasure_attempt_ended_token = NULL, erasure_next_retry_at = NULL, "
                "    erasure_retry_count = NULL "
                "WHERE op_id = ? AND state = 'NEEDS_REVIEW'",
                (
                    token,
                    now,
                    oo.lease_expiry_iso(seconds=claim_seconds),
                    now,
                    op_id,
                ),
            )
            if cursor.rowcount == 1:
                if resolved_by:
                    conn.execute(
                        "INSERT OR IGNORE INTO graph_operation_claims "
                        "(op_id, claim_token, claim_kind, claimed_at) "
                        "VALUES (?, ?, 'recorded_owner', ?)",
                        (op_id, resolved_by, now),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO graph_operation_claims "
                    "(op_id, claim_token, claim_kind, claimed_at) VALUES (?, ?, ?, ?)",
                    (op_id, token, f"{OPERATOR_TOKEN_PREFIX}{name}", now),
                )
            conn.commit()
            return cursor.rowcount == 1

    def attest_owner_death(
        self, op_id: str, *, attested_by: str, expected_owner_token: str | None = None
    ) -> bool:
        """Record independent operator evidence that a PREPARED row's writer is gone.

        The sanctioned path for the case automation cannot decide: an owner on another host, or one
        whose PID has been recycled, where this process can never prove death by inspection. It is
        deliberately a human act with a name attached -- the alternative is inferring death from a
        clock, which is the premise this design removed.

        An attestation is a safety OVERRIDE for evidence automation cannot gather -- it is not a
        faster clock, and each WHERE conjunct keeps it from becoming one:

        * ``state = 'PREPARED'`` -- a terminal operation has no writer to attest about.
        * ``owner_token IS NOT NULL`` -- an ownerless row names no writer, so there is nobody to
          attest the death OF. Those rows stay OWNER_UNKNOWN and need direct repair.
        * ``owner_lease_expires_at IS NOT NULL AND <= now`` -- the claim must ALREADY be stale.
          Attesting against a live heartbeat would let a mistaken operator authorise a replay
          underneath a writer that renewed its lease seconds ago. :func:`classify_ownership`
          independently refuses to read an attestation on a fresh lease, so this is the durable
          half of a check enforced on both the write and the read side.

        Both the name and the instant are stored, because an override that cannot be audited after
        the fact is indistinguishable from the clock-based inference this replaced.

        ``expected_owner_token`` is the token the operator inspected. When given, the attestation
        applies only if the row still carries it, so an ownership transfer between inspection and
        attestation cannot redirect it at the new owner.
        """
        if not str(attested_by or "").strip():
            raise GraphOperationError("attested_by is required: attestation must name a person")
        self._ensure_ready()
        now = _utc_now_iso()
        sql = (
            "UPDATE graph_operations "
            "SET owner_death_attested_by = ?, owner_death_attested_at = ?, updated_at = ?, "
            # Bind the attestation to the EXACT token it is about. An operator attests that one
            # named process is dead, never that "whoever holds this row" is dead.
            "    owner_death_attested_for_token = owner_token "
            "WHERE op_id = ? "
            "  AND state = 'PREPARED' "
            "  AND owner_token IS NOT NULL "
            "  AND owner_lease_expires_at IS NOT NULL "
            "  AND owner_lease_expires_at <= ?"
        )
        params: list[object] = [str(attested_by).strip(), now, now, op_id, now]
        if expected_owner_token is not None:
            sql += " AND owner_token = ?"
            params.append(expected_owner_token)
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(sql, params)
            conn.commit()
            return cursor.rowcount == 1

    def held_lock_uuids(self, op_id: str) -> set[str]:
        """The participant uuids ``op_id`` currently holds a lock on. Read-only.

        Read leniently, so an undecodable stored uuid is dropped rather than raising, and so is an
        empty one, which names no participant.
        """
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            with lenient_text(conn):
                rows = conn.execute(
                    "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ?",
                    (op_id,),
                ).fetchall()
        return {value for (value,) in rows if isinstance(value, str) and value}
