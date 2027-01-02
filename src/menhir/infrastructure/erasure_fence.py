"""Erasure fence primitives shared by the erase seal and the publish fence.

Plan: menhir-erasure-rebuild-plan-v2 sections 2.1-2.2; P4 design note. Every writer that must see an erase
uses these exact expressions, so the namespace key and the marker predicate cannot drift apart.
"""

from __future__ import annotations

import logging
import re
import uuid as uuidlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from menhir.domain.candidate_write import approval_turn_id
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, CypherDialect, dialect_for
from menhir.infrastructure.erasure_fence_cypher import (  # noqa: F401  (re-exported)
    ERASURE_MARKER_LABEL,
    FENCE_LABEL,
    fence_idle_cypher,
    fence_idle_match_cypher,
    fence_key_cypher,
    marker_absent_cypher,
    marker_absent_for_param_cypher,
    marker_native_match_cypher,
    turn_marker_absent_cypher,
)
from menhir.infrastructure.erasure_fence_loop_guard import (  # noqa: F401  (re-exported)
    FENCE_LOCK_ON_EVENT_LOOP,
    warn_if_on_event_loop,
)
from menhir.infrastructure.erasure_fence_attempts import (  # noqa: F401  (re-exports)
    MAX_ATTEMPTS,
    ErasureAttemptContendedError,
    ErasureAttemptLostError,
    FenceExecutor,
    FenceStore,
    OwnsFn,
    ReleaseResult,
    _Retry,
    _check_owns,
    _entry_prefix,
    _listing_keys,
    _read_epochs,
    _require_attempt,
    _take_locked,
    _target_and_listing_keys,
    attempt_entry,
    release_attempt,
    take_attempt,
    take_attempt_for_memory_replay,
    take_attempt_for_namespace_replay,
)
from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt, run_checked
from menhir.infrastructure.erasure_receipts import Store
from menhir.infrastructure import erased_key_records
from menhir.infrastructure.episode_failure_text import clear_error_text
from menhir.infrastructure.falkor_instant import decode_instant

if TYPE_CHECKING:
    from menhir.infrastructure.graph_operations import GraphOperationsJournal


@dataclass(frozen=True, slots=True)
class ErasureFenceRepository:
    """The erasure coordinator's graph operations, bound to its configured backend."""

    _store: Any

    def seal_memory(
        self,
        op_id: str,
        targets: list[str],
        *,
        caller_namespace: str | None,
        attempt_id: str | None = None,
        owns: OwnsFn | None = None,
    ) -> SealResult:
        return seal_memory(
            self._store,
            op_id,
            targets,
            caller_namespace=caller_namespace,
            attempt_id=attempt_id,
            owns=owns,
        )

    def seal_namespace(
        self,
        op_id: str,
        namespace: str,
        *,
        attempt_id: str | None = None,
        owns: OwnsFn | None = None,
    ) -> SealResult:
        return seal_namespace(self._store, op_id, namespace, attempt_id=attempt_id, owns=owns)

    def release(self, op_id: str) -> list[str]:
        return release_memory(self._store, op_id)

    def bump_epochs(self, namespace_keys: set[str]) -> dict[str, int]:
        return bump_epochs(self._store, namespace_keys)

    def release_attempt(self, op_id: str, attempt_id: str) -> ReleaseResult:
        return release_attempt(self._store, op_id, attempt_id)

    def take_attempt_for_memory_replay(
        self, op_id: str, attempt_id: str, owns: OwnsFn
    ) -> int:
        return take_attempt_for_memory_replay(self._store, op_id, attempt_id, owns)

    def take_attempt_for_namespace_replay(
        self, op_id: str, attempt_id: str, owns: OwnsFn
    ) -> int:
        return take_attempt_for_namespace_replay(self._store, op_id, attempt_id, owns)

    def read_purge_receipt(self, op_id: str) -> tuple[set[str], set[str]]:
        from menhir.infrastructure.erasure_receipts import read_receipt
        return read_receipt(self._store, op_id)

    def clear_purge_receipt(self, op_id: str) -> None:
        from menhir.infrastructure.erasure_receipts import clear_receipt
        clear_receipt(self._store, op_id)

    def lists_op(self, op_id: str) -> bool:
        """True when some fence still lists ``op_id``, under any attempt or none."""
        return bool(_listing_keys(self._store, op_id))

    def read_purge_receipt_nodes(self, op_id: str) -> list[tuple[str, list[str], list[str], int]]:
        from menhir.infrastructure.erasure_receipts import read_receipt_nodes
        return read_receipt_nodes(self._store, op_id)

    def clear_purge_receipt_nodes(
        self, attempt: ErasureAttempt, nodes: list[tuple[str, list[str], list[str], int]]
    ) -> None:
        """Clear the receipts read, only while ``attempt`` still owns the op's fence."""
        from menhir.infrastructure.erasure_receipts import clear_receipt

        warn_if_on_event_loop("clear_purge_receipt_nodes")
        run_checked(
            self._store, attempt, lambda tx: clear_receipt(tx, attempt.op_id, nodes)
        )

    def release_orphans(self, journal: GraphOperationsJournal) -> list[str]:
        return release_orphaned_erasing_ops(self._store, journal)

    def current_epoch(self, namespace_key: str) -> int:
        from menhir.infrastructure.publish_fence import read_gate_fence

        return read_gate_fence(self._store, namespace_key).epoch

    def _sealed_markers(self, op_id: str) -> list[Any]:
        return list(
            self._store.execute(
                f"MATCH (m:{ERASURE_MARKER_LABEL} {{op_id: $op_id}}) "
                "RETURN DISTINCT m.subject_uuid AS uuid, m.namespace_key AS key, "
                "m.unfenced_inflight AS unfenced",
                params={"op_id": op_id},
            )
        )

    def sealed_closure_uuids(self, op_id: str) -> set[str]:
        return {str(row["uuid"]) for row in self._sealed_markers(op_id) if row.get("uuid")}

    def sealed_namespace_keys(self, op_id: str) -> set[str]:
        return {str(row["key"]) for row in self._sealed_markers(op_id) if row.get("key")}

    def sealed_unfenced_inflight(self, op_id: str) -> bool:
        """Whether the seal that wrote this op's markers saw unfenced work in flight."""
        return any(row.get("unfenced") is True for row in self._sealed_markers(op_id))

    def rederive_flagged_uuids(self, erased: set[str]) -> set[str]:
        if not erased:
            return set()
        prefix = "(u + $sep)"
        rows = self._store.execute(
            "UNWIND $uuids AS u MATCH (rr:DerivedRederiveRepair) "
            f"WHERE rr.repair_key STARTS WITH {prefix} RETURN DISTINCT rr.item_uuid AS uuid",
            params={"uuids": sorted(erased), "sep": "\x1f"},
        )
        return {str(row["uuid"]) for row in rows if row.get("uuid")} - erased

    def episodes_outside(self, uuids: set[str], keys: set[str]) -> set[str]:
        """Which of these episodes exist in a namespace other than *keys*."""
        ids = sorted(uuids)
        found: set[str] = set()
        for start in range(0, len(ids), 500):
            rows = self._store.execute(
                _FOREIGN_CYPHER, params={"ids": ids[start : start + 500], "keys": sorted(keys)}
            )
            found.update(str(row["uuid"]) for row in rows)
        return found

    def clear_error_text(self, keys: set[str], reduce: Callable[[str], str]) -> int:
        """Reduce the errors stored on the messages of *keys*, whose epochs were raised (#895)."""
        return clear_error_text(self._store, keys, reduce)

    def record_namespace_keys(
        self, attempt: ErasureAttempt, group_id: str, namespace: str | None
    ) -> int:
        """Record the retry keys a namespace erase is about to delete."""
        return erased_key_records.record_namespace_keys(self._store, attempt, group_id, namespace)

    def record_memory_keys(
        self, attempt: ErasureAttempt, uuids: list[str], caller_namespace: str | None
    ) -> int:
        """Record the retry keys a memory erase of ``uuids`` is about to delete."""
        return erased_key_records.record_memory_keys(
            self._store, attempt, uuids, caller_namespace
        )


