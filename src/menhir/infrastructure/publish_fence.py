"""Menhir side of the erasure publish fence (G-publish, G-fenced).

Plan: menhir-erasure-rebuild-plan-v2 sections 2.2 and 3.2; P4 design note, "Fence side".

``MenhirPublishFence`` implements the graphiti fork's ``PublishFence`` protocol
(``graphiti_core.publish_fence``): its two hooks run inside Graphiti's single publish transaction,
``before_write`` locks the namespace fence then the claimed queue node and re-checks everything in a
SEPARATE statement (so the re-read sees post-lock state), ``after_write`` links queue node and twin,
records ``READ_CONTEXT`` and runs the caller's extras (anchored-time persist, kept conflicts). Any
failed check raises ``PublishFenced`` and the transaction rolls back, so no twin exists.

``run_fenced`` / ``check_fence`` / ``requeue_fenced`` are the same checks for Menhir's own
post-claim writes. Every statement is idempotent (``SET`` / ``MERGE``): a managed transaction can be
re-run by the driver after a transient error.

``repair_turn_ids_provider`` is a zero-arg callable returning the ``TurnEvidence`` ids of the repair
context the extraction call actually read; the worker passes ``lambda: receipt.repair_turn_ids``
(``CombinedExtractionReceipt.repair_turn_ids``). It is called inside ``after_write``, after
extraction finished, so the list is complete by then.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

if TYPE_CHECKING:
    from menhir.infrastructure.falkor import FalkorLiteRepository

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.falkor_atomic import DeferredRows
from menhir.infrastructure.falkor_instant import encode_instant
from menhir.infrastructure.falkor_publish import (
    FalkorPublishNotComposed,
    PublishCapture,
    publish_capture_of,
)

from menhir.domain.erased_keys import erased_record_key
from menhir.domain.graphiti_replay_receipt import (
    GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
    PENDING_FINALIZE,
    BlockedOutcome,
)
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture
from menhir.infrastructure.graphiti_replay_serving import active_replay_context
from menhir.infrastructure.graphiti_request_log import (
    GRAPHITI_REQUEST_DIGEST_VERSION,
    LOG_NOT_CAPTURED,
    GraphitiRequestLog,
    causal_prefix_sha256,
)
from menhir.infrastructure.erasure_fence import (
    fence_key_cypher,
    fence_lock_cypher,
    warn_if_on_event_loop,
    marker_absent_for_param_cypher,
)
from menhir.infrastructure.erasure_fence_cypher import ERASED_RETRY_KEY_LABEL
from menhir.infrastructure.saga_revocation import raise_if_revoked

logger = logging.getLogger(__name__)

__all__ = [
    "ClaimFence",
    "claim_lock_key",
    "FenceLost",
    "GateFence",
    "MenhirPublishFence",
    "PublishFenced",
    "check_fence",
    "read_gate_fence",
    "requeue_fenced",
    "run_fenced",
    "run_fenced_call",
]

#: Extraction outcomes recorded with the twin link (#905). ``extracted``: the publish wrote entity
#: nodes or edges. ``empty`` / ``policy_empty``: nothing was written and the attempt decided that was
#: the right result (no raw extraction, or a policy-empty receipt). ``collapsed``: the model returned
#: content that resolution dropped. A link with no outcome predates #905.
LINK_OUTCOME_EXTRACTED = "extracted"
LINK_OUTCOME_EMPTY = "empty"
LINK_OUTCOME_POLICY_EMPTY = "policy_empty"
LINK_OUTCOME_COLLAPSED = "collapsed"
#: The outcomes that make a link a completion even when its twin MENTIONS nothing.
LINK_COMPLETION_OUTCOMES = (LINK_OUTCOME_EXTRACTED, LINK_OUTCOME_EMPTY, LINK_OUTCOME_POLICY_EMPTY)

#: ``provider(entity_node_uuids, entity_edge_uuids)`` -> ``{"outcome", "policy_empty_reason",
#: "self_bound"}``, called inside ``after_write`` once extraction has finished.
ExtractionOutcomeProvider = Callable[[Sequence[str], Sequence[str]], Mapping[str, Any]]

#: An after_write extra: ``await extra(tx, episode_uuid=..., entity_edge_uuids=...)``. It runs its
#: statements through ``_tx_run`` on the publish transaction and must be idempotent.
AfterWriteExtra = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class ClaimFence:
    """The claim a worker holds: owner, claim instant, fence key and the reserved twin uuid."""

    q_uuid: str
    worker_id: str
    claim_started_at: Any
    namespace_key: str
    reserved_twin_uuid: str


@dataclass(frozen=True)
class GateFence:
    """The namespace ``erasure_epoch`` read right after gate entry, and how many erases are open."""

    epoch: int
    erasing_ops: int = 0


class PublishFenced(Exception):
    """The publish transaction was vetoed; ``reason`` names the failed check."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FenceLost(Exception):
    """A post-claim write was refused; ``reason`` names the failed check."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------- statements
_INSTANT_OK = (
    "(q.processing_started_at IS NOT NULL AND $claim_started_at IS NOT NULL"
    " AND q.processing_started_at.epochSeconds = datetime($claim_started_at).epochSeconds"
    " AND q.processing_started_at.nanosecond = datetime($claim_started_at).nanosecond)"
)

_INSTANT_OK_NATIVE = (
    "(q.processing_started_at IS NOT NULL AND $claim_started_at IS NOT NULL"
    " AND q.processing_started_at = $claim_started_at)"
)

#: Statement 1: lock the fence for the queue node's namespace, then the claimed queue node.
LOCK_CYPHER = (
    "MATCH (q:Episodic {uuid: $q_uuid}) "
    "WITH q, " + fence_key_cypher('q') + " AS node_key "
    + fence_lock_cypher("node_key")
    + " WITH f, q, node_key SET q.lock_nonce = $fence_nonce, q.locked_at = datetime() "
    "RETURN true AS q_found, node_key"
)

#: Statement 2: re-read under the locks. The decision is taken in Python (``_failed_check``).
RECHECK_CYPHER = (
    # OPTIONAL: check_fence runs without the lock statement, so the fence may not exist yet.
    "OPTIONAL MATCH (q:Episodic {uuid: $q_uuid}) "
    "WITH q, CASE WHEN q IS NULL THEN null ELSE " + fence_key_cypher('q') + " END AS node_key "
    "OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: node_key}) "
    "RETURN q IS NOT NULL AS q_found, node_key, "
    "q.processing_state AS state, "
    "q.processing_owner AS owner, "
    f"{_INSTANT_OK} AS instant_ok, "
    f"{marker_absent_for_param_cypher('q_uuid')} AS no_marker, "
    "coalesce(f.erasure_epoch, 0) AS epoch, "
    "size(coalesce(f.erasing_ops, [])) AS erasing_ops, "
    "q.resolved_episode_uuid AS resolved, "
    "coalesce(q.reserved_twin_uuids, []) AS reserved"
)

_RECHECK_CYPHER_NATIVE = (
    "OPTIONAL MATCH (q:Episodic {uuid: $q_uuid}) "
    "WITH q, CASE WHEN q IS NULL THEN null ELSE " + fence_key_cypher('q') + " END AS node_key "
    "OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: node_key}) "
    "OPTIONAL MATCH (em:ErasureMarker {subject_uuid: $q_uuid}) "
    "RETURN q IS NOT NULL AS q_found, node_key, "
    "q.processing_state AS state, "
    "q.processing_owner AS owner, "
    f"{_INSTANT_OK_NATIVE} AS instant_ok, "
    "count(em) = 0 AS no_marker, "
    "coalesce(f.erasure_epoch, 0) AS epoch, "
    "size(coalesce(f.erasing_ops, [])) AS erasing_ops, "
    "q.resolved_episode_uuid AS resolved, "
    "coalesce(q.reserved_twin_uuids, []) AS reserved"
)

#: The fenced Falkor publish's guard (#1483): ``_failed_check(..., publish=True)`` as one read that
#: yields the first failed check's name, inside the composed command. The command writes nothing
#: when it is not null. ``$claim_namespace_blank`` and ``$uuid_is_claimed`` are the two checks that
#: depend only on the claim; they keep their place in the order.
PUBLISH_GUARD_CYPHER_NATIVE = (
    "OPTIONAL MATCH (q:Episodic {uuid: $q_uuid}) "
    "WITH q, CASE WHEN q IS NULL THEN null ELSE " + fence_key_cypher('q') + " END AS node_key "
    "OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: node_key}) "
    "OPTIONAL MATCH (em:ErasureMarker {subject_uuid: $q_uuid}) "
    "WITH q, node_key, f, count(em) AS markers "
    "RETURN CASE "
    "WHEN q IS NULL THEN 'queue_node_missing' "
    "WHEN $claim_namespace_blank THEN 'claim_namespace_blank' "
    "WHEN node_key IS NULL OR node_key <> $namespace_key THEN 'namespace_mismatch' "
    "WHEN NOT coalesce(q.processing_state = 'ENRICHING', false) THEN 'not_enriching' "
    "WHEN NOT coalesce(q.processing_owner = $worker_id, "
    "q.processing_owner IS NULL AND $worker_id IS NULL) THEN 'owner_changed' "
    f"WHEN NOT coalesce({_INSTANT_OK_NATIVE}, false) THEN 'claim_instant_changed' "
    "WHEN markers > 0 THEN 'erasure_marker' "
    "WHEN $check_gate AND coalesce(f.erasure_epoch, 0) <> $gate_epoch THEN 'epoch_moved' "
    "WHEN $check_gate AND size(coalesce(f.erasing_ops, [])) > 0 THEN 'erasing_ops' "
    "WHEN q.resolved_episode_uuid IS NOT NULL THEN 'already_linked' "
    "WHEN NOT $uuid_is_claimed "
    "OR NOT coalesce($episode_uuid IN coalesce(q.reserved_twin_uuids, []), false) "
    "THEN 'uuid_not_reserved' "
    "ELSE null END AS veto"
)

LINK_CYPHER = (
    "MATCH (q:Episodic {uuid: $q_uuid}) MATCH (g:Episodic {uuid: $episode_uuid}) "
    "SET q.resolved_episode_uuid = $episode_uuid, g.menhir_memory_uuid = q.uuid, "
    "q.resolved_extraction_outcome = $outcome, "
    "q.resolved_policy_empty_reason = $policy_empty_reason, "
    "q.resolved_self_bound = $self_bound, "
    "g.ingest_graphiti_receipt_schema_version = $replay_schema_version, "
    "g.ingest_graphiti_replay_outcome = $replay_outcome, "
    # Dependency fingerprints (#469). The status says whether the request fields can be trusted:
    # complete (a count of 0 means none were made), incomplete or not_captured (fields null).
    "g.ingest_graphiti_request_digest_version = $request_digest_version, "
    "g.ingest_graphiti_request_log_status = $request_log_status, "
    "g.ingest_graphiti_causal_prefix_sha256 = $causal_prefix_sha256, "
    "g.ingest_graphiti_request_count = $request_count, "
    "g.ingest_graphiti_requests_sha256 = $requests_sha256, "
    "g.ingest_graphiti_request_models = $request_models, "
    "g.ingest_graphiti_embed_status = $embed_status, "
    "g.ingest_graphiti_embed_inputs_sha256 = $embed_inputs_sha256, "
    "g.ingest_graphiti_embed_vectors_sha256 = $embed_vectors_sha256 "
    "RETURN count(g) AS linked"
)

#: Replay capture (#469 Phase 2): assign the twin's ``publish_seq`` and stamp the candidate status
#: and universe digest. Runs after ``LOCK_CYPHER`` in the same transaction, so the namespace fence
#: node is write-locked and two publishes cannot read the same counter. Strictly increasing per
#: namespace (a rollback also undoes the counter); a twin that already has a seq keeps it.
PUBLISH_SEQ_CYPHER = (
    "MATCH (g:Episodic {uuid: $episode_uuid}) "
    "MERGE (f:EvidenceNamespaceFence {namespace_key: $namespace_key}) "
    "WITH f, g, g.ingest_graphiti_publish_seq AS kept, coalesce(f.publish_seq, 0) + 1 AS fresh "
    "WITH f, g, coalesce(kept, fresh) AS seq "
    "SET f.publish_seq = CASE WHEN seq > coalesce(f.publish_seq, 0) THEN seq ELSE f.publish_seq END, "
    "g.ingest_graphiti_publish_seq = seq, "
    "g.ingest_graphiti_candidate_status = $candidate_status, "
    "g.ingest_graphiti_universe_sha256 = $universe_sha256, "
    "g.ingest_graphiti_candidate_incomplete_reasons = $incomplete_reasons "
    "RETURN seq"
)

#: Native FalkorDBLite commit: one statement that bumps the namespace ``publish_seq`` and performs
#: the twin ``LINK`` sets, so the commit marker is last in ``after_write``. No ``datetime()``:
#: timestamps are passed as params via ``encode_instant``. The ``WITH`` clauses keep the aggregate
#: ``count(g)`` out of the same projection as the non-grouped ``seq``/fence/episode variables.
_PUBLISH_COMMIT_CYPHER_NATIVE = (
    "MATCH (q:Episodic {uuid: $q_uuid}) "
    "MATCH (g:Episodic {uuid: $episode_uuid}) "
    "MERGE (f:EvidenceNamespaceFence {namespace_key: $namespace_key}) "
    "WITH f, g, q, g.ingest_graphiti_publish_seq AS kept, coalesce(f.publish_seq, 0) + 1 AS fresh "
    "WITH f, g, q, coalesce(kept, fresh) AS seq "
    "SET f.publish_seq = CASE WHEN seq > coalesce(f.publish_seq, 0) THEN seq ELSE f.publish_seq END, "
    "g.ingest_graphiti_publish_seq = seq, "
    "g.ingest_graphiti_candidate_status = $candidate_status, "
    "g.ingest_graphiti_universe_sha256 = $universe_sha256, "
    "g.ingest_graphiti_candidate_incomplete_reasons = $incomplete_reasons, "
    "q.resolved_episode_uuid = $episode_uuid, g.menhir_memory_uuid = q.uuid, "
    "q.resolved_extraction_outcome = $outcome, "
    "q.resolved_policy_empty_reason = $policy_empty_reason, "
    "q.resolved_self_bound = $self_bound, "
    "g.ingest_graphiti_receipt_schema_version = $replay_schema_version, "
    "g.ingest_graphiti_replay_outcome = $replay_outcome, "
    # Dependency fingerprints (#469).
    "g.ingest_graphiti_request_digest_version = $request_digest_version, "
    "g.ingest_graphiti_request_log_status = $request_log_status, "
    "g.ingest_graphiti_causal_prefix_sha256 = $causal_prefix_sha256, "
    "g.ingest_graphiti_request_count = $request_count, "
    "g.ingest_graphiti_requests_sha256 = $requests_sha256, "
    "g.ingest_graphiti_request_models = $request_models, "
    "g.ingest_graphiti_embed_status = $embed_status, "
    "g.ingest_graphiti_embed_inputs_sha256 = $embed_inputs_sha256, "
    "g.ingest_graphiti_embed_vectors_sha256 = $embed_vectors_sha256 "
    "RETURN count(g) AS linked"
)

#: Replay capture, D0 (b): the publish records a ``pending_finalize`` receipt and the id of the
#: capture it ran under. Only the READY transaction can turn it into a reusable receipt.
PENDING_FINALIZE_CYPHER = (
    "MATCH (g:Episodic {uuid: $episode_uuid}) "
    "SET g.ingest_graphiti_replay_outcome = $replay_outcome, "
    "g.ingest_graphiti_replay_reason = $replay_reason, "
    "g.ingest_graphiti_pending_capture_id = $capture_id "
    "RETURN count(g) AS pending"
)

READ_CONTEXT_EPISODES_CYPHER = (
    "MATCH (g:Episodic {uuid: $episode_uuid}) "
    "UNWIND $targets AS target "
    "MATCH (p:Episodic {uuid: target.uuid}) WHERE p.uuid <> g.uuid "
    "MERGE (g)-[r:READ_CONTEXT {kind: 'previous_episode'}]->(p) "
    "ON CREATE SET r.created_at = datetime() "
    # position: the order Graphiti presented the prior episodes in (#469).
    "SET r.inferred = false, r.position = target.position "
    "RETURN count(r) AS written"
)

_READ_CONTEXT_EPISODES_CYPHER_NATIVE = READ_CONTEXT_EPISODES_CYPHER.replace(
    "r.created_at = datetime()", "r.created_at = $fence_now"
)

READ_CONTEXT_TURNS_CYPHER = (
    "MATCH (g:Episodic {uuid: $episode_uuid}) "
    "UNWIND $targets AS target_turn_id "
    "MATCH (t:TurnEvidence {turn_id: target_turn_id}) "
    "MERGE (g)-[r:READ_CONTEXT {kind: 'repair_turn'}]->(t) "
    "ON CREATE SET r.created_at = datetime() "
    "SET r.inferred = false "
    "RETURN count(r) AS written"
)

_READ_CONTEXT_TURNS_CYPHER_NATIVE = READ_CONTEXT_TURNS_CYPHER.replace(
    "r.created_at = datetime()", "r.created_at = $fence_now"
)

GATE_CYPHER = (
    "OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: $namespace_key}) "
    "RETURN coalesce(f.erasure_epoch, 0) AS epoch, "
    "size(coalesce(f.erasing_ops, [])) AS erasing_ops"
)

REQUEUE_CYPHER = (
    "MATCH (q:Episodic {uuid: $q_uuid}) "
    "WHERE q.processing_state = 'ENRICHING' AND q.processing_owner = $worker_id "
    f"AND {_INSTANT_OK} AND {marker_absent_for_param_cypher('q_uuid')} "
    # CF-324: back off 5s * 2^n, capped at 10 min; a fence veto never fails the episode.
    "WITH q, coalesce(toInteger(q.fenced_requeues), 0) AS n "
    "SET q.fenced_requeues = n + 1, q.processing_attempts = CASE WHEN coalesce(toInteger(q.processing_attempts), 0) > 0 "
    "THEN toInteger(q.processing_attempts) - 1 ELSE 0 END, "
    "q.processing_state = 'PENDING', q.processing_stage = 'queued', "
    "q.processing_substage = 'publish_fenced', q.processing_substage_started_at = datetime(), "
    "q.processing_owner = null, q.processing_lease_expires_at = null, "
    "q.processing_heartbeat_at = datetime(), q.processing_error = null, "
    "q.processing_llm_active_task = null, q.processing_llm_active_kind = null, "
    "q.processing_llm_active_model = null, q.processing_llm_active_endpoint = null, "
    "q.retry_after = datetime() + duration({seconds: CASE WHEN n >= 7 THEN 600 "
    "ELSE toInteger(5 * 2 ^ n) END}) "
    "RETURN count(q) AS requeued"
)

_REQUEUE_CYPHER_NATIVE = (
    "MATCH (q:Episodic {uuid: $q_uuid}) "
    "OPTIONAL MATCH (em:ErasureMarker {subject_uuid: $q_uuid}) "
    "WITH q, count(em) AS marker_cnt "
    "WHERE marker_cnt = 0 AND q.processing_state = 'ENRICHING' AND q.processing_owner = $worker_id "
    f"AND {_INSTANT_OK_NATIVE} "
    "WITH q, coalesce(toInteger(q.fenced_requeues), 0) AS n "
    "SET q.fenced_requeues = n + 1, q.processing_attempts = CASE WHEN coalesce(toInteger(q.processing_attempts), 0) > 0 "
    "THEN toInteger(q.processing_attempts) - 1 ELSE 0 END, "
    "q.processing_state = 'PENDING', q.processing_stage = 'queued', "
    "q.processing_substage = 'publish_fenced', q.processing_substage_started_at = $fence_now, "
    "q.processing_owner = null, q.processing_lease_expires_at = null, "
    "q.processing_heartbeat_at = $fence_now, q.processing_error = null, "
    "q.processing_llm_active_task = null, q.processing_llm_active_kind = null, "
    "q.processing_llm_active_model = null, q.processing_llm_active_endpoint = null, "
    "q.retry_after = $retry_after "
    "RETURN count(q) AS requeued"
)


def _is_falkor_tx(tx: Any) -> bool:
    """True for a FalkorDBLite repository or a transaction wrapping one (#1220: via cypher_dialect,
    not an import of ``falkor``, which sits in an import cycle with the shared repositories)."""
    return dialect_for(tx).native or dialect_for(getattr(tx, "_falkor_repo", None)).native


def _refuse_uncomposed(tx: object) -> None:
    """A Falkor publish hook outside the composed command would write statement by statement."""
    if _is_falkor_tx(tx):
        raise FalkorPublishNotComposed(
            "a fenced Falkor publish must run through the Falkor session's one composed command"
        )


def _claim_params_for(claim: ClaimFence, *, native: bool) -> dict[str, Any]:
    params = _claim_params(claim)
    if native and params.get("claim_started_at") is not None:
        params["claim_started_at"] = encode_instant(params["claim_started_at"])
    return params


# --------------------------------------------------------------------------- helpers
async def _tx_run(
    tx: Any, query: str, params: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Run ``query`` on either transaction flavour and return plain row dicts.

    * Menhir's sync ``Neo4jTransaction``: ``tx.execute(query, params)``.
    * The fork's async neo4j transaction: ``await tx.run(query, **params)`` then
      ``await result.data()``.
    """
    params = params or {}
    capture = publish_capture_of(tx)
    if capture is not None:
        # A fenced Falkor publish is composed into one command: record the write; its rows are
        # not known yet, and reading them fails closed.
        capture.capture(query, params)
        return DeferredRows()  # type: ignore[return-value]
    execute = getattr(tx, "execute", None)
    if callable(execute):
        return [dict(row) for row in execute(query, params)]
    result = tx.run(query, **params)
    if inspect.isawaitable(result):
        result = await result
    data = result.data()
    if inspect.isawaitable(data):
        data = await data
    return [dict(row) for row in data]


