"""Ready, verbatim-skipped, and store-only transitions.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

from datetime import (
    UTC,
    datetime,
)
from typing import Any

from menhir.domain.graphiti_coverage_receipt import (
    GraphitiCoverageReceipt,
    coverage_params,
    coverage_set_clauses,
)
from menhir.domain.graphiti_replay_receipt import (
    CONTEXT_TWIN_FIELDS,
    FINALIZE_INTERRUPTED,
    REUSABLE_TWIN_FIELDS,
)
from menhir.domain.ingest import EXTRACTION_MODE_STORE_ONLY
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    EPISODE_NOT_MARKED,
    Cypher,
)
from menhir.infrastructure.episode_lifecycle_core import (
    _NOT_OWNER_REASONS,
    _READY_QUEUE_CYPHER_NATIVE,
    _READY_TWIN_READ_CYPHER_NATIVE,
    READY_QUEUE_CYPHER,
    READY_TWIN_READ_CYPHER,
    _ready_twin_cypher,
)
from menhir.infrastructure.erasure_fence import (
    FenceExecutor,
    fence_idle_cypher,
    fence_idle_match_cypher,
    fence_key_cypher,
    marker_absent_cypher,
    marker_native_match_cypher,
    turn_marker_absent_cypher,
)
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_atomic import FalkorCommandPlan
from menhir.infrastructure.publish_fence import (
    ClaimFence,
    FenceLost,
    GateFence,
    run_fenced_call,
)


def _twin_guard_query() -> str:
    """The guard of the composed READY command: the twin is in ``namespace`` and has no marker."""
    return (
        "OPTIONAL MATCH (t:Episodic {uuid: $twin_uuid}) WHERE "
        f"{fence_key_cypher('t')} = $namespace_key "
        "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: $twin_uuid}) "
        "RETURN CASE WHEN count(t) = 0 THEN 'twin_missing' "
        "WHEN count(_em) > 0 THEN 'twin_erasure_marker' END AS veto"
    )


def _run_composed_ready(
    ex: FenceExecutor,
    ready_params: dict[str, Any],
    params: dict[str, Any],
    *,
    namespace: str,
) -> str:
    """Write READY and the twin's receipt as one composed native command; returns ``"ready"``.

    A guard veto and a failed postcondition both raise ``FenceLost``, so a READY write the
    command rolled back is never reported as written.
    """
    plan = FalkorCommandPlan()
    plan.guard(
        _twin_guard_query(),
        {"twin_uuid": params["twin_uuid"], "namespace_key": namespace},
    )
    plan.write(
        _READY_QUEUE_CYPHER_NATIVE, ready_params, label="ready", at_least=1,
        failure="not_enriching",
    )
    plan.write(
        _ready_twin_cypher(), params, label="receipt", at_least=1, failure="not_enriching",
    )
    query, command_params = plan.compose()
    try:
        rows = ex.execute(query, command_params)
    except Exception as exc:
        if plan.abort_for(exc) is not None:
            raise FenceLost("not_enriching") from exc
        raise
    outcome = plan.interpret(rows)
    if outcome.veto is not None:
        raise FenceLost(outcome.veto)
    return "ready"


class EpisodeReadyMixin:
    """Ready, verbatim-skipped, and store-only transitions."""

    def mark_episode_ready(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        required_state: str | None = None,
        resolved_episode_uuid: str,
        nodes_touched: int,
        edges_touched: int,
        claim_started_at: Any = None,
        policy_empty_reason: str | None = None,
        coverage: GraphitiCoverageReceipt | None = None,
    ) -> bool:
        # Owner + claim instant is the attempt's token; owner alone lets a stale attempt in the
        # same process finalize a newer claim.
        # policy_empty_reason is always written (None clears it): a READY row's label must come
        # from the attempt that made it READY, never from an earlier one.
        fence_instant = claim_started_at is not None and worker_id is not None
        instant_clause = (
            f' AND n.processing_started_at IS NOT NULL AND {self._claim_instant_expression}'
            if fence_instant
            else ""
        )
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.uuid = $episode_uuid",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
                "($required_state IS NULL OR n.processing_state = $required_state)",
                "($worker_id IS NULL OR (n.processing_state = 'ENRICHING'"
                " AND n.processing_owner = $worker_id"
                + instant_clause
                + "))",
            )
            .set(
                (
                    "n.processing_state = 'READY'",
                    "n.processing_stage = 'ready'",
                    "n.processing_substage = 'complete'",
                    f"n.processing_substage_started_at = {self._clock_expression}",
                    "n.processing_progress = 100.0",
                    "n.processing_steps_completed = coalesce(toInteger(n.processing_steps_total), 5)",
                    f"n.processing_completed_at = {self._clock_expression}",
                    "n.processing_owner = null",
                    "n.processing_lease_expires_at = null",
                    f"n.processing_heartbeat_at = {self._clock_expression}",
                    "n.processing_error = null",
                    "n.processing_llm_active_task = null",
                    "n.processing_llm_active_kind = null",
                    "n.processing_llm_active_model = null",
                    "n.processing_llm_active_endpoint = null",
                    "n.resolved_episode_uuid = $resolved_episode_uuid",
                    "n.enriched_nodes_touched = $nodes_touched",
                    "n.enriched_edges_touched = $edges_touched",
                    "n.policy_empty_reason = $policy_empty_reason",
                    *coverage_set_clauses("n", "READY", clock_expr=self._clock_expression),
                )
            )
            .return_raw("count(n) AS updated")
            .build()
        )
        params: dict[str, Any] = {
            "episode_uuid": episode_uuid,
            "worker_id": worker_id,
            "required_state": required_state,
            "resolved_episode_uuid": resolved_episode_uuid,
            "nodes_touched": nodes_touched,
            "edges_touched": edges_touched,
            "policy_empty_reason": policy_empty_reason,
        }
        params.update(coverage_params(coverage))
        if fence_instant:
            params["claim_started_at"] = claim_started_at
        rows = self._execute(query, params=params)
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def mark_episode_ready_with_receipt(
        self,
        episode_uuid: str,
        *,
        worker_id: str,
        claim_started_at: Any,
        twin_uuid: str,
        namespace: str,
        gate_epoch: int,
        capture_id: str | None,
        receipt_fields: dict[str, Any],
        resolved_episode_uuid: str,
        nodes_touched: int,
        edges_touched: int,
        policy_empty_reason: str | None = None,
        coverage: GraphitiCoverageReceipt | None = None,
    ) -> str:
        """READY plus the twin's receipt in one fenced transaction (#469, D0 (b)).

        Runs sync: call it with ``asyncio.to_thread``. The transaction locks the namespace fence
        first, then re-reads under the lock (epoch equals ``gate_epoch``, no active erasing_ops,
        no marker on the queue node, queue guards as ``mark_episode_ready``), then checks the
        twin (exists in ``namespace``, no marker), then writes. On FalkorDB the READY write and
        the receipt write are one composed native command whose guard repeats the twin checks,
        so a receipt failure rolls READY back. The receipt is reusable only when
        the twin's ``pending_capture_id`` equals ``capture_id`` and ``receipt_fields`` carry no
        ``unavailable_reason``; otherwise it is ``unavailable``. Returns ``"ready"`` or
        ``"not_owner"`` (the claim is no longer ours; nothing written). Raises ``FenceLost`` when
        an erase sealed the namespace or marked a node (nothing written).
        """
        claim = ClaimFence(
            q_uuid=episode_uuid,
            worker_id=worker_id,
            claim_started_at=claim_started_at,
            namespace_key=namespace,
            reserved_twin_uuid=twin_uuid,
        )
        fields = dict(receipt_fields)

        native = self._dialect.native

        def write(ex: Any) -> str:
            twin_rows = ex.execute(
                _READY_TWIN_READ_CYPHER_NATIVE if native else READY_TWIN_READ_CYPHER,
                {"twin_uuid": twin_uuid, "namespace_key": namespace},
            )
            if not twin_rows:
                raise FenceLost("twin_missing")
            twin = dict(twin_rows[0])
            if not twin.get("no_marker"):
                raise FenceLost("twin_erasure_marker")
            reusable = (
                capture_id is not None
                and twin.get("pending_capture_id") == capture_id
                and fields.get("unavailable_reason") is None
                and bool(fields.get("observation_sha256"))
            )
            reason = None
            if not reusable:
                reason = (
                    FINALIZE_INTERRUPTED
                    if capture_id is None or twin.get("pending_capture_id") != capture_id
                    else fields.get("unavailable_reason") or "observation_not_staged"
                )
            ready_params: dict[str, Any] = {
                "episode_uuid": episode_uuid,
                "worker_id": worker_id,
                "claim_started_at": (
                    encode_instant(claim_started_at) if native and claim_started_at is not None else claim_started_at
                ),
                "resolved_episode_uuid": resolved_episode_uuid,
                "nodes_touched": nodes_touched,
                "edges_touched": edges_touched,
                "policy_empty_reason": policy_empty_reason,
                **coverage_params(coverage),
            }
            if native:
                ready_params["episode_now"] = encode_instant(datetime.now(UTC))
            params: dict[str, Any] = {
                "twin_uuid": twin_uuid,
                "replay_outcome": fields.get("outcome") if reusable else "unavailable",
                "replay_reason": reason,
            }
            for name in CONTEXT_TWIN_FIELDS:
                params[name] = fields.get(name)
            for name in REUSABLE_TWIN_FIELDS:
                params[name] = fields.get(name) if reusable else None
            if native:
                return _run_composed_ready(ex, ready_params, params, namespace=namespace)
            ready_rows = ex.execute(READY_QUEUE_CYPHER, ready_params)
            if not ready_rows or not int(dict(ready_rows[0]).get("updated") or 0):
                raise FenceLost("not_enriching")
            ex.execute(_ready_twin_cypher(), params)
            return "ready"

        try:
            return run_fenced_call(self.neo4j, claim, GateFence(epoch=int(gate_epoch)), write)
        except FenceLost as exc:
            if exc.reason in _NOT_OWNER_REASONS:
                return "not_owner"
            raise

    def mark_episode_verbatim_skipped(
        self, episode_uuid: str, *, worker_id: str, claim_started_at: object | None,
        coverage: GraphitiCoverageReceipt | None = None,
    ) -> str | None:
        """Finish a client episode WITHOUT extraction when its text is exactly its admitted
        turn's text and that turn's evidence projection (same text, same namespace, not FAILED)
        will extract it. Returns the projection uuid, or None when nothing was written.

        Fenced like a transient requeue: this claim's owner and start instant. Records
        ``extraction_skipped_for``; ``reenable_verbatim_skips`` returns the client to PENDING if
        that projection fails or disappears. ``verbatim_skip_revoked`` forbids a second skip.
        """
        if not worker_id or claim_started_at is None:
            return None
        cov_set = ",\n                ".join(
            coverage_set_clauses("n", "READY", clock_expr=self._clock_expression)
        )
        # FalkorDB rejects the correlated NOT EXISTS marker subquery: use OPTIONAL MATCH there.
        if self._dialect.native:
            marker_guard = ""
            marker_lookup = (
                f'{marker_native_match_cypher("t", "_emt", id_prop="turn_id")}\n'
                f'            {marker_native_match_cypher("p", "_emp")}\n'
                "            WITH n, t, p, _emt, _emp\n"
                "            WHERE _emt IS NULL AND _emp IS NULL"
            )
        else:
            marker_guard = (
                f'AND {turn_marker_absent_cypher("t")}\n'
                f'              AND {marker_absent_cypher("p")}'
            )
            marker_lookup = ""
        rows = self._execute(
            f"""
            MATCH (n:Episodic {{uuid: $episode_uuid}})
            WHERE n.processing_state = 'ENRICHING' AND n.processing_owner = $worker_id
              AND {EPISODE_NOT_MARKED}
              AND n.processing_started_at IS NOT NULL
              AND {self._claim_instant_expression}
              AND NOT coalesce(n.is_evidence_projection, false)
              AND n.evidence_projection_of IS NULL
              AND n.diff IS NULL
              AND n.resolved_episode_uuid IS NULL
              AND NOT coalesce(n.verbatim_skip_revoked, false)
              AND n.content IS NOT NULL AND trim(n.content) <> ''
            {fence_idle_match_cypher("n")}
            WITH n, _ef WHERE {fence_idle_cypher()}
            WITH n, [(n)-[:ADMITTED_ON]->(t:TurnEvidence) | t] AS turns
            WHERE size(turns) = 1 AND n.content = turns[0].text
            WITH n, turns[0] AS t
            MATCH (p:Episodic {{evidence_projection_of: t.turn_id}})-[:ADMITTED_ON]->(t)
            WHERE p.uuid <> n.uuid
              AND coalesce(p.is_evidence_projection, false)
              AND p.content = n.content
              AND p.diff IS NULL
              AND p.processing_state IN ['PENDING', 'ENRICHING', 'READY']
              AND {fence_key_cypher("p")} = {fence_key_cypher("n")}
              {marker_guard}
            {marker_lookup}
            WITH n, collect(p) AS ps
            WHERE size(ps) = 1
            WITH n, ps[0] AS p
            SET n.processing_state = 'READY',
                n.processing_stage = 'ready',
                n.processing_substage = 'verbatim_skipped',
                n.processing_substage_started_at = {self._clock_expression},
                n.processing_progress = 100.0,
                n.processing_steps_completed = coalesce(toInteger(n.processing_steps_total), 5),
                n.processing_completed_at = {self._clock_expression},
                n.processing_owner = null,
                n.processing_lease_expires_at = null,
                n.processing_heartbeat_at = {self._clock_expression},
                n.processing_error = null,
                n.processing_llm_active_task = null,
                n.processing_llm_active_kind = null,
                n.processing_llm_active_model = null,
                n.processing_llm_active_endpoint = null,
                n.enriched_nodes_touched = 0,
                n.enriched_edges_touched = 0,
                n.policy_empty_reason = null,
                n.extraction_skipped_for = p.uuid,
                {cov_set}
            RETURN p.uuid AS projection_uuid
            """,
            params={
                "episode_uuid": episode_uuid,
                "worker_id": worker_id,
                "claim_started_at": claim_started_at,
                **coverage_params(coverage),
            },
        )
        if not rows or not rows[0].get("projection_uuid"):
            return None
        return str(rows[0]["projection_uuid"])

    def mark_episode_store_only(
        self, episode_uuid: str, *, worker_id: str, claim_started_at: object | None,
        by_turn_role: bool = False,
        coverage: GraphitiCoverageReceipt | None = None,
    ) -> bool:
        """Finish a store-only episode READY without extraction. True when this claim wrote it.

        Fenced on this claim's owner and start instant, and on the durable ``extraction_mode``
        itself, so only an attempt holding the current lease on a store-only row can finish it.

        ``by_turn_role``: the worker's assistant-turn policy decided store-only for a row created
        normal. The mode is then written in the same fenced SET as READY, so the zero-extraction
        sweep (which exempts store-only by mode) can never see this row READY without it.
        """
        if not worker_id or claim_started_at is None:
            return False
        cov_set = ",\n                ".join(
            coverage_set_clauses("n", "READY", clock_expr=self._clock_expression)
        )
        rows = self._execute(
            f"""
            MATCH (n:Episodic {{uuid: $episode_uuid}})
            WHERE n.processing_state = 'ENRICHING' AND n.processing_owner = $worker_id
              AND {EPISODE_NOT_MARKED}
              AND n.processing_started_at IS NOT NULL
              AND {self._claim_instant_expression}
              AND (n.extraction_mode = $store_only OR $by_turn_role)
            SET n.extraction_mode = $store_only,
                n.processing_state = 'READY',
                n.processing_stage = 'ready',
                n.processing_substage = $store_only,
                n.processing_substage_started_at = {self._clock_expression},
                n.processing_progress = 100.0,
                n.processing_steps_completed = coalesce(toInteger(n.processing_steps_total), 5),
                n.processing_completed_at = {self._clock_expression},
                n.processing_owner = null,
                n.processing_lease_expires_at = null,
                n.processing_heartbeat_at = {self._clock_expression},
                n.processing_error = null,
                n.processing_llm_active_task = null,
                n.processing_llm_active_kind = null,
                n.processing_llm_active_model = null,
                n.processing_llm_active_endpoint = null,
                n.enriched_nodes_touched = 0,
                n.enriched_edges_touched = 0,
                n.policy_empty_reason = null,
                {cov_set}
            RETURN n.uuid AS uuid
            """,
            params={
                "episode_uuid": episode_uuid,
                "worker_id": worker_id,
                "claim_started_at": claim_started_at,
                "store_only": EXTRACTION_MODE_STORE_ONLY,
                "by_turn_role": bool(by_turn_role),
                **coverage_params(coverage),
            },
        )
        return bool(rows)

    def episode_is_store_only(self, episode_uuid: str) -> bool:
        rows = self._execute(
            "MATCH (n:Episodic {uuid: $uuid}) RETURN n.extraction_mode = $store_only AS store_only",
            params={"uuid": episode_uuid, "store_only": EXTRACTION_MODE_STORE_ONLY},
        )
        return bool(rows and rows[0].get("store_only"))

    def reenable_verbatim_skips(
        self, *, projection_uuid: str | None = None, limit: int = 100,
    ) -> list[str]:
        """Return skipped clients to PENDING when their projection is FAILED or gone.

        A FAILED projection may still be retried; re-enabling eagerly can extract the text twice
        (the pre-feature behavior, collapsed at recall) but never leaves it unextracted.
        Returns the re-enabled client uuids for enqueueing.
        """
        rows = self._execute(
            f"""
            MATCH (n:Episodic)
            WHERE n.extraction_skipped_for IS NOT NULL
              AND ($projection_uuid IS NULL OR n.extraction_skipped_for = $projection_uuid)
              AND n.processing_state = 'READY'
              AND {EPISODE_NOT_MARKED}
            OPTIONAL MATCH (p:Episodic {{uuid: n.extraction_skipped_for}})
            WITH n, p
            WHERE p IS NULL OR p.processing_state = 'FAILED'
            WITH n LIMIT $limit
            SET n.verbatim_skip_revoked = true,
                n.verbatim_skip_revoked_for = n.extraction_skipped_for,
                n.extraction_skipped_for = null,
                n.processing_state = 'PENDING',
                n.processing_stage = 'queued',
                n.processing_substage = 'verbatim_skip_revoked',
                n.processing_substage_started_at = {self._clock_expression},
                n.processing_progress = 0.0,
                n.processing_steps_completed = 0,
                n.processing_attempts = 0,
                n.processing_owner = null,
                n.processing_lease_expires_at = null,
                n.processing_heartbeat_at = {self._clock_expression},
                n.processing_started_at = null,
                n.processing_completed_at = null,
                n.processing_error = null,
                n.retry_after = null
            RETURN n.uuid AS uuid
            """,
            params={"projection_uuid": projection_uuid, "limit": max(1, min(int(limit), 500))},
        )
        return [str(row["uuid"]) for row in rows if row.get("uuid")]