def _is_falkor(neo4j: Any) -> bool:
    """True for the FalkorDBLite repository (#1220: via cypher_dialect, not an import of ``falkor``,
    which sits in an import cycle with the shared repositories)."""
    return dialect_for(neo4j).native


def _decode_falkor_instant(value: Any) -> datetime:
    return decode_instant(value)


logger = logging.getLogger(__name__)

#: A statement that writes a fence node, which takes its write lock: a MERGE on the label, or a
#: SET of a fence property in a statement that names the label. Reads take no lock and don't match.
_FENCE_MERGE_RE = re.compile(r"MERGE\s*\(\s*\w*\s*:\s*" + FENCE_LABEL + r"\b", re.IGNORECASE)
_FENCE_SET_RE = re.compile(
    r"\bSET\b[^;]*?\b\w+\.(?:lock_nonce|erasure_epoch|erasing_ops|erasing_attempts|generation|locked_at|publish_seq)\s*=(?!=)"
    r"|\bSET\s+\w+\s*\+=|\b(?:REMOVE|DELETE)\s+\w+",
    re.DOTALL | re.IGNORECASE,
)


def is_fence_lock_query(query: Any) -> bool:
    """True when ``query`` (a Cypher string) writes an ``EvidenceNamespaceFence`` node."""
    text = query if isinstance(query, str) else str(getattr(query, "text", query) or "")
    if FENCE_LABEL not in text:
        return False
    return bool(_FENCE_MERGE_RE.search(text) or _FENCE_SET_RE.search(text))


def guard_fence_lock_query(query: Any) -> None:
    """Run the on-loop guard for a sync statement that takes a fence lock (#602).

    Called from the sync Neo4j wrapper, which every sync fence writer goes through, so a writer
    missing its own ``warn_if_on_event_loop`` is still caught at run time.
    """
    if is_fence_lock_query(query):
        warn_if_on_event_loop("neo4j_execute_fence_lock")


#: Lock idiom for one fence key ``$<param>``; the SET takes the node write lock.
def fence_lock_cypher(
    key_expr: str,
    *,
    var: str = "f",
    nonce_param: str = "fence_nonce",
    now_expression: str = "datetime()",
) -> str:
    return (
        f"MERGE ({var}:EvidenceNamespaceFence {{namespace_key: {key_expr}}}) "
        f"ON CREATE SET {var}.generation = 0, {var}.created_at = {now_expression}, {var}.erasure_epoch = 0 "
        f"SET {var}.lock_nonce = ${nonce_param}, {var}.locked_at = {now_expression}"
    )


# ---------------------------------------------------------------------------------------------
# Seal and release (erase side). P4 design note, "Seal and release".
# ---------------------------------------------------------------------------------------------
@dataclass
class SealResult:
    """What a seal locked and what it found.

    ``closure_uuids`` always contains the existing targets themselves plus everything reachable
    from them in the locked namespaces; ``unfenced_inflight`` lists closure queue nodes that are
    ENRICHING under a claim that cannot honour the publish fence.
    """

    namespace_keys: list[str] = field(default_factory=list)
    closure_uuids: list[str] = field(default_factory=list)
    unfenced_inflight: list[str] = field(default_factory=list)
    sealed_epoch: int = 0


def _fill(template: str, **vars_: str) -> str:
    out = template
    for name, cypher in vars_.items():
        out = out.replace(f"@{name}@", cypher)
    return out


_BUMP_AND_APPEND = (
    "SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1, "
    "f.erasing_ops = CASE WHEN $op_id IN coalesce(f.erasing_ops, []) "
    "THEN f.erasing_ops ELSE coalesce(f.erasing_ops, []) + [$op_id] END, "
    "f.erasing_attempts = [e IN coalesce(f.erasing_attempts, []) "
    "  WHERE NOT e STARTS WITH $entry_prefix] "
    "RETURN f.namespace_key AS key, f.erasure_epoch AS epoch"
)