def _claim_params(claim: ClaimFence) -> dict[str, Any]:
    return {
        "q_uuid": claim.q_uuid,
        "worker_id": claim.worker_id,
        "claim_started_at": claim.claim_started_at,
        "namespace_key": claim.namespace_key,
    }


def _lock_params(claim: ClaimFence) -> dict[str, Any]:
    return {**_claim_params(claim), "fence_nonce": uuid4().hex}


def _node_fence_key(neo4j: FalkorLiteRepository, q_uuid: str) -> str | None:
    """The queue node's stored fence key, or None when the queue node does not exist."""
    rows = neo4j.execute(
        "MATCH (q:Episodic {uuid: $q_uuid}) "
        "RETURN " + fence_key_cypher('q') + " AS node_key "
        "LIMIT 1",
        {"q_uuid": q_uuid},
    )
    if not rows:
        return None
    return rows[0].get("node_key")


def claim_lock_key(neo4j: FalkorLiteRepository, claim: ClaimFence, *, error: type[Exception]) -> str:
    """The fence key of the claim's queue node, validated against the claim's namespace key.

    The key always comes from the queue node, never from the claim and never from a
    ``"default"`` fallback. Raises ``error`` with ``queue_node_missing``, ``claim_namespace_blank``
    or ``namespace_mismatch`` when the claim cannot be locked.
    """
    node_key = _node_fence_key(neo4j, claim.q_uuid)
    if node_key is None:
        raise error("queue_node_missing")
    claim_key = str(claim.namespace_key or "").strip()
    if not claim_key:
        raise error("claim_namespace_blank")
    if node_key != claim_key:
        raise error("namespace_mismatch")
    return node_key


