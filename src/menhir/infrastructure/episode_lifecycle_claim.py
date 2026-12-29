"""Twin-link artifact, uncompleted-twin cleanup, and pending-episode claiming.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

import uuid
from typing import Any

from menhir.infrastructure.falkor import (
    FalkorLiteRepository,
    decode_instant,
)
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    EPISODE_NOT_MARKED,
    Cypher,
)
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.episode_lifecycle_core import (
    _RECOVERABLE_CONTEXT_WINDOW_MARKERS,
    _TWIN_LINK_COMPLETE,
    _TWIN_LINK_MATCH,
    _TWIN_LINK_OUTCOME_OK,
    _TWIN_LINK_SET,
    is_recoverable_context_window_error,
    logger,
)


class EpisodeClaimMixin:
    """Twin-link artifact, uncompleted-twin cleanup, and pending-episode claiming."""

    def linked_twin_artifact(self, episode_uuid: str) -> dict[str, Any] | None:
        """The artifact set of a queue node's linked twin, or None (finalize-from-link).

        One read, G-q on the queue node: ``q.resolved_episode_uuid`` must be set and the twin must
        exist. Returns the twin's uuid, the entities it MENTIONS, the RELATES_TO edges whose
        ``episodes`` list contains the twin, and the queue node's namespace and fence key. A marked
        queue node, a node with no link, or a link to a missing twin returns None.

        #905/#906: also the extraction outcome recorded with the link, ``completed`` (the retry
        tier's predicate), and per-uuid ``entity_details`` / ``edge_details`` (name, content, fact,
        fact_source, endpoints) so the post-publish steps can run on the stored text.
        """
        completed_expr = (
            f"({_TWIN_LINK_OUTCOME_OK} OR size(entities) > 0)"
            if self._dialect.native
            else _TWIN_LINK_COMPLETE
        )
        # FalkorDB 6.4 drops a relationship-filtered pattern list that shares a projection with
        # another pattern list, so `edges` gets its own WITH carrying every later-needed variable.
        rows = self._execute(
            f"""
            MATCH (n:Episodic {{uuid: $episode_uuid}})
            WHERE {_TWIN_LINK_SET} AND {EPISODE_NOT_MARKED}
            MATCH {_TWIN_LINK_MATCH}
            WITH n, g,
                 [(g)-[m:MENTIONS]->(:Entity) | m.uuid] AS episodic_edge_uuids,
                 [(g)-[:MENTIONS]->(e:Entity)
                  | {{uuid: e.uuid, name: e.name, content: e.content}}] AS entities
            WITH n, g, episodic_edge_uuids, entities,
                 [(s:Entity)-[r:RELATES_TO]->(t:Entity)
                  WHERE g.uuid IN coalesce(r.episodes, [])
                  | {{uuid: r.uuid, name: r.name, fact: r.fact, fact_source: r.fact_source,
                     source_node_uuid: s.uuid, target_node_uuid: t.uuid}}] AS edges
            RETURN g.uuid AS resolved_episode_uuid,
                   [x IN entities | x.uuid] AS entity_uuids,
                   [x IN edges | x.uuid] AS edge_uuids,
                   episodic_edge_uuids, entities, edges,
                   n.resolved_extraction_outcome AS extraction_outcome,
                   n.resolved_policy_empty_reason AS policy_empty_reason,
                   coalesce(n.resolved_self_bound, false) AS self_bound,
                   {completed_expr} AS completed,
                   n.namespace AS namespace,
                   {fence_key_cypher("n")} AS fence_namespace_key
            LIMIT 1
            """,
            params={"episode_uuid": episode_uuid},
        )
        if not rows:
            return None
        row = rows[0]
        resolved = str(row.get("resolved_episode_uuid") or "")
        if not resolved:
            return None
        return {
            "resolved_episode_uuid": resolved,
            "entity_uuids": list(dict.fromkeys(str(u) for u in (row.get("entity_uuids") or []) if u)),
            "edge_uuids": list(dict.fromkeys(str(u) for u in (row.get("edge_uuids") or []) if u)),
            "episodic_edge_uuids": list(
                dict.fromkeys(str(u) for u in (row.get("episodic_edge_uuids") or []) if u)
            ),
            "namespace": row.get("namespace"),
            "fence_namespace_key": str(row.get("fence_namespace_key") or "default"),
            "extraction_outcome": row.get("extraction_outcome"),
            "policy_empty_reason": row.get("policy_empty_reason"),
            "self_bound": bool(row.get("self_bound")),
            "completed": bool(row.get("completed")),
            "entity_details": {
                str(x["uuid"]): dict(x) for x in (row.get("entities") or []) if x and x.get("uuid")
            },
            "edge_details": {
                str(x["uuid"]): dict(x) for x in (row.get("edges") or []) if x and x.get("uuid")
            },
        }

    def clear_uncompleted_twin_link(
        self, episode_uuid: str, resolved_episode_uuid: str, *, executor: Any = None
    ) -> bool:
        """Drop a link that is not a completion and delete its empty twin (#905).

        A retry that must re-extract runs this first, under the claim fence (``executor``), so the
        new publish is not refused as ``already_linked``. Only the named, still-uncompleted link is
        cleared. The twin is deleted only when it is a Graphiti episode of this queue node alone,
        nothing cites it (no MENTIONS, no RELATES_TO edge listing it) and its only relationships are
        its own outgoing READ_CONTEXT edges; those edges and the node are then deleted with plain
        DELETE. Otherwise the twin is left in place and only unlinked; it stays covered by the erase
        closure through ``reserved_twin_uuids``. Returns True when the link was cleared.
        """
        target_exec = executor or self.neo4j
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
                clear_uncompleted_twin_link_falkor,
            )

            return clear_uncompleted_twin_link_falkor(
                target_exec, episode_uuid, resolved_episode_uuid
            )
        rows = target_exec.execute(
            f"""
            MATCH (n:Episodic {{uuid: $episode_uuid}})
            WHERE n.resolved_episode_uuid = $resolved AND {EPISODE_NOT_MARKED}
            OPTIONAL MATCH {_TWIN_LINK_MATCH}
            WITH n, g
            WHERE g IS NULL OR NOT {_TWIN_LINK_COMPLETE}
            OPTIONAL MATCH (d:Episodic {{uuid: $resolved}})
            WHERE d.processing_state IS NULL
              AND coalesce(d.menhir_memory_uuid, n.uuid) = n.uuid
              AND NOT EXISTS {{ MATCH (d)-[:MENTIONS]->(:Entity) }}
              AND NOT EXISTS {{
                  MATCH (:Entity)-[r:RELATES_TO]->(:Entity) WHERE d.uuid IN coalesce(r.episodes, [])
              }}
              AND NOT EXISTS {{
                  MATCH (o:Episodic) WHERE o.resolved_episode_uuid = d.uuid AND o.uuid <> n.uuid
              }}
              AND NOT EXISTS {{
                  MATCH (d)-[x]-()
                  WHERE NOT (type(x) = 'READ_CONTEXT' AND startNode(x) = d)
              }}
            REMOVE n.resolved_episode_uuid, n.resolved_extraction_outcome,
                   n.resolved_policy_empty_reason, n.resolved_self_bound
            WITH n, d
            OPTIONAL MATCH (d)-[rc:READ_CONTEXT]->()
            WITH n, d, collect(rc) AS read_context
            FOREACH (r IN read_context | DELETE r)
            FOREACH (x IN CASE WHEN d IS NULL THEN [] ELSE [d] END | DELETE x)
            RETURN count(n) AS cleared
            """,
            params={"episode_uuid": episode_uuid, "resolved": resolved_episode_uuid},
        )
        return bool(rows and int(dict(rows[0]).get("cleared") or 0) > 0)

    def claim_pending_episode(
        self,
        episode_uuid: str,
        *,
        max_attempts: int,
        context_retry_attempts: int | None = None,
        worker_id: str,
        lease_seconds: int,
        reserved_twin_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        precheck_query = (
            Cypher()
            .match("(n:Episodic)")
            .where("n.uuid = $episode_uuid")
            .return_fields(
                (),
                "n.uuid AS uuid",
                "n.processing_state AS processing_state",
                "coalesce(toInteger(n.processing_attempts), 0) AS processing_attempts",
                "n.processing_error AS processing_error",
            )
            .build()
        )
        precheck_rows = self._execute(precheck_query, params={"episode_uuid": episode_uuid})
        context_cap = max(max_attempts, int(context_retry_attempts if context_retry_attempts is not None else max_attempts))
        claim_query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.uuid = $episode_uuid",
                "n.processing_state IN ['PENDING', 'FAILED']",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
                f"coalesce(properties(n)['retry_after'], {self._clock_expression}) <= {self._clock_expression}",
                "(coalesce(toInteger(n.processing_attempts), 0) < $max_attempts"
                " OR (n.processing_state = 'FAILED'"
                " AND coalesce(toInteger(n.processing_attempts), 0) < $context_retry_attempts"
                " AND n.processing_error IS NOT NULL"
                " AND ANY(marker IN $context_error_markers"
                " WHERE toLower(n.processing_error) CONTAINS marker)))",
            )
            .set(
                (
                    "n.processing_state = 'ENRICHING'",
                    "n.processing_stage = 'claiming'",
                    "n.processing_substage = 'lease_acquired'",
                    f"n.processing_substage_started_at = {self._clock_expression}",
                    "n.processing_progress = 5.0",
                    "n.processing_steps_total = coalesce(toInteger(n.processing_steps_total), 5)",
                    "n.processing_steps_completed = 0",
                    "n.processing_llm_tasks_attempt = 0",
                    "n.processing_llm_last_task_at = null",
                    "n.processing_llm_active_task = null",
                    "n.processing_llm_active_kind = null",
                    "n.processing_llm_active_model = null",
                    "n.processing_llm_active_endpoint = null",
                    f"n.processing_started_at = {self._clock_expression}",
                    "n.processing_completed_at = null",
                    "n.processing_attempts = coalesce(toInteger(n.processing_attempts), 0) + 1",
                    "n.processing_owner = $worker_id",
                    f"n.processing_lease_expires_at = {self._lease_deadline_expression}",
                    f"n.processing_heartbeat_at = {self._clock_expression}",
                    "n.processing_error = null",
                    "n.retry_after = null",
                    # P4 publish fence: reserve the twin uuid this attempt will publish under.
                    "n.reserved_twin_uuids = coalesce(n.reserved_twin_uuids, [])"
                    " + $reserved_twin_uuid",
                    "n.publish_protocol = 2",
                    # CF-336: binds the protocol flag to this claim. datetime() is the statement
                    # clock, so it equals processing_started_at above; a later old-code claim
                    # changes processing_started_at only, and the seal then counts it unfenced.
                    f"n.publish_protocol_claimed_at = {self._clock_expression}",
                )
            )
            .with_clause(
                "n, [(n)-[:ADMITTED_ON]->(t:TurnEvidence) | t] AS subject_turns"
            )
            .return_fields(
                (),
                "n.uuid AS uuid",
                "n.name AS name",
                "n.content AS content",
                "n.source AS source",
                "n.turn_role AS turn_role",
                "n.session_id AS session_id",
                "n.user_id AS user_id",
                "n.user_flagged AS user_flagged",
                "n.bootstrap_scope AS bootstrap_scope",
                "n.diff AS diff",
                # Subject-endpoint eligibility is decided only from facts returned by this same
                # lease-acquiring query.  Do not reconstruct it later from source='user': that
                # proves at most episode authorship and loses projection lineage and cardinality.
                "coalesce(n.is_evidence_projection, false) AS is_evidence_projection",
                "n.evidence_projection_of AS evidence_projection_of",
                "size(subject_turns) AS turn_evidence_count",
                "subject_turns[0].role AS turn_evidence_role",
                "subject_turns[0].declarant AS turn_evidence_declarant",
                "subject_turns[0].text AS turn_evidence_text",
                "subject_turns[0].source_kind AS turn_evidence_source_kind",
                "subject_turns[0].namespace AS turn_evidence_namespace",
                "(coalesce(n.is_evidence_projection, false)"
                " AND size(subject_turns) = 1"
                " AND subject_turns[0].role = 'user'"
                " AND subject_turns[0].declarant = 'user'"
                " AND n.content = subject_turns[0].text"
                " AND n.evidence_projection_of = subject_turns[0].turn_id"
                " AND n.diff IS NULL"
                " AND CASE WHEN trim(coalesce(n.namespace, '')) = '' THEN 'default'"
                " ELSE trim(n.namespace) END"
                " = CASE WHEN trim(coalesce(subject_turns[0].namespace, '')) = ''"
                " THEN 'default' ELSE trim(subject_turns[0].namespace) END)"
                " AS subject_endpoint_eligible",
                # Carry the stored namespace so the enrichment worker writes the
                # extracted entity/edge nodes into the episode's graphiti group_id.
                # Without this the claim returns no namespace, enrichment defaults to
                # the "default" group (group_id ""), and namespace-scoped recall finds
                # nothing (candidates_evaluated=0) -- breaking namespace isolation on
                # the async ingest path.
                "n.namespace AS namespace",
                # Carry the caller-supplied world time (`occurred_at` -> `reference_time`).
                # Without it the claim returns no reference_time, and the enrichment handoff
                # `ctx.claimed.get("reference_time") or ctx.claimed.get("queued_at")` silently
                # falls back to the QUEUE time -- so every backdated episode is stamped with its
                # ingestion time in graphiti, and supersession then orders history by when it was
                # imported rather than when it happened. Same failure shape as the namespace bug
                # noted above: stored correctly, projected nowhere.
                # Carry the caller-supplied world time (`occurred_at` -> `reference_time`).
                # Without it the claim returns no reference_time, and the enrichment handoff
                # `ctx.claimed.get("reference_time") or ctx.claimed.get("queued_at")` silently
                # falls back to the QUEUE time -- so every backdated episode is stamped with its
                # ingestion time in graphiti, and supersession then orders history by when it was
                # imported rather than when it happened. Same failure shape as the namespace bug
                # noted above: stored correctly, projected nowhere.
                "n.reference_time AS reference_time",
                "n.queued_at AS queued_at",
                # Durable per-episode mode: every re-claim (lease recovery, retry, requeue) reads
                # it here, so a store-only episode is never extracted on a later attempt.
                "n.extraction_mode AS extraction_mode",
                # The episode-to-evidence link identifies the current raw transcript turn. A
                # relationless corrective extraction can use it to retrieve bounded adjacent
                # dialogue without putting assistant context into the persisted episode body.
                "subject_turns[0].turn_id AS turn_evidence_uuid",
                "n.processing_attempts AS processing_attempts",
                "n.processing_owner AS processing_owner",
                "n.processing_started_at AS processing_started_at",
                "n.processing_lease_expires_at AS processing_lease_expires_at",
                "$reserved_twin_uuid AS reserved_twin_uuid",
                "n.resolved_episode_uuid AS resolved_episode_uuid",
                f"{fence_key_cypher('n')} AS fence_namespace_key",
                "n.publish_protocol AS publish_protocol",
            )
            .build()
        )
        rows = self._execute(
            claim_query,
            params={
                # A replay (#469 4b) reuses the source twin uuid; every other claim mints one.
                "reserved_twin_uuid": reserved_twin_uuid or str(uuid.uuid4()),
                "episode_uuid": episode_uuid,
                "max_attempts": max_attempts,
                "context_retry_attempts": context_cap,
                # Retry-budget gate inside the claim query: only operator-clearable errors.
                "context_error_markers": list(_RECOVERABLE_CONTEXT_WINDOW_MARKERS),
                "worker_id": worker_id,
                "lease_seconds": max(1, lease_seconds),
            },
        )
        if rows:
            claimed = dict(rows[0])
            if self._dialect.native:
                for field in ("reference_time", "queued_at", "processing_started_at", "processing_lease_expires_at"):
                    if claimed.get(field) is not None:
                        claimed[field] = decode_instant(claimed[field])
            return claimed

        if not precheck_rows:
            logger.debug("claim_pending_episode skipped uuid=%s reason=missing", episode_uuid)
            return None

        current = precheck_rows[0]
        state = str(current.get("processing_state") or "")
        attempts = int(current.get("processing_attempts") or 0)
        error = str(current.get("processing_error") or "")
        # Retry-budget decision: only the operator-clearable variant earns the extended cap.
        context_window_error = is_recoverable_context_window_error(error)
        if state not in {"PENDING", "FAILED"}:
            reason = f"state={state or 'unknown'}"
        elif attempts >= max_attempts and not (
            state == "FAILED" and attempts < context_cap and context_window_error
        ):
            reason = f"attempts_exhausted attempts={attempts} max={max_attempts}"
        else:
            reason = "predicate_miss"
        logger.debug("claim_pending_episode skipped uuid=%s reason=%s", episode_uuid, reason)
        return None