#: Step 1: the fence key of every target (pre-read, before any lock).
_TARGET_KEYS_CYPHER = _fill(
    """
    MATCH (n:Episodic) WHERE n.uuid IN $targets RETURN @KN@ AS key, n.uuid AS uuid
    UNION
    MATCH (n:Entity) WHERE n.uuid IN $targets RETURN @KN@ AS key, n.uuid AS uuid
    UNION
    MATCH (n:TurnEvidence) WHERE n.turn_id IN $targets RETURN @KN@ AS key, n.turn_id AS uuid
    UNION
    MATCH (n:TypedAssertion)
    WHERE n.assertion_id IN $targets OR n.episode_uuid IN $targets OR n.subject_uuid IN $targets
    UNWIND [n.assertion_id, n.episode_uuid, n.subject_uuid] AS target_id
    WITH n, target_id WHERE target_id IN $targets
    RETURN @KN@ AS key, target_id AS uuid
    UNION
    MATCH (n:TypedEventAssertion)
    WHERE n.episode_uuid IN $targets OR n.turn_evidence_uuid IN $targets
    UNWIND [n.episode_uuid, n.turn_evidence_uuid] AS target_id
    WITH n, target_id WHERE target_id IN $targets
    RETURN @KN@ AS key, target_id AS uuid
    """,
    KN=fence_key_cypher("n"),
)

#: Step 3: the evidence messages copied out of a target. An approval can save one between the
#: erase's lookup and its seal; under the fence lock no more can be written.
_TARGET_COPIES_CYPHER = _fill(
    """
    MATCH (e:Episodic)
    WHERE any(u IN coalesce(e.copied_from_uuids, []) WHERE u IN $targets) AND @KE@ IN $keys
    RETURN DISTINCT e.uuid AS uuid
    """,
    KE=fence_key_cypher("e"),
)

#: Step 3a: lock the target queue nodes (the targets, and the queue node of any twin target).
_LOCK_QUEUE_NODES_CYPHER = _fill(
    """
    MATCH (t:Episodic) WHERE t.uuid IN $targets AND @KT@ IN $keys
    OPTIONAL MATCH (b1:Episodic)
    WHERE b1.uuid = t.menhir_memory_uuid AND @KB1@ IN $keys
    OPTIONAL MATCH (b2:Episodic)
    WHERE (b2.resolved_episode_uuid = t.uuid OR t.uuid IN coalesce(b2.reserved_twin_uuids, []))
      AND @KB2@ IN $keys
    WITH collect(DISTINCT t) + collect(DISTINCT b1) + collect(DISTINCT b2) AS cands
    UNWIND cands AS c
    WITH DISTINCT c ORDER BY c.uuid
    SET c.lock_nonce = $nonce
    RETURN collect(c.uuid) AS qs
    """,
    KT=fence_key_cypher("t"),
    KB1=fence_key_cypher("b1"),
    KB2=fence_key_cypher("b2"),
)

#: Step 3b: the closure, read under the locks taken above. Queue nodes, their ADMITTED_ON turns, the
#: turns' evidence projections, and for every queue node and projection its link, reserved twins,
#: back-linked twins and raw-capture entity. Only nodes whose fence key is one of the locked keys are followed.
SEAL_CLOSURE_CYPHER = _fill(
    """
    MATCH (q:Episodic) WHERE q.uuid IN $qs AND @KQ@ IN $keys
    WITH collect(DISTINCT q) AS qnodes
    CALL {
        WITH qnodes
        UNWIND qnodes AS q
        OPTIONAL MATCH (q)-[:ADMITTED_ON]->(turn:TurnEvidence)
        WHERE @KT@ IN $keys
        RETURN collect(DISTINCT turn) AS admitted
    }
    OPTIONAL MATCH (direct:TurnEvidence)
    WHERE direct.turn_id IN $targets AND @KD@ IN $keys
    WITH qnodes, admitted, collect(DISTINCT direct) AS directs
    WITH qnodes, admitted + directs AS turns
    OPTIONAL MATCH (proj:Episodic)
    WHERE proj.evidence_projection_of IN [t IN turns | t.turn_id] AND @KP@ IN $keys
    WITH qnodes, turns, collect(DISTINCT proj) AS projs
    WITH qnodes, turns, projs, qnodes + projs AS bases
    CALL {
        WITH bases
        UNWIND bases AS b
        OPTIONAL MATCH (tw:Episodic)
        WHERE tw.menhir_memory_uuid = b.uuid AND @KTW@ IN $keys
        WITH b, collect(DISTINCT tw.uuid) AS backlinked
        RETURN collect({
            key: @KB@,
            ids: [x IN [b.resolved_episode_uuid] + coalesce(b.reserved_twin_uuids, []) + backlinked
                  WHERE x IS NOT NULL]
        }) AS twin_groups
    }
    // CF-327: a failed episode's raw-capture entity holds its full text.
    OPTIONAL MATCH (rc:Entity)
    WHERE rc.raw_capture_for IN [b IN bases | b.uuid] AND @KRC@ IN $keys
    WITH qnodes, turns, projs, twin_groups, collect(DISTINCT rc) AS rcs
    RETURN [q IN qnodes | {uuid: q.uuid, key: @KQ2@}] AS queues,
           [r IN rcs | {uuid: r.uuid, key: @KRC2@}] AS raw_captures,
           [t IN turns | {uuid: t.turn_id, key: @KT2@}] AS turns,
           [p IN projs | {uuid: p.uuid, key: @KP2@}] AS projections,
           twin_groups,
           [x IN qnodes + projs
            WHERE x.processing_state = 'ENRICHING'
              AND NOT (coalesce(x.publish_protocol, 0) = 2
                       AND x.publish_protocol_claimed_at IS NOT NULL
                       AND x.publish_protocol_claimed_at = x.processing_started_at)
            | x.uuid] AS unfenced
    """,
    KQ=fence_key_cypher("q"),
    KD=fence_key_cypher("direct"),
    KT=fence_key_cypher("turn"),
    KP=fence_key_cypher("proj"),
    KTW=fence_key_cypher("tw"),
    KB=fence_key_cypher("b"),
    KQ2=fence_key_cypher("q"),
    KT2=fence_key_cypher("t"),
    KP2=fence_key_cypher("p"),
    KRC=fence_key_cypher("rc"),
    KRC2=fence_key_cypher("r"),
)

#: Link/reserved uuids that exist as nodes in a namespace we did not lock are not ours to mark.
_FOREIGN_CYPHER = _fill(
    "MATCH (n:Episodic) WHERE n.uuid IN $ids AND NOT @KN@ IN $keys RETURN DISTINCT n.uuid AS uuid",
    KN=fence_key_cypher("n"),
)