def _failed_check(
    row: dict[str, Any] | None,
    claim: ClaimFence,
    gate: GateFence | None,
    *,
    episode_uuid: str | None = None,
    publish: bool = False,
) -> str | None:
    """The name of the first failed check, or None. Pure."""
    if row is None or not row.get("q_found"):
        return "queue_node_missing"
    if not str(claim.namespace_key or "").strip():
        return "claim_namespace_blank"
    if row.get("node_key") != claim.namespace_key:
        return "namespace_mismatch"
    if row.get("state") != "ENRICHING":
        return "not_enriching"
    if row.get("owner") != claim.worker_id:
        return "owner_changed"
    if not row.get("instant_ok"):
        return "claim_instant_changed"
    if not row.get("no_marker"):
        return "erasure_marker"
    if gate is not None:
        if int(row.get("epoch") or 0) != int(gate.epoch):
            return "epoch_moved"
        if int(row.get("erasing_ops") or 0) > 0:
            return "erasing_ops"
    if publish:
        if row.get("resolved") is not None:
            return "already_linked"
        reserved = list(row.get("reserved") or [])
        if episode_uuid != claim.reserved_twin_uuid or episode_uuid not in reserved:
            return "uuid_not_reserved"
    return None


def publish_guard_params(
    claim: ClaimFence, gate: GateFence | None, episode_uuid: str | None
) -> dict[str, object]:
    """Parameters of ``PUBLISH_GUARD_CYPHER_NATIVE``, in the order ``_failed_check`` uses."""
    return {
        **_claim_params_for(claim, native=True),
        "claim_namespace_blank": not str(claim.namespace_key or "").strip(),
        "check_gate": gate is not None,
        "gate_epoch": int(gate.epoch) if gate is not None else 0,
        "episode_uuid": episode_uuid,
        "uuid_is_claimed": episode_uuid is not None and episode_uuid == claim.reserved_twin_uuid,
    }