def _marker_cypher(*, native: bool = False) -> str:
    now_expr = (FALKOR if native else NEO4J).now("fence_now")
    return (
        f"UNWIND $items AS it "
        f"MERGE (m:{ERASURE_MARKER_LABEL} {{namespace_key: it.key, subject_uuid: it.uuid, op_id: $op_id}}) "
        f"ON CREATE SET m.sealed_at = {now_expr} "
        # On existing markers too, and never cleared: a replay skips the seal and reads it here.
        "SET m.unfenced_inflight = $unfenced OR coalesce(m.unfenced_inflight, false)"
    )


_MARKER_CYPHER = _marker_cypher(native=False)

_PRIMARY_MARKER_CYPHER = (
    f"MATCH (m:{ERASURE_MARKER_LABEL} {{op_id: $op_id}}) WHERE m.subject_uuid IN $targets "
    f"MATCH (f:{FENCE_LABEL}) WHERE f.namespace_key = m.namespace_key "
    "SET m.sealed_epoch = f.erasure_epoch, m.subject_uuids = $subjects"
)


def _lock_and_bump(
    tx: Any, keys: list[str], op_id: str, nonce: str, *, native: bool = False
) -> int:
    """Lock the fences in sorted key order, bump ``erasure_epoch`` and append ``op_id``.

    One statement per key on Neo4j. The native path writes every key in ONE statement
    (``UNWIND $items``: each item carries ``key``) and returns the highest epoch over its rows.
    Keys are de-duplicated; a zero-key call issues no statement.
    """
    ordered = sorted(set(keys))
    if not ordered:
        return 0
    dialect = FALKOR if native else NEO4J
    now_expr = dialect.now("fence_now")
    params_extra: dict[str, Any] = dialect.now_params("fence_now")
    # Normal publish traffic rewrites locked_at. Only a fresh seal should extend
    # the single-owner recovery window for a markerless operation.
    stamp = f", f.last_seal_at = {now_expr}" if native else ""
    params: dict[str, Any] = {
        "fence_nonce": nonce,
        "op_id": op_id,
        "entry_prefix": _entry_prefix(op_id),
        **params_extra,
    }
    if native:
        # ``WITH f`` between the lock SET and ``_BUMP_AND_APPEND``: FalkorDB needs the clause
        # boundary. Every item is written by the one statement, so an error changes no fence.
        statement = (
            "UNWIND $items AS item "
            + fence_lock_cypher("item.key", now_expression=now_expr)
            + stamp
            + " WITH f "
            + _BUMP_AND_APPEND
        )
        batches: list[dict[str, Any]] = [{"items": [{"key": key} for key in ordered], **params}]
    else:
        statement = (
            fence_lock_cypher("$key", now_expression=now_expr) + stamp + " " + _BUMP_AND_APPEND
        )
        batches = [{"key": key, **params} for key in ordered]
    epoch = 0
    for batch in batches:
        rows = tx.execute(statement, batch)
        for row in rows:
            epoch = max(epoch, int(row.get("epoch") or 0))
    return epoch


def _seal_lock_and_bump(
    tx: FenceExecutor,
    op_id: str,
    keys: dict[str, bool],
    nonce: str,
    *,
    dialect: CypherDialect,
    attempt_id: str | None = None,
    owns: OwnsFn | None = None,
    cas_epochs: dict[str, int] | None = None,
) -> int:
    """Epoch bump for a seal: legacy ``_lock_and_bump``, or a taken attempt with a CAS guard.

    ``keys`` maps each fence key to ``require_listed`` (see ``_take_locked``); the legacy bump
    ignores the flag. With ``attempt_id`` set, the write applies only where every key's
    ``erasure_epoch`` still equals ``cas_epochs`` (0 for a missing fence). ``cas_epochs`` is
    REQUIRED then (``ValueError`` when it is None): reading the epochs here, after the caller's
    ``owns`` check, would defeat the guard. On a mismatch ``_Retry`` is raised out of the
    transaction, so the whole seal rolls back and the caller starts again. A lost ``owns`` raises ``ErasureAttemptLostError`` before any fence is written.
    """
    if attempt_id is None:
        return _lock_and_bump(tx, sorted(keys), op_id, nonce, native=dialect.native)
    if cas_epochs is None:
        raise ValueError("cas_epochs is required when attempt_id is given")

    _check_owns(_require_attempt(attempt_id, owns))
    if _read_epochs(tx, sorted(keys)) != cas_epochs:
        raise _Retry()
    epochs = _take_locked(tx, keys, op_id, attempt_id, cas_epochs, dialect=dialect)
    return max(epochs.values(), default=0)


def _seal_memory_body(
    tx: Any,
    op_id: str,
    targets: list[str],
    scope: str,
    scope_key: str,
    *,
    native: bool = False,
    prelocked_keys: list[str] | None = None,
    prefound: list[dict[str, Any]] | None = None,
    attempt_id: str | None = None,
    owns: OwnsFn | None = None,
    cas_epochs: dict[str, int] | None = None,
    start_targets: list[dict[str, Any]] | None = None,
    seal_keys: dict[str, bool] | None = None,
) -> SealResult:
    nonce = uuidlib.uuid4().hex
    # 1. pre-read the fence keys of the targets, before any lock.
    found = prefound if prefound is not None else tx.execute(_TARGET_KEYS_CYPHER, {"targets": targets})
    keys = prelocked_keys if prelocked_keys is not None else sorted({str(r["key"]) for r in found if r.get("key")})
    if attempt_id is None and not keys:
        return SealResult()
    if scope_key and keys and keys != [scope_key]:
        raise PermissionError(
            f"seal targets resolve to fence keys {keys}, outside {scope!r}; refusing"
        )
    # 1b. A5: the seal takes the target keys (require_listed False, so a missing fence is created)
    #     plus every other fence that already lists the op (require_listed True, so a released
    #     one is never closed again). ``keys`` stays the target keys: the closure and marker queries use only those.
    lock_keys: dict[str, bool] = (
        seal_keys if seal_keys is not None else {key: False for key in keys}
    )
    target_key: dict[str, str] = {}
    for r in found:
        target_key.setdefault(str(r["uuid"]), str(r["key"]))
    # 2. lock the fences in sorted order; epoch + op id (and the attempt, when sealing for one).
    epoch = _seal_lock_and_bump(
        tx,
        op_id,
        lock_keys,
        nonce,
        dialect=FALKOR if native else NEO4J,
        attempt_id=attempt_id,
        owns=owns,
        cas_epochs=cas_epochs,
    )
    # 3. lock the target queue nodes (separate statement), then read the closure under lock. An
    #    approval may have saved its message or its turn since the targets were listed (#2035).
    copies = tx.execute(_TARGET_COPIES_CYPHER, {"targets": targets, "keys": keys})
    with_copies = [*targets, *(str(r["uuid"]) for r in copies if r["uuid"] not in targets)]
    locked = tx.execute(
        _LOCK_QUEUE_NODES_CYPHER, {"targets": with_copies, "keys": keys, "nonce": nonce}
    )
    # 3a. A5: for an attempt's seal, re-read the target keys right after the queue-node locks and
    #     refuse to commit for a target set that changed since the seal began. An old attempt's
    #     seal must not commit for a target that vanished after its ``owns`` check. The queue-node
    #     locks make a later delete of an Episodic target wait for this transaction.
    if attempt_id is not None and start_targets is not None:
        if {(r["uuid"], r["key"]) for r in tx.execute(_TARGET_KEYS_CYPHER, {"targets": targets})} != {
            (r["uuid"], r["key"]) for r in start_targets
        }:
            raise _Retry()
    qs = [str(u) for u in (locked[0].get("qs") if locked else []) or []]
    turns = [*targets, *(approval_turn_id(u) for u in targets)]
    rows = tx.execute(SEAL_CLOSURE_CYPHER, {"qs": qs, "keys": keys, "targets": turns})
    row = rows[0] if rows else {}
    items: dict[str, str] = dict(target_key)
    for group in ("queues", "turns", "projections", "raw_captures"):
        for entry in row.get(group) or []:
            if entry.get("uuid"):
                items.setdefault(str(entry["uuid"]), str(entry["key"]))
    linked: dict[str, str] = {}
    for grp in row.get("twin_groups") or []:
        for u in grp.get("ids") or []:
            linked.setdefault(str(u), str(grp["key"]))
    if linked:
        foreign = {
            str(r["uuid"])
            for r in tx.execute(
                _FOREIGN_CYPHER, {"ids": sorted(linked), "keys": keys}
            )
        }
        for u, k in linked.items():
            if u not in foreign:
                items.setdefault(u, k)
    # 4. ENRICHING claims that cannot honour the publish fence.
    unfenced = sorted({str(u) for u in row.get("unfenced") or []})
    # 5. one marker per closure uuid; the primary fields on the targets' markers. With no target
    #    keys (seal taken for the listing fences only) there is nothing to mark, so the seal
    #    records the epoch on those fences and returns.
    if not keys:
        return SealResult(namespace_keys=sorted(lock_keys), sealed_epoch=epoch)
    marker_params: dict[str, Any] = {
        "items": [{"key": k, "uuid": u} for u, k in items.items()],
        "op_id": op_id,
        "unfenced": bool(unfenced),
    }
    marker_params.update((FALKOR if native else NEO4J).now_params("fence_now"))
    subjects = sorted(target_key)
    if native:
        # Use one auto-commit statement so primary marker metadata cannot be
        # stranded by a process crash between MERGE and the primary update.
        marker_params["subjects"] = subjects
        tx.execute(
            _marker_cypher(native=True)
            + " WITH m WHERE m.subject_uuid IN $subjects "
            + f"MATCH (f:{FENCE_LABEL}) WHERE f.namespace_key = m.namespace_key "
            + "SET m.sealed_epoch = f.erasure_epoch, m.subject_uuids = $subjects",
            marker_params,
        )
    else:
        tx.execute(_MARKER_CYPHER, marker_params)
        tx.execute(
            _PRIMARY_MARKER_CYPHER,
            {"op_id": op_id, "targets": subjects, "subjects": subjects},
        )
    return SealResult(
        namespace_keys=sorted(lock_keys),
        closure_uuids=list(items),
        unfenced_inflight=unfenced,
        sealed_epoch=epoch,
    )


def _seal_owner(attempt_id: str | None, owns: OwnsFn | None) -> OwnsFn | None:
    """The ownership check of an attempt's seal, or ``None`` for a legacy seal.

    ``attempt_id`` and ``owns`` come together: one without the other raises ``ValueError``.
    """
    if attempt_id is not None:
        return _require_attempt(attempt_id, owns)
    if owns is not None:
        raise ValueError("attempt_id is required when owns is given")
    return None


def seal_memory(
    neo4j: Any,
    op_id: str,
    target_uuids: list[str] | tuple[str, ...],
    *,
    caller_namespace: str | None = None,
    attempt_id: str | None = None,
    owns: OwnsFn | None = None,
) -> SealResult:
    """Seal the namespaces of ``target_uuids`` and mark the erase closure, in one transaction.

    With ``caller_namespace`` set, a target whose fence key is another namespace raises
    ``PermissionError`` before any fence is locked (CF-326, defense in depth).

    With ``attempt_id`` set, the seal is that attempt's: the fence epoch is taken
    compare-and-set against the pre-read epochs, so a seal from a REPLACED attempt writes no fence
    entry and no marker (all or none). The scope check applies to the target keys only. The seal
    takes the target keys (a missing fence is created; ``require_listed`` False) plus every other
    fence that already lists the op (``require_listed`` True, so the seal never closes a released one).
    ``SealResult.namespace_keys`` is every key taken --- the coordinator raises floors from it ---
    while the closure queries use the target keys only. ``owns`` is the owner-token predicate; a
    lost token raises ``ErasureAttemptLostError`` before any write.
    """
    warn_if_on_event_loop("seal_memory")
    owner = _seal_owner(attempt_id, owns)
    targets = [str(u) for u in dict.fromkeys(target_uuids) if u]
    scope = normalize_namespace(caller_namespace) if caller_namespace is not None else ""
    scope_key = scope

    if _is_falkor(neo4j):
        found = neo4j.execute(_TARGET_KEYS_CYPHER, {"targets": targets})
        keys = sorted({str(r["key"]) for r in found if r.get("key")})
        if attempt_id is None or owner is None:
            if not keys:
                return SealResult()
            if scope_key and keys != [scope_key]:
                raise PermissionError(
                    f"seal targets resolve to fence keys {keys}, outside {scope!r}; refusing"
                )
            with neo4j.fence_locks.hold(keys):
                current = neo4j.execute(_TARGET_KEYS_CYPHER, {"targets": targets})
                # Compare identities too, since two targets can swap keys.
                if {(r["uuid"], r["key"]) for r in current} != {
                    (r["uuid"], r["key"]) for r in found
                }:
                    raise RuntimeError("seal targets changed while acquiring fence locks")
                return _seal_memory_body(
                    neo4j,
                    op_id,
                    targets,
                    scope,
                    scope_key,
                    native=True,
                    prelocked_keys=keys,
                    prefound=current,
                )
        return _seal_memory_falkor_attempt(
            neo4j, op_id, targets, scope, scope_key, attempt_id, owner
        )

    if attempt_id is not None and owner is not None:
        return _seal_memory_neo4j_attempt(
            neo4j, op_id, targets, scope, scope_key, attempt_id, owner
        )

    def work(tx: Any) -> SealResult:
        return _seal_memory_body(tx, op_id, targets, scope, scope_key, native=False)

    return neo4j.execute_write(work)