def read_gate_fence(neo4j: Any, namespace_key: str) -> GateFence:
    """The namespace's ``erasure_epoch`` and open-erase count (both 0 when it has no fence yet)."""
    return gate_from_rows(neo4j.execute(GATE_CYPHER, params={"namespace_key": namespace_key}))


def gate_from_rows(rows: Sequence[Mapping[str, Any]]) -> GateFence:
    """The answer of ``GATE_CYPHER``."""
    row = dict(rows[0]) if rows else {}
    return GateFence(
        epoch=int(row.get("epoch") or 0), erasing_ops=int(row.get("erasing_ops") or 0)
    )


# --------------------------------------------------------------------------- publish fence
class MenhirPublishFence:
    """G-publish: the fork's ``PublishFence`` implementation (see module docstring)."""

    def __init__(
        self,
        claim: ClaimFence,
        gate: GateFence,
        *,
        after_write_extras: Sequence[AfterWriteExtra] = (),
        repair_turn_ids_provider: Callable[[], Iterable[str]] | None = None,
        extraction_outcome_provider: ExtractionOutcomeProvider | None = None,
        request_log: GraphitiRequestLog | None = None,
        candidate_capture: CandidateCapture | None = None,
    ) -> None:
        self.claim = claim
        self.request_log = request_log
        self.candidate_capture = candidate_capture
        self.gate = gate
        self.after_write_extras = tuple(after_write_extras)
        self.repair_turn_ids_provider = repair_turn_ids_provider
        self.extraction_outcome_provider = extraction_outcome_provider

    def with_extras(self, *extras: AfterWriteExtra) -> MenhirPublishFence:
        """A copy with ``extras`` appended; the original is not mutated."""
        return MenhirPublishFence(
            self.claim,
            self.gate,
            after_write_extras=(*self.after_write_extras, *extras),
            repair_turn_ids_provider=self.repair_turn_ids_provider,
            extraction_outcome_provider=self.extraction_outcome_provider,
            request_log=self.request_log,
            candidate_capture=self.candidate_capture,
        )

    async def before_write(
        self,
        tx: Any,
        *,
        episode_uuid: str,
        previous_episode_uuids: Sequence[str],
    ) -> None:
        claim = self.claim
        capture = publish_capture_of(tx)
        if capture is not None:
            capture.plan.guard(
                PUBLISH_GUARD_CYPHER_NATIVE, publish_guard_params(claim, self.gate, episode_uuid)
            )
            capture.fenced = True
            return
        _refuse_uncomposed(tx)
        await _tx_run(tx, LOCK_CYPHER, _lock_params(claim))
        rows = await _tx_run(tx, RECHECK_CYPHER, _claim_params_for(claim, native=False))
        reason = _failed_check(
            rows[0] if rows else None,
            claim,
            self.gate,
            episode_uuid=episode_uuid,
            publish=True,
        )
        if reason is not None:
            raise PublishFenced(reason)

    async def after_write(
        self,
        tx: Any,
        *,
        episode_uuid: str,
        entity_node_uuids: Sequence[str],
        entity_edge_uuids: Sequence[str],
        previous_episode_uuids: Sequence[str],
    ) -> None:
        """G-finished: link the twin and stamp replay capture state.

        Neo4j runs these statements in the publish transaction, so their order is irrelevant: any
        raise rolls the whole transaction back. A fenced Falkor publish adds them to its one
        composed command instead (``_after_write_composed``), with the commit marker last.
        """
        capture = publish_capture_of(tx)
        if capture is not None:
            await self._after_write_composed(
                capture,
                episode_uuid=episode_uuid,
                entity_node_uuids=entity_node_uuids,
                entity_edge_uuids=entity_edge_uuids,
                previous_episode_uuids=previous_episode_uuids,
            )
            return
        _refuse_uncomposed(tx)
        link_params = self._link_params(episode_uuid, entity_node_uuids, entity_edge_uuids, previous_episode_uuids)
        linked = await _tx_run(tx, LINK_CYPHER, link_params)
        if not linked or not int(linked[0].get("linked") or 0):
            raise PublishFenced("link_target_missing")
        universe = self._checked_universe(previous_episode_uuids)
        if universe is not None:
            seq_rows = await _tx_run(
                tx, PUBLISH_SEQ_CYPHER, self._seq_params(episode_uuid, universe)
            )
            if not seq_rows:
                raise PublishFenced("link_target_missing")
            pending_rows = await _tx_run(
                tx, PENDING_FINALIZE_CYPHER, self._pending_params(episode_uuid, link_params)
            )
            if not pending_rows or not int(pending_rows[0].get("pending") or 0):
                raise PublishFenced("link_target_missing")
        previous = _ordered_targets(previous_episode_uuids)
        if previous:
            await _tx_run(
                tx, READ_CONTEXT_EPISODES_CYPHER, {"episode_uuid": episode_uuid, "targets": previous}
            )
        repair = self._repair_targets()
        if repair:
            await _tx_run(
                tx, READ_CONTEXT_TURNS_CYPHER, {"episode_uuid": episode_uuid, "targets": repair}
            )
        for extra in self.after_write_extras:
            await extra(
                tx, episode_uuid=episode_uuid, entity_edge_uuids=list(entity_edge_uuids)
            )

    async def _after_write_composed(
        self,
        capture: PublishCapture,
        *,
        episode_uuid: str,
        entity_node_uuids: Sequence[str],
        entity_edge_uuids: Sequence[str],
        previous_episode_uuids: Sequence[str],
    ) -> None:
        """The Falkor half of ``after_write``: steps of the one composed publish command.

        The pending-finalize and commit counts are postconditions: when either matches nothing
        the server rolls the whole command back and the session raises ``link_target_missing``.
        Python-only checks (replay) raise here, before anything is sent.
        """
        capture.note_size(entity_nodes=len(entity_node_uuids), entity_edges=len(entity_edge_uuids))
        plan = capture.plan
        link_params = self._link_params(episode_uuid, entity_node_uuids, entity_edge_uuids, previous_episode_uuids)
        universe = self._checked_universe(previous_episode_uuids)
        if universe is not None:
            plan.write(
                PENDING_FINALIZE_CYPHER, self._pending_params(episode_uuid, link_params),
                label="pending_finalize", at_least=1, failure="link_target_missing",
            )
        now = {"fence_now": encode_instant(datetime.now(UTC))}
        previous = _ordered_targets(previous_episode_uuids)
        if previous:
            plan.write(
                _READ_CONTEXT_EPISODES_CYPHER_NATIVE,
                {"episode_uuid": episode_uuid, "targets": previous, **now},
                label="read_context_episodes",
            )
        repair = self._repair_targets()
        if repair:
            plan.write(
                _READ_CONTEXT_TURNS_CYPHER_NATIVE,
                {"episode_uuid": episode_uuid, "targets": repair, **now},
                label="read_context_turns",
            )
        for extra in self.after_write_extras:
            await extra(
                capture, episode_uuid=episode_uuid, entity_edge_uuids=list(entity_edge_uuids)
            )
        if universe is not None:
            commit, commit_params = _PUBLISH_COMMIT_CYPHER_NATIVE, {
                **link_params, **self._seq_params(episode_uuid, universe),
            }
        else:
            commit, commit_params = LINK_CYPHER, link_params
        plan.write(commit, commit_params, label="commit", at_least=1, failure="link_target_missing")

    def _link_params(
        self,
        episode_uuid: str,
        entity_node_uuids: Sequence[str],
        entity_edge_uuids: Sequence[str],
        previous_episode_uuids: Sequence[str],
    ) -> dict[str, object]:
        outcome = self._link_outcome(entity_node_uuids, entity_edge_uuids)
        # A committed twin is publication evidence. Even with an extraction decision, this
        # boundary has no accepted observation artifact or proof of the candidate universe.
        capture = BlockedOutcome(
            outcome="failed" if outcome["outcome"] == LINK_OUTCOME_COLLAPSED else "unavailable"
        )
        return {
            "q_uuid": self.claim.q_uuid,
            "episode_uuid": episode_uuid,
            **outcome,
            "replay_schema_version": GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
            "replay_outcome": capture.outcome,
            **_dependency_fingerprints(previous_episode_uuids, self.request_log),
        }

    def _checked_universe(self, previous_episode_uuids: Sequence[str]) -> dict[str, Any] | None:
        """The candidate universe summary, after the replay checks; None without a capture."""
        if self.candidate_capture is None and active_replay_context() is not None:
            # A replay without a capture cannot run point 1, so it must not publish.
            raise active_replay_context().note_divergence("candidates", "replay_without_capture")
        if self.candidate_capture is None:
            return None
        universe = self.candidate_capture.summary()
        replay = active_replay_context()
        if replay is not None:
            # Verification point 1, where the source stamped its digest; a raise rolls back.
            from menhir.infrastructure.graphiti_receipt_fields import CANDIDATE_SCOPE

            replay.check_universe(
                "add_episode", universe["universe_sha256"], CANDIDATE_SCOPE,
                causal_prefix_sha256(previous_episode_uuids),
            )
        return universe

    def _seq_params(self, episode_uuid: str, universe: Mapping[str, Any]) -> dict[str, object]:
        return {
            "episode_uuid": episode_uuid,
            "namespace_key": self.claim.namespace_key,
            "candidate_status": universe["status"],
            "universe_sha256": universe["universe_sha256"],
            # Code-defined reason slugs, never content; null unless incomplete.
            "incomplete_reasons": universe["incomplete_reasons"] or None,
        }

    def _pending_params(self, episode_uuid: str, link_params: Mapping[str, object]) -> dict[str, object]:
        pending = BlockedOutcome(
            outcome=str(link_params["replay_outcome"]),
            reason=None if link_params["replay_outcome"] == "failed" else PENDING_FINALIZE,
        )
        return {
            "episode_uuid": episode_uuid,
            "replay_outcome": pending.outcome,
            "replay_reason": pending.reason,
            "capture_id": self.candidate_capture.capture_id if self.candidate_capture else None,
        }

    def _repair_targets(self) -> list[str]:
        provider = self.repair_turn_ids_provider
        return sorted({str(t) for t in (provider() if provider is not None else ()) if t})

    def _link_outcome(
        self, entity_node_uuids: Sequence[str], entity_edge_uuids: Sequence[str]
    ) -> dict[str, Any]:
        """The extraction outcome stored with the link (#905). Without a provider only a written
        artifact is known to be a completion; an empty publish records no outcome."""
        provider = self.extraction_outcome_provider
        if provider is not None:
            got = dict(provider(entity_node_uuids, entity_edge_uuids) or {})
        elif entity_node_uuids or entity_edge_uuids:
            got = {"outcome": LINK_OUTCOME_EXTRACTED}
        else:
            got = {}
        return {
            "outcome": got.get("outcome"),
            "policy_empty_reason": got.get("policy_empty_reason"),
            "self_bound": bool(got.get("self_bound")),
        }