def _seal_memory_neo4j_attempt(
    neo4j: FenceStore,
    op_id: str,
    targets: list[str],
    scope: str,
    scope_key: str,
    attempt_id: str,
    owns: OwnsFn,
) -> SealResult:
    """Neo4j attempt seal: pre-read the targets, then one CAS transaction, retried on contention.

    The resolver runs afresh every round: the target keys (``require_listed`` False) plus every
    other fence that lists the op (``require_listed`` True). Nothing at all checks ``owns`` and
    returns an empty ``SealResult``. The closure and marker keys come from the same target read as
    the fence keys, so one round never mixes two target sets. ``_seal_memory_body`` re-reads the
    ``(uuid, key)`` set right after ``_LOCK_QUEUE_NODES_CYPHER`` and raises ``_Retry`` if it changed
    since this round began.
    """
    for _ in range(MAX_ATTEMPTS):
        found = neo4j.execute(_TARGET_KEYS_CYPHER, {"targets": targets})
        keys = sorted({str(r["key"]) for r in found if r.get("key")})
        if scope_key and keys and keys != [scope_key]:
            raise PermissionError(
                f"seal targets resolve to fence keys {keys}, outside {scope!r}; refusing"
            )
        taken = _target_and_listing_keys(neo4j, op_id, keys)
        if not taken:
            _check_owns(owns)
            return SealResult()
        # Epoch read for the CAS is taken here, before the write lock is held.
        cas_epochs = _read_epochs(neo4j, sorted(taken))

        def work(
            tx: FenceExecutor,
            _cas: dict[str, int] = cas_epochs,
            _taken: dict[str, bool] = taken,
            _start: list[dict[str, Any]] = found,
            _keys: list[str] = keys,
        ) -> SealResult:
            return _seal_memory_body(
                tx, op_id, targets, scope, scope_key, native=False,
                attempt_id=attempt_id, owns=owns, cas_epochs=_cas,
                prelocked_keys=_keys, prefound=_start, start_targets=_start, seal_keys=_taken,
            )

        try:
            return neo4j.execute_write(work)
        except _Retry:
            continue
    raise ErasureAttemptContendedError(f"seal_memory({op_id}) contended after {MAX_ATTEMPTS} rounds")


def _seal_memory_falkor_attempt(
    neo4j: FenceStore,
    op_id: str,
    targets: list[str],
    scope: str,
    scope_key: str,
    attempt_id: str,
    owns: OwnsFn,
) -> SealResult:
    """Falkor attempt seal: read the targets again each round; epoch read, ``owns`` and write held.

    The targets and the listing fences are read again every round; a changed ``(uuid, key)`` set or
    a ``_Retry`` starts the next round, and ``MAX_ATTEMPTS`` exhausted raises
    ``ErasureAttemptContendedError`` (never a plain ``RuntimeError``). The hold covers the target
    keys plus the listing fences resolved for the round; the hold is not re-entrant, so both are
    read before it and compared again inside it.
    """
    for _ in range(MAX_ATTEMPTS):
        found = neo4j.execute(_TARGET_KEYS_CYPHER, {"targets": targets})
        keys = sorted({str(r["key"]) for r in found if r.get("key")})
        if scope_key and keys and keys != [scope_key]:
            raise PermissionError(
                f"seal targets resolve to fence keys {keys}, outside {scope!r}; refusing"
            )
        taken = _target_and_listing_keys(neo4j, op_id, keys)
        if not taken:
            _check_owns(owns)
            return SealResult()
        with neo4j.fence_locks.hold(sorted(taken)):
            current = neo4j.execute(_TARGET_KEYS_CYPHER, {"targets": targets})
            # A changed target set (two targets can swap keys) starts the next round.
            if {(r["uuid"], r["key"]) for r in current} != {
                (r["uuid"], r["key"]) for r in found
            }:
                continue
            # Falkor has no rollback: a listing fence released before the hold must drop out here,
            # before any fence is written, not at its refused write.
            if _target_and_listing_keys(neo4j, op_id, keys) != taken:
                continue
            # The epoch read for the CAS is taken here, under the hold, and compared by the write.
            # The ``owns`` check happens once, inside ``_seal_lock_and_bump``, after this read.
            cas_epochs = _read_epochs(neo4j, sorted(taken))
            try:
                return _seal_memory_body(
                    neo4j,
                    op_id,
                    targets,
                    scope,
                    scope_key,
                    native=True,
                    prelocked_keys=keys,
                    prefound=current,
                    attempt_id=attempt_id,
                    owns=owns,
                    cas_epochs=cas_epochs,
                    seal_keys=taken,
                )
            except _Retry:
                continue
    raise ErasureAttemptContendedError(
        f"seal_memory({op_id}) contended after {MAX_ATTEMPTS} rounds"
    )


def seal_namespace(
    neo4j: Any,
    op_id: str,
    namespace: str,
    *,
    attempt_id: str | None = None,
    owns: OwnsFn | None = None,
) -> SealResult:
    """Seal one namespace for a namespace erase: epoch bump plus ``erasing_ops`` (no per-member markers).

    With ``attempt_id`` set, the epoch bump and attempt entry are taken compare-and-set (see
    :func:`take_attempt`): a seal from a REPLACED attempt writes no fence entry.
    ``namespace_keys`` and ``sealed_epoch`` describe only the sealed namespace, even when another
    fence that already listed the op was re-claimed with it.
    """
    warn_if_on_event_loop("seal_namespace")
    owner = _seal_owner(attempt_id, owns)
    key = normalize_namespace(namespace)

    if attempt_id is not None and owner is not None:
        epoch = take_attempt(neo4j, op_id, [key], attempt_id, owner)
        return SealResult(namespace_keys=[key], sealed_epoch=epoch)

    if _is_falkor(neo4j):
        with neo4j.fence_locks.hold([key]):
            epoch = _lock_and_bump(neo4j, [key], op_id, uuidlib.uuid4().hex, native=True)
            return SealResult(namespace_keys=[key], sealed_epoch=epoch)

    def work(tx: Any) -> SealResult:
        epoch = _lock_and_bump(tx, [key], op_id, uuidlib.uuid4().hex)
        return SealResult(namespace_keys=[key], sealed_epoch=epoch)

    return neo4j.execute_write(work)