def _ordered_targets(previous_episode_uuids: Sequence[str]) -> list[dict[str, Any]]:
    """Prior episodes in presentation order, first occurrence wins, with their position."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for raw in previous_episode_uuids:
        uuid = str(raw or "")
        if uuid and uuid not in seen:
            seen.add(uuid)
            out.append({"uuid": uuid, "position": len(out)})
    return out


def _dependency_fingerprints(
    previous_episode_uuids: Sequence[str], log: GraphitiRequestLog | None
) -> dict[str, Any]:
    """Link-statement params for the twin's dependency fingerprints (#469)."""
    summary = log.summary() if log is not None else None
    return {
        "request_digest_version": GRAPHITI_REQUEST_DIGEST_VERSION,
        "request_log_status": summary["status"] if summary else LOG_NOT_CAPTURED,
        "causal_prefix_sha256": causal_prefix_sha256(
            [str(u) for u in previous_episode_uuids if u]
        ),
        "request_count": summary["request_count"] if summary else None,
        "requests_sha256": summary["requests_sha256"] if summary else None,
        "request_models": summary["models"] if summary else None,
        "embed_status": summary["embed_status"] if summary else LOG_NOT_CAPTURED,
        "embed_inputs_sha256": summary["embed_inputs_sha256"] if summary else None,
        "embed_vectors_sha256": summary["embed_vectors_sha256"] if summary else None,
    }


# --------------------------------------------------------------------------- G-fenced
def run_fenced(
    neo4j: Any,
    claim: ClaimFence,
    gate: GateFence | None,
    statements: Iterable[tuple[str, dict[str, Any]]],
) -> list[list[dict[str, Any]]]:
    """Run ``statements`` in one write transaction after locking and re-checking the claim.

    Same checks as G-publish minus the resolved/reservation ones; the epoch and ``erasing_ops``
    checks apply only when ``gate`` is given (writes before gate entry carry no foreign reads).
    Raises ``FenceLost``; nothing is written then. Returns each statement's rows.
    """
    warn_if_on_event_loop("run_fenced")
    prepared = [(query, dict(params or {})) for query, params in statements]

    if dialect_for(neo4j).native:
        key = claim_lock_key(neo4j, claim, error=FenceLost)
        with neo4j.fence_locks.hold([key]):
            rows = neo4j.execute(_RECHECK_CYPHER_NATIVE, _claim_params_for(claim, native=True))
            reason = _failed_check(rows[0] if rows else None, claim, gate)
            if reason is not None:
                raise FenceLost(reason)
            return [list(neo4j.execute(query, params)) for query, params in prepared]

    def work(tx: Any) -> list[list[dict[str, Any]]]:
        tx.execute(LOCK_CYPHER, _lock_params(claim))
        rows = tx.execute(RECHECK_CYPHER, _claim_params(claim))
        reason = _failed_check(rows[0] if rows else None, claim, gate)
        if reason is not None:
            raise FenceLost(reason)
        return [list(tx.execute(query, params)) for query, params in prepared]

    return neo4j.execute_write(work)


class _TxExecutor:
    """``neo4j.execute``-shaped view of a transaction, for writers that issue their own statements."""

    def __init__(self, tx: Any, *, forward_timeout: bool = False) -> None:
        # ``forward_timeout`` is for a ``tx`` that is the repository itself (the FalkorDB paths).
        # A Neo4j transaction's budget is set by ``execute_write``, never per statement here.
        self._tx = tx
        self._forward_timeout = forward_timeout

    def execute(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
        **_kw: Any,
    ) -> list[Any]:
        if self._forward_timeout and timeout_s is not None:
            return list(self._tx.execute(query, dict(params or {}), timeout_s=timeout_s))
        return list(self._tx.execute(query, dict(params or {})))


def run_fenced_call(
    neo4j: Any, claim: ClaimFence, gate: GateFence | None, call: Callable[[Any], Any]
) -> Any:
    """``run_fenced`` for a writer that builds its own statements (R2 CF-337).

    ``call(executor)`` runs inside the same write transaction, after the lock and re-check; the
    executor has ``neo4j.execute``'s shape. Raises ``FenceLost``; nothing is written then.
    """
    warn_if_on_event_loop("run_fenced_call")

    if dialect_for(neo4j).native:
        key = claim_lock_key(neo4j, claim, error=FenceLost)
        with neo4j.fence_locks.hold([key]):
            rows = neo4j.execute(_RECHECK_CYPHER_NATIVE, _claim_params_for(claim, native=True))
            reason = _failed_check(rows[0] if rows else None, claim, gate)
            if reason is not None:
                raise FenceLost(reason)
            return call(_TxExecutor(neo4j, forward_timeout=True))

    def work(tx: Any) -> Any:
        tx.execute(LOCK_CYPHER, _lock_params(claim))
        rows = tx.execute(RECHECK_CYPHER, _claim_params(claim))
        reason = _failed_check(rows[0] if rows else None, claim, gate)
        if reason is not None:
            raise FenceLost(reason)
        return call(_TxExecutor(tx))

    return neo4j.execute_write(work)


def check_fence(neo4j: Any, claim: ClaimFence, gate: GateFence | None) -> None:
    """Read-only G-fenced check for steps that cannot join one transaction. Raises ``FenceLost``."""
    native = dialect_for(neo4j).native
    rows = neo4j.execute(
        _RECHECK_CYPHER_NATIVE if native else RECHECK_CYPHER,
        params=_claim_params_for(claim, native=native),
    )
    reason = _failed_check(rows[0] if rows else None, claim, gate)
    if reason is not None:
        raise FenceLost(reason)