def _release_memory_body(
    tx: Any, op_id: str, *, native: bool = False, keys: list[str] | None = None
) -> list[str]:
    """Drop ``op_id`` from the fences of ``keys`` and bump their epochs.

    One statement per key on Neo4j. The native path writes every key in ONE statement
    (``UNWIND $items``: each item carries ``key``) with the primary-marker stamping in the same
    statement. A key whose fence no longer lists the op is skipped --- it is not an error and it
    does not stop the others --- and a fence with no primary marker is still released. Returns
    the released keys, sorted.
    """
    nonce = uuidlib.uuid4().hex
    if keys is None:
        held = tx.execute(
            "MATCH (f:EvidenceNamespaceFence) WHERE $op_id IN coalesce(f.erasing_ops, []) "
            "RETURN f.namespace_key AS key",
            {"op_id": op_id},
        )
        keys = sorted({str(r["key"]) for r in held if r.get("key") is not None})
    ordered = sorted(set(keys))
    if not ordered:
        return []
    dialect = FALKOR if native else NEO4J
    now_expr = dialect.now("fence_now")
    params_extra: dict[str, Any] = dialect.now_params("fence_now")
    # Native execution auto-commits each statement. Stamp primary markers before
    # the operation disappears from the fence in the same atomic write.
    stamp = (
        "WITH f OPTIONAL MATCH (m:ErasureMarker {op_id: $op_id}) "
        "WHERE m.namespace_key = f.namespace_key AND m.sealed_epoch IS NOT NULL "
        "WITH f, collect(m) AS primaries "
        "FOREACH (m IN primaries | SET m.released_epoch = f.erasure_epoch, m.cascade_done = true) "
    ) if native else ""
    key_expr = "item.key" if native else "$key"
    unwind = "UNWIND $items AS item " if native else ""
    statement = (
        f"{unwind}MATCH (f:EvidenceNamespaceFence {{namespace_key: {key_expr}}}) "
        "WHERE $op_id IN coalesce(f.erasing_ops, []) "
        f"SET f.lock_nonce = $nonce, f.locked_at = {now_expr}, "
        "f.erasing_ops = [o IN f.erasing_ops WHERE o <> $op_id], "
        "f.erasing_attempts = [e IN coalesce(f.erasing_attempts, []) "
        "  WHERE NOT e STARTS WITH $entry_prefix], "
        "f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1 "
        f"{stamp}RETURN f.namespace_key AS key, f.erasure_epoch AS epoch"
    )
    params: dict[str, Any] = {
        "op_id": op_id,
        "entry_prefix": _entry_prefix(op_id),
        "nonce": nonce,
        **params_extra,
    }
    if native:
        batches: list[dict[str, Any]] = [{"items": [{"key": key} for key in ordered], **params}]
    else:
        batches = [{"key": key, **params} for key in ordered]
    rows: list[Any] = []
    for batch in batches:
        rows.extend(tx.execute(statement, batch))
    if native:
        # Rows come back in any order; a fence with several markers still returns ONE row
        # (``collect(m)`` groups by ``f``). Sort the released keys.
        return sorted({str(row["key"]) for row in rows if row.get("key") is not None})
    released = [str(row["key"]) for row in rows]
    if released:
        tx.execute(
            f"MATCH (m:{ERASURE_MARKER_LABEL} {{op_id: $op_id}}) "
            "WHERE m.sealed_epoch IS NOT NULL "
            f"MATCH (f:{FENCE_LABEL}) WHERE f.namespace_key = m.namespace_key "
            "AND f.namespace_key IN $released "
            "SET m.released_epoch = f.erasure_epoch, m.cascade_done = true",
            {"op_id": op_id, "released": released},
        )
    return released


def release_memory(neo4j: Any, op_id: str) -> list[str]:
    """Remove ``op_id`` from every fence's ``erasing_ops`` and bump the epoch. Idempotent.

    Returns the namespace keys released (empty when the op held nothing).
    """
    warn_if_on_event_loop("release_memory")

    if _is_falkor(neo4j):
        held = neo4j.execute(
            "MATCH (f:EvidenceNamespaceFence) WHERE $op_id IN coalesce(f.erasing_ops, []) "
            "RETURN f.namespace_key AS key",
            {"op_id": op_id},
        )
        keys = sorted({str(r["key"]) for r in held if r.get("key") is not None})
        if not keys:
            return []
        with neo4j.fence_locks.hold(keys):
            return _release_memory_body(neo4j, op_id, native=True, keys=keys)

    def work(tx: Any) -> list[str]:
        return _release_memory_body(tx, op_id, native=False)

    return neo4j.execute_write(work)


release_namespace = release_memory