def requeue_fenced(neo4j: Any, claim: ClaimFence, reason: str = "") -> bool:
    """Undo a fenced attempt: back to PENDING, attempt refunded, retry after 5s * 2^n.

    n counts prior fenced requeues (``q.fenced_requeues``); the delay is capped at 10 min.

    Erase-safe: the claim is locked and re-checked before any state is mutated. A refusal returns
    False and mutates nothing (the write transaction is rolled back for Neo4j; the native path
    returns before the requeue statement). With an erase marker on the queue node, a namespace
    mismatch or a lost claim nothing is written and False is returned. In-flight ``erasing_ops``
    do not refuse: a requeue writes no content and releases the claim, which lets the erase
    proceed. Logs a ``publish_fenced`` lifecycle event either way.
    """
    warn_if_on_event_loop("requeue_fenced")
    if dialect_for(neo4j).native:
        try:
            key = claim_lock_key(neo4j, claim, error=FenceLost)
        except FenceLost:
            _log_publish_fenced(claim, reason, "silent")
            return False
        with neo4j.fence_locks.hold([key]):
            rows = neo4j.execute(
                _RECHECK_CYPHER_NATIVE, _claim_params_for(claim, native=True)
            )
            row = dict(rows[0]) if rows else {}
            # erasing_ops is deliberately not a refusal: a requeue writes no content and releases
            # the claim, so an in-flight erase may proceed (CF-324, test_erasure_r0_online).
            refuse = _failed_check(row, claim, None)
            if refuse is not None:
                _log_publish_fenced(claim, refuse, "silent")
                return False
            prior = neo4j.execute(
                "MATCH (q:Episodic {uuid: $q_uuid}) RETURN coalesce(toInteger(q.fenced_requeues), 0) AS n",
                {"q_uuid": claim.q_uuid},
            )
            n = int(prior[0].get("n") or 0) if prior else 0
            delay_s = 600 if n >= 7 else int(5 * (2**n))
            now = datetime.now(UTC)
            rows = neo4j.execute(
                _REQUEUE_CYPHER_NATIVE,
                {
                    **_claim_params_for(claim, native=True),
                    "fence_now": encode_instant(now),
                    "retry_after": encode_instant(now + timedelta(seconds=delay_s)),
                },
            )
            requeued = bool(rows and int(rows[0].get("requeued") or 0) > 0)
        _log_publish_fenced(claim, reason, "requeued" if requeued else "silent")
        return requeued

    def work(tx: Any) -> bool:
        lock_rows = tx.execute(LOCK_CYPHER, _lock_params(claim))
        if not lock_rows:
            raise FenceLost("queue_node_missing")
        rows = tx.execute(RECHECK_CYPHER, _claim_params(claim))
        row = dict(rows[0]) if rows else {}
        # erasing_ops is deliberately not a refusal (see the native branch).
        refuse = _failed_check(row, claim, None)
        if refuse is not None:
            raise FenceLost(refuse)
        rows = tx.execute(REQUEUE_CYPHER, _claim_params(claim))
        return bool(rows and int(rows[0].get("requeued") or 0) > 0)

    try:
        requeued = neo4j.execute_write(work)
    except FenceLost as refused:
        _log_publish_fenced(claim, refused.reason, "silent")
        return False
    _log_publish_fenced(claim, reason, "requeued" if requeued else "silent")
    return requeued


# --------------------------------------------------------------------------- G-copy
class NewText(Enum):
    """The one-member type of ``NEW_TEXT``."""

    NEW_TEXT = "new_text"


#: ``read_epoch`` for a first write of new text: there is no earlier epoch to compare.
NEW_TEXT = NewText.NEW_TEXT