def bump_epochs(neo4j: FenceStore, namespace_keys: set[str]) -> dict[str, int]:
    """Raise each fence's ``erasure_epoch`` by one without listing any op; return the new epochs.

    For an erase that sealed nothing: text read before the bump is older than the epoch returned.
    The fence never closes, so a crash after it leaves nothing to release, and a repeat only
    raises the epoch again. One statement per key on Neo4j; the native path bumps every key in
    ONE statement (``UNWIND $items``: each item carries ``key``) under the fence locks. A key
    missing from the rows raises, as indexing the single row did.
    """
    warn_if_on_event_loop("bump_epochs")
    keys = sorted(namespace_keys)
    if not keys:
        return {}
    dialect = dialect_for(neo4j)
    now_expr = dialect.now("fence_now")
    bump = " SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1 "
    params = {"fence_nonce": uuidlib.uuid4().hex, **dialect.now_params("fence_now")}
    if dialect.native:
        # ``WITH f`` between the lock SET and the bump SET: FalkorDB needs the clause boundary.
        statement = (
            "UNWIND $items AS item "
            + fence_lock_cypher("item.key", now_expression=now_expr)
            + " WITH f"
            + bump
            + "RETURN f.namespace_key AS key, f.erasure_epoch AS epoch"
        )
        batches: list[dict[str, Any]] = [{"items": [{"key": key} for key in keys], **params}]
    else:
        statement = (
            fence_lock_cypher("$key", now_expression=now_expr)
            + bump
            + "RETURN f.erasure_epoch AS epoch"
        )
        batches = [{"key": key, **params} for key in keys]

    def work(tx: FenceExecutor) -> dict[str, int]:
        epochs: dict[str, int] = {}
        for batch in batches:
            rows = tx.execute(statement, batch)
            if dialect.native:
                for row in rows:
                    if row.get("key") is not None:
                        epochs[str(row["key"])] = int(row["epoch"])
            else:
                epochs[str(batch["key"])] = int(rows[0]["epoch"])
        # Rows come back in any order: key the epochs, and require a row for every key.
        return {key: epochs[key] for key in keys}

    if dialect.native:
        with neo4j.fence_locks.hold(keys):
            return work(neo4j)
    return neo4j.execute_write(work)


#: An op absent from this sidecar's journal may belong to another sidecar mid-erase (B-8); it is
#: released only once its markers are older than this.
ORPHAN_ABSENT_GRACE_S = 3600.0

_OP_MARKER_AGE_CYPHER = (
    f"OPTIONAL MATCH (m:{ERASURE_MARKER_LABEL} {{op_id: $op_id}}) "
    "RETURN count(m) AS markers, "
    "min(duration.inSeconds(m.sealed_at, datetime()).seconds) AS age_s"
)

_OP_MARKER_SEALED_AT_CYPHER = (
    f"OPTIONAL MATCH (m:{ERASURE_MARKER_LABEL} {{op_id: $op_id}}) "
    "RETURN count(m) AS markers, CASE WHEN count(m.sealed_at) = count(m) THEN max(m.sealed_at) END AS newest_sealed_at"
)

_OP_FENCE_LOCKED_AT_CYPHER = (
    f"OPTIONAL MATCH (f:{FENCE_LABEL}) WHERE $op_id IN coalesce(f.erasing_ops, []) "
    "WITH f, coalesce(f.last_seal_at, f.locked_at) AS stamp "
    "RETURN CASE WHEN count(stamp) = count(f) THEN max(stamp) END AS newest_locked_at"
)


def _hold_absent_op(
    neo4j: Store,
    journal: GraphOperationsJournal,
    op_id: str,
    absent_grace_s: float,
) -> bool:
    """Return True when an erasing op with no journal row must stay held (logged)."""
    if _is_falkor(neo4j):
        age = neo4j.execute(_OP_MARKER_SEALED_AT_CYPHER, params={"op_id": op_id})
        markers = int(age[0].get("markers") or 0) if age else 0
        newest = age[0].get("newest_sealed_at") if age else None
        age_s: float | None = None
        if newest is not None:
            age_s = (datetime.now(UTC) - _decode_falkor_instant(newest)).total_seconds()
        elif markers == 0:
            # Single-owner FalkorDBLite: a crash between _lock_and_bump and _marker_cypher
            # leaves erasing_ops set with 0 markers. Use the latest seal (legacy locked_at) so the
            # namespace cannot wedge permanently.
            locked = neo4j.execute(_OP_FENCE_LOCKED_AT_CYPHER, params={"op_id": op_id})
            locked_at = locked[0].get("newest_locked_at") if locked else None
            if locked_at is not None:
                age_s = (datetime.now(UTC) - _decode_falkor_instant(locked_at)).total_seconds()
        hold = age_s is None or float(age_s) < absent_grace_s
    else:
        age = neo4j.execute(_OP_MARKER_AGE_CYPHER, params={"op_id": op_id})
        markers = int(age[0].get("markers") or 0) if age else 0
        age_s = age[0].get("age_s") if age else None
        hold = not markers or age_s is None or float(age_s) < absent_grace_s
    if hold:
        logger.warning(
            "erasing op %s has no journal row here; held (markers=%d, age_s=%s)",
            op_id,
            markers,
            age_s,
        )
        return True
    # A journal entry may have appeared during the age lookup.
    return journal.get(op_id) is not None


def release_orphaned_erasing_ops(
    neo4j: Any, journal: Any, *, absent_grace_s: float = ORPHAN_ABSENT_GRACE_S
) -> list[str]:
    """Release ``erasing_ops`` entries whose journal row is terminal, or absent past the grace.

    A journal row releases its fence hold only when its state is in ``_LOCK_RELEASE_STATES``
    (COMMITTED, REVERSED, FAILED). A PREPARED row is left alone: its replay releases it. Any other
    state (NEEDS_REVIEW, an unknown value, an empty string) is quarantined: the fence is kept and
    one warning names the op, the state and ``menhir saga complete-erasure``. An absent row is
    released only when the op's markers were sealed more than ``absent_grace_s`` ago; with no
    markers (a namespace seal) it is held and logged. Returns the op ids released.
    """
    from menhir.infrastructure.graph_operations_model import _LOCK_RELEASE_STATES

    warn_if_on_event_loop("release_orphaned_erasing_ops")
    rows = neo4j.execute(
        "MATCH (f:EvidenceNamespaceFence) UNWIND coalesce(f.erasing_ops, []) AS op "
        "RETURN DISTINCT op"
    )
    released: list[str] = []
    for op_id in sorted({str(r["op"]) for r in rows if r.get("op")}):
        row = journal.get(op_id)
        if row is not None:
            state = str(row.get("state") or "")
            if state == "PREPARED":
                continue
            if state not in _LOCK_RELEASE_STATES:
                logger.warning(
                    "erasing op %s is quarantined in journal state %r; keeping its fence hold "
                    "(menhir saga complete-erasure)",
                    op_id,
                    state,
                )
                continue
        if row is None and _hold_absent_op(neo4j, journal, op_id, absent_grace_s):
            continue
        if not release_memory(neo4j, op_id):
            continue
        released.append(op_id)
        logger.warning(
            "released orphaned erasing op %s (journal state %s)",
            op_id,
            row.get("state") if row else "absent",
        )
    return released