class CopyFenced(Exception):
    """A text copy was refused by G-copy; ``reason`` names the failed check. Nothing was written."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def refuse_if_gate_moved(gate: GateFence, read_epoch: int | None) -> None:
    """Raise ``CopyFenced`` when an erase is open, or ran since ``read_epoch`` was read (skipped
    when None). Also asked before text read at that epoch is sent to a model or embedder."""
    if gate.erasing_ops:
        raise CopyFenced("erasing_ops")
    if read_epoch is not None and gate.epoch != read_epoch:
        raise CopyFenced("epoch_moved")


#: G-copy statement 2: re-read under the fence lock. ``$sources`` are the uuids the copier read.
COPY_RECHECK_CYPHER = (
    "MATCH (f:EvidenceNamespaceFence {namespace_key: $namespace_key}) "
    "RETURN coalesce(f.erasure_epoch, 0) AS epoch, "
    "size(coalesce(f.erasing_ops, [])) AS erasing_ops, "
    "[u IN $sources WHERE EXISTS { MATCH (:ErasureMarker {subject_uuid: u}) }] AS marked"
)


def read_copy_epoch(neo4j: Any, namespace_key: str) -> int:
    """The epoch a copier must read together with its sources (0 when the fence does not exist)."""
    return read_gate_fence(neo4j, namespace_key).epoch


#: Fence key of the node a key-less G-copy writes (``execute_copy_fenced(key_from_uuid=...)``).
COPY_NODE_KEY_CYPHER = (
    f"MATCH (n:Entity {{uuid: $uuid}}) RETURN {fence_key_cypher('n')} AS fence_key LIMIT 1"
)


#: Admission reads for recorded retry keys and flagged items; the same text on both engines.
COPY_ERASED_KEY_CYPHER = (
    f"MATCH (k:{ERASED_RETRY_KEY_LABEL}) WHERE k.record_key IN $record_keys "
    "RETURN count(k) AS erased"
)
COPY_FLAGGED_CYPHER = (
    "MATCH (n:Entity) WHERE n.uuid IN $flag_uuids AND coalesce(n['rederive_pending'], false) "
    "RETURN count(n) AS flagged"
)


_COPY_RECHECK_CYPHER_NATIVE = (
    "OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: $namespace_key}) "
    "OPTIONAL MATCH (em:ErasureMarker) WHERE em.subject_uuid IN $sources "
    "RETURN coalesce(f.erasure_epoch, 0) AS epoch, "
    "size(coalesce(f.erasing_ops, [])) AS erasing_ops, "
    "collect(DISTINCT em.subject_uuid) AS marked"
)


_REVOKED_WAITING_FOR_FENCE = (
    "ownership was lost while waiting for the fence lock; refusing to write"
)


@dataclass(frozen=True)
class _CopyAdmission:
    """What one G-copy checks. The write and its read-only forecast both use it."""

    namespace_key: str | None
    read_epoch: int | NewText
    key_from_uuid: str | None
    marker_uuids: list[str]
    flag_uuids: list[str]
    record_keys: list[str]

    @classmethod
    def build(
        cls,
        namespace_key: str | None,
        read_epoch: int | NewText,
        source_uuids: Iterable[str],
        *,
        key_from_uuid: str | None,
        anchor_uuids: Iterable[str],
        retry_keys: Iterable[tuple[str, str]] = (),
        check_flags: bool = True,
    ) -> _CopyAdmission:
        if read_epoch is not NEW_TEXT and (
            not isinstance(read_epoch, int) or isinstance(read_epoch, bool)
        ):
            raise TypeError("read_epoch must be the int read with the sources, or NEW_TEXT")
        # Materialized here: a transaction body can run twice and must see the same lists.
        sources = {str(u) for u in source_uuids if u}
        flag_uuids: list[str] = []
        if check_flags:
            flag_uuids = sorted(sources | ({str(key_from_uuid)} if key_from_uuid else set()))
        return cls(
            namespace_key=namespace_key,
            read_epoch=read_epoch,
            key_from_uuid=key_from_uuid,
            marker_uuids=sorted(sources | {str(u) for u in anchor_uuids if u}),
            flag_uuids=flag_uuids,
            record_keys=sorted({erased_record_key(kind, stored) for kind, stored in retry_keys}),
        )

    def key(self, execute: Callable[[str, dict[str, Any]], Any]) -> str:
        explicit_key = str(self.namespace_key or "").strip()
        if self.key_from_uuid:
            found = execute(COPY_NODE_KEY_CYPHER, {"uuid": self.key_from_uuid})
            row = dict(found[0]) if found else {}
            entity_key = row.get("fence_key")
            if entity_key is None:
                raise CopyFenced("key_node_missing")
            entity_key = str(entity_key)
            if explicit_key and explicit_key != entity_key:
                raise CopyFenced("key_mismatch")
            return entity_key
        if explicit_key:
            return explicit_key
        raise CopyFenced("key_node_missing")

    def refusal(
        self, execute: Callable[[str, dict[str, Any]], Any], recheck_cypher: str, key: str
    ) -> CopyFenced | None:
        """The first failed check, unraised, or None."""
        rows = execute(recheck_cypher, {"namespace_key": key, "sources": self.marker_uuids})
        row = dict(rows[0]) if rows else {}
        if self.read_epoch is not NEW_TEXT and int(row.get("epoch") or 0) != self.read_epoch:
            return CopyFenced("epoch_moved")
        if int(row.get("erasing_ops") or 0) > 0:
            return CopyFenced("erasing_ops")
        if row.get("marked"):
            return CopyFenced("source_marked")
        if self.record_keys:
            found = execute(COPY_ERASED_KEY_CYPHER, {"record_keys": self.record_keys})
            if found and int(dict(found[0]).get("erased") or 0) > 0:
                return CopyFenced("retry_key_erased")
        if self.flag_uuids:
            found = execute(COPY_FLAGGED_CYPHER, {"flag_uuids": self.flag_uuids})
            if found and int(dict(found[0]).get("flagged") or 0) > 0:
                return CopyFenced("source_rederive_pending")
        return None


class _Reader(Protocol):
    """A repository that can run a read."""

    def execute(self, query: str, params: dict[str, object] | None = ...) -> list: ...


def copy_refusal(
    neo4j: _Reader,
    namespace_key: str | None,
    read_epoch: int | NewText,
    source_uuids: Iterable[str],
    *,
    key_from_uuid: str | None = None,
    anchor_uuids: Iterable[str] = (),
) -> str | None:
    """Why ``execute_copy_fenced`` would refuse this write now, or None. Reads only.

    A forecast without the fence lock: the locked check at the write stays the only authorization.
    """
    admission = _CopyAdmission.build(
        namespace_key,
        read_epoch,
        source_uuids,
        key_from_uuid=key_from_uuid,
        anchor_uuids=anchor_uuids,
    )
    try:
        key = admission.key(neo4j.execute)
    except CopyFenced as refused:
        return refused.reason
    # No lock statement has created the fence node here, so both engines use the OPTIONAL MATCH
    # form: a marker must be seen in a namespace that has no fence yet.
    refused = admission.refusal(neo4j.execute, _COPY_RECHECK_CYPHER_NATIVE, key)
    return None if refused is None else refused.reason


def execute_copy_fenced(
    neo4j: Any,
    namespace_key: str | None,
    read_epoch: int | NewText,
    source_uuids: Iterable[str],
    work: Callable[[Any], Any],
    *,
    key_from_uuid: str | None = None,
    anchor_uuids: Iterable[str] = (),
    retry_keys: Iterable[tuple[str, str]] = (),
    repairs_flagged: bool = False,
    timeout_s: float | None = None,
) -> Any:
    """The write admission (ADR 0028 decision 1): run ``work`` only if no erase forbids it.

    ``read_epoch`` is the namespace epoch the writer read with its sources, or ``NEW_TEXT`` for a
    first write of new text. Anything else raises ``TypeError`` before any lock or statement.
    ``source_uuids`` name the items whose text is read or written: each needs no ErasureMarker and
    no ``rederive_pending`` flag. ``key_from_uuid`` must not carry the flag either.
    ``anchor_uuids`` are items whose erasable text the write does not copy, so only the marker
    refuses them. ``retry_keys`` are ``(key_type, stored_key)`` pairs that
    no erase may have recorded. ``repairs_flagged=True`` skips the flag check and is for the
    re-derive job only. The flag check covers ``:Entity`` nodes; relationship facts come in ADR
    step 3.

    The fence key is ``namespace_key``, or else the key of the Entity ``key_from_uuid``; a missing
    key or Entity raises ``CopyFenced("key_node_missing")`` and two keys that differ raise
    ``CopyFenced("key_mismatch")``. There is no ``"default"`` fallback.

    The fence is locked, checked and written in one transaction (Neo4j) or one ``hold``
    (FalkorDB). A seal takes the same lock, so it either precedes the checks and refuses the write,
    or follows the commit and its closure sees the written text. Raises ``CopyFenced`` with the
    first failed check: ``epoch_moved``, ``erasing_ops``, ``source_marked``, ``retry_key_erased``,
    ``source_rederive_pending``. Returns ``work``'s result. ``execute_write`` may re-run ``work``
    on a transient error, so it must be idempotent.

    After the checks and before ``work``, a saga writer whose claim was lost while it waited for the
    lock raises ``SagaOwnershipRevoked``. ``timeout_s`` bounds the whole Neo4j transaction, so
    ``work`` may pass an equal or narrower budget to its statements; on FalkorDB the budget is the
    one each statement passes to the executor.
    """
    admission = _CopyAdmission.build(
        namespace_key,
        read_epoch,
        source_uuids,
        key_from_uuid=key_from_uuid,
        anchor_uuids=anchor_uuids,
        retry_keys=retry_keys,
        check_flags=not repairs_flagged,
    )
    warn_if_on_event_loop("execute_copy_fenced")

    def _admit(
        execute: Callable[[str, dict[str, Any]], Any], recheck_cypher: str, key: str
    ) -> None:
        """Every check, after the fence lock; both engines run exactly this."""
        refused = admission.refusal(execute, recheck_cypher, key)
        if refused is not None:
            raise refused
        raise_if_revoked(_REVOKED_WAITING_FOR_FENCE)

    if dialect_for(neo4j).native:
        key = admission.key(neo4j.execute)
        with neo4j.fence_locks.hold([key]):
            _admit(neo4j.execute, _COPY_RECHECK_CYPHER_NATIVE, key)
            return work(_TxExecutor(neo4j, forward_timeout=True))

    def tx_work(tx: Any) -> Any:
        key = admission.key(tx.execute)
        tx.execute(fence_lock_cypher("$namespace_key"), {
            "namespace_key": key, "fence_nonce": uuid4().hex,
        })
        _admit(tx.execute, COPY_RECHECK_CYPHER, key)
        return work(tx)

    return neo4j.execute_write(
        tx_work, **({} if timeout_s is None else {"timeout_s": timeout_s})
    )


def _log_publish_fenced(claim: ClaimFence, reason: str, state: str) -> None:
    logger.info(
        "publish_fenced episode=%s reason=%s outcome=%s", claim.q_uuid, reason, state
    )
    try:
        from menhir.infrastructure.telemetry import record_lifecycle_event

        record_lifecycle_event(
            component="publish_fence",
            event="publish_fenced",
            state=state,
            episode_uuid=claim.q_uuid,
            details={"reason": reason, "worker_id": claim.worker_id},
        )
    except Exception:  # telemetry is advisory
        logger.debug("publish_fenced telemetry failed", exc_info=True)
