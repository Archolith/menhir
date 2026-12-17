"""Episode post-ingest metadata stamping and usage tracking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from menhir.domain.namespace import stamped_namespace, tenant_scope_cypher, tenant_scope_params
from menhir.domain.retention import RETENTION_SOURCE_RELATIONSHIP, same_tenant_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.cypher import EPISODE_NOT_MARKED, Cypher
from menhir.infrastructure.episode_lifecycle import _EpisodeGraphTime
from menhir.infrastructure.schema import EDGE_LABELS


@dataclass
class PolicyStampResult:
    """Counts for records updated during post-ingest policy stamping."""

    nodes_touched: int
    edges_touched: int


# Exactly the five relationship types that carry uuid indexes (schema.EDGE_LABELS).
# An untyped pattern can use none of them, so type the edge match explicitly.
_EDGE_TYPE_PATTERN = "|".join(EDGE_LABELS)


class EpisodeStampingRepository(_EpisodeGraphTime):
    """Post-ingest stamping and live processing metadata updates."""

    neo4j: Any

    def record_retention_sources(
        self,
        *,
        source_episode_uuid: str,
        entity_uuids: list[str],
        namespace: str | None = None,
        executor: Any = None,
    ) -> int:
        """Idempotently record which source episode produced each semantic entity.

        The relationship records provenance, not a copied protection bit. Protection is derived
        later from the source episode's current ``user_flagged`` value. Structural entities are
        skipped; a missing or out-of-tenant semantic endpoint fails enrichment rather than
        publishing an episode whose extracted entities lack retention provenance.
        """

        if not entity_uuids:
            return 0
        if not source_episode_uuid or any(not uuid for uuid in entity_uuids):
            raise ValueError("Retention provenance requires nonempty source and entity UUIDs")
        unique_entity_uuids = list(dict.fromkeys(entity_uuids))
        rows = self._execute(
            f"""
            OPTIONAL MATCH (source:Episodic {{uuid: $source_episode_uuid}})
            WITH source, source IS NOT NULL AND ({tenant_scope_cypher("source")}) AS source_valid
            UNWIND $entity_uuids AS entity_uuid
            OPTIONAL MATCH (entity:Entity {{uuid: entity_uuid}})
            WITH source, source_valid, entity_uuid, entity,
                 entity IS NOT NULL AND coalesce(({non_structural_memory_cypher("entity")}), false)
                     AS semantic
            WITH source, source_valid, entity_uuid, entity, semantic,
                 semantic AND ({tenant_scope_cypher("entity")})
                     AND {same_tenant_cypher("source", "entity")} AS eligible
            FOREACH (_ IN CASE WHEN source_valid AND eligible THEN [1] ELSE [] END |
                MERGE (source)-[retention:{RETENTION_SOURCE_RELATIONSHIP}]->(entity)
                SET retention.direct = true
            )
            RETURN source_valid AS source_valid,
                   sum(CASE WHEN source_valid AND eligible THEN 1 ELSE 0 END) AS linked,
                   [uuid IN collect(CASE
                       WHEN entity IS NULL OR (semantic AND NOT coalesce(eligible, false))
                       THEN entity_uuid ELSE null END)
                    WHERE uuid IS NOT NULL] AS invalid_entity_uuids
            """,
            params={
                "source_episode_uuid": source_episode_uuid,
                "entity_uuids": unique_entity_uuids,
                **tenant_scope_params(namespace),
            },
            executor=executor,
        )
        if not rows or not rows[0].get("source_valid"):
            raise ValueError("Retention source episode is missing or outside the requested tenant")
        invalid_entity_uuids = rows[0].get("invalid_entity_uuids") or []
        if invalid_entity_uuids:
            raise ValueError(
                f"Retention provenance missing for {len(invalid_entity_uuids)} extracted entities"
            )
        return int(rows[0].get("linked", 0))

    def stamp_ingest_metadata(
        self,
        *,
        node_uuids: list[str],
        edge_uuids: list[str],
        session_id: str,
        user_id: str,
        source: str,
        source_confidence: float,
        namespace: str | None = None,
        bootstrap_scope: str | None = None,
        belief_commit: str | None = None,
        belief_branch: str | None = None,
        executor: Any = None,
    ) -> PolicyStampResult:
        # R2 CF-337: ``executor`` is a fenced transaction (publish_fence.run_fenced_call).
        neo4j = executor or self.neo4j
        ns = stamped_namespace(namespace)
        unique_node_uuids = list(dict.fromkeys(node_uuids))
        unique_edge_uuids = list(dict.fromkeys(edge_uuids))

        nodes_touched = 0
        edges_touched = 0

        if unique_node_uuids:
            episodic_sets = [
                "n.scope = 'SESSION'",
                "n.source = $source",
                "n.source_confidence = $source_confidence",
                # Pin state follows the queue twin's CURRENT stored values (read in this
                # statement), never the values the worker read at claim time: an unflag, flag
                # or priority change landing after the claim must not be undone here. Without
                # a linked queue twin the worker's scope is the only source.
                "n.user_flagged = CASE WHEN q IS NOT NULL THEN coalesce(q.user_flagged, false)"
                " WHEN $bootstrap_scope IS NOT NULL THEN true"
                " ELSE coalesce(n.user_flagged, false) END",
                "n.bootstrap_scope = CASE WHEN q IS NOT NULL THEN q.bootstrap_scope"
                " WHEN $bootstrap_scope IS NULL THEN n.bootstrap_scope"
                " ELSE $bootstrap_scope END",
                "n.pin_priority = CASE WHEN q IS NOT NULL THEN q.pin_priority"
                " ELSE n.pin_priority END",
                "n.session_id = $session_id",
                "n.user_id = $user_id",
                "n.namespace = $namespace",
                f"n.created_at = coalesce(n.created_at, {self._clock_expression})",
                "n.last_accessed = coalesce(n.last_accessed, n.created_at)",
            ]
            episodic_params = {
                "uuids": unique_node_uuids,
                "source": source,
                "source_confidence": source_confidence,
                "session_id": session_id,
                "user_id": user_id,
                "namespace": ns,
                "bootstrap_scope": bootstrap_scope,
            }
            if belief_commit is not None:
                episodic_sets.extend([
                    "n.belief_commit = coalesce(n.belief_commit, $belief_commit)",
                    "n.belief_branch = coalesce(n.belief_branch, $belief_branch)",
                ])
                episodic_params["belief_commit"] = belief_commit
                episodic_params["belief_branch"] = belief_branch

            # The publish link (q.resolved_episode_uuid) precedes this statement in the worker,
            # so a flag/unflag landing before the link reached only q; reading q here closes
            # that window. The no-op write on q takes its lock first, serialising against a
            # concurrent flag/unflag of the pair.
            episodic_query = (
                "MATCH (n:Episodic) WHERE n.uuid IN $uuids "
                "OPTIONAL MATCH (q:Episodic) "
                f"WHERE q.resolved_episode_uuid = n.uuid AND q.uuid <> n.uuid "
                f"AND {same_tenant_cypher('q', 'n')} "
                "WITH n, collect(q) AS qs "
                "WITH n, head(qs) AS q "
                "FOREACH (_ IN CASE WHEN q IS NULL THEN [] ELSE [1] END | "
                "SET q.user_flagged = coalesce(q.user_flagged, false)) "
                f"SET {', '.join(episodic_sets)} "
                "RETURN count(DISTINCT n) AS nodes_touched"
            )
            episodic_rows = self._execute(episodic_query, params=episodic_params, executor=neo4j)
            if episodic_rows:
                nodes_touched += int(episodic_rows[0].get("nodes_touched", 0))

            entity_sets = [
                "n.scope = coalesce(n.scope, 'SESSION')",
                "n.source = CASE WHEN locked THEN n.source"
                " ELSE coalesce(n.source, $source) END",
                "n.source_confidence = CASE WHEN locked"
                " THEN toFloat(n.source_confidence)"
                " ELSE coalesce(toFloat(n.source_confidence), $source_confidence) END",
                "n.user_flagged = coalesce(n.user_flagged, false)",
                "n.session_id = CASE WHEN locked THEN n.session_id"
                " ELSE coalesce(n.session_id, $session_id) END",
                "n.user_id = CASE WHEN locked THEN n.user_id"
                " ELSE coalesce(n.user_id, $user_id) END",
                "n.namespace = CASE WHEN locked THEN n.namespace"
                " ELSE coalesce(n.namespace, $namespace) END",
                f"n.created_at = coalesce(n.created_at, {self._clock_expression})",
                "n.last_accessed = coalesce(n.last_accessed, n.created_at)",
            ]
            entity_params = {
                "uuids": unique_node_uuids,
                "source": source,
                "source_confidence": source_confidence,
                "session_id": session_id,
                "user_id": user_id,
                "namespace": ns,
            }
            if belief_commit is not None:
                entity_sets.extend([
                    "n.belief_commit = CASE WHEN locked THEN n.belief_commit ELSE coalesce(n.belief_commit, $belief_commit) END",
                    "n.belief_branch = CASE WHEN locked THEN n.belief_branch ELSE coalesce(n.belief_branch, $belief_branch) END",
                ])
                entity_params["belief_commit"] = belief_commit
                entity_params["belief_branch"] = belief_branch

            entity_query = (
                Cypher()
                .match("(n:Entity)")
                .where("n.uuid IN $uuids")
                .with_clause("n, n.scope IN ['PERSISTENT', 'PROMOTED'] AS locked")
                .set(entity_sets)
                .return_raw("count(DISTINCT n) AS nodes_touched")
                .build()
            )
            entity_rows = self._execute(entity_query, params=entity_params, executor=neo4j)
            if entity_rows:
                nodes_touched += int(entity_rows[0].get("nodes_touched", 0))

        if unique_edge_uuids:
            edge_query = (
                Cypher()
                .match(f"()-[r:{_EDGE_TYPE_PATTERN}]->()")
                .where("r.uuid IN $uuids")
                .set(
                    (
                        "r.scope = coalesce(r.scope, 'SESSION')",
                        "r.weight = coalesce(toFloat(r.weight), 1.0)",
                        "r.source = coalesce(r.source, $source)",
                        f"r.created_at = coalesce(r.created_at, {self._clock_expression})",
                    )
                )
                .return_raw("count(DISTINCT r) AS edges_touched")
                .build()
            )
            edge_rows = self._execute(
                edge_query,
                params={
                    "uuids": unique_edge_uuids,
                    "source": source,
                },
                executor=neo4j,
            )
            if edge_rows:
                edges_touched = int(edge_rows[0].get("edges_touched", 0))

        return PolicyStampResult(nodes_touched=nodes_touched, edges_touched=edges_touched)

    def update_episode_processing(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        stage: str | None = None,
        substage: str | None = None,
        progress: float | None = None,
        steps_completed: int | None = None,
        steps_total: int | None = None,
        llm_active_task: str | None = None,
        llm_active_kind: str | None = None,
        llm_active_model: str | None = None,
        llm_active_endpoint: str | None = None,
        clear_llm_active: bool = False,
        heartbeat: bool = True,
    ) -> bool:
        sets: list[str] = []
        params: dict[str, Any] = {"episode_uuid": episode_uuid, "worker_id": worker_id}

        if stage is not None:
            sets.append("n.processing_stage = $stage")
            params["stage"] = stage
        if substage is not None:
            sets.append("n.processing_substage = $substage")
            sets.append(
                "n.processing_substage_started_at = CASE"
                " WHEN $substage = n.processing_substage"
                " THEN n.processing_substage_started_at"
                f" ELSE {self._clock_expression} END"
            )
            params["substage"] = substage
        if progress is not None:
            params["progress"] = max(0.0, min(100.0, float(progress)))
            sets.append("n.processing_progress = $progress")
        if steps_total is not None:
            params["steps_total"] = max(1, int(steps_total))
            sets.append("n.processing_steps_total = $steps_total")
        if steps_completed is not None:
            clamped = max(0, int(steps_completed))
            if steps_total is not None:
                params["steps_completed"] = min(clamped, params["steps_total"])
                sets.append("n.processing_steps_completed = $steps_completed")
            else:
                params["steps_completed"] = clamped
                sets.append(
                    "n.processing_steps_completed = CASE"
                    " WHEN $steps_completed > coalesce(toInteger(n.processing_steps_total), 5)"
                    " THEN coalesce(toInteger(n.processing_steps_total), 5)"
                    " ELSE $steps_completed END"
                )
        if clear_llm_active:
            sets.extend(
                [
                    "n.processing_llm_active_task = null",
                    "n.processing_llm_active_kind = null",
                    "n.processing_llm_active_model = null",
                    "n.processing_llm_active_endpoint = null",
                ]
            )
        else:
            if llm_active_task is not None:
                sets.append("n.processing_llm_active_task = $llm_active_task")
                params["llm_active_task"] = llm_active_task
            if llm_active_kind is not None:
                sets.append("n.processing_llm_active_kind = $llm_active_kind")
                params["llm_active_kind"] = llm_active_kind
            if llm_active_model is not None:
                sets.append("n.processing_llm_active_model = $llm_active_model")
                params["llm_active_model"] = llm_active_model
            if llm_active_endpoint is not None:
                sets.append("n.processing_llm_active_endpoint = $llm_active_endpoint")
                params["llm_active_endpoint"] = llm_active_endpoint
        if heartbeat:
            sets.append(f"n.processing_heartbeat_at = {self._clock_expression}")
        if not sets:
            return False

        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.uuid = $episode_uuid",
                "($worker_id IS NULL OR (n.processing_state = 'ENRICHING' AND n.processing_owner = $worker_id))",
                # The worker_id=None form is unfenced; it must still never restamp an erase.
                "n['erased_at'] IS NULL",
                EPISODE_NOT_MARKED,
            )
            .set(sets)
            .return_raw("count(n) AS updated")
            .build()
        )
        rows = self._execute(query, params=params)
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def touch_episode_processing_heartbeat(
        self,
        episode_uuid: str,
        *,
        worker_id: str | None = None,
        claim_started_at: Any = None,
        lease_seconds: int | None = None,
        max_enrichment_seconds: int | None = None,
    ) -> bool:
        """Stamp the heartbeat; optionally renew the lease up to a hard ceiling.

        Legacy call (no claim_started_at/lease_seconds/max_enrichment_seconds): returns True when
        the row matched. Renewing call (all three plus worker_id): fenced on owner, ENRICHING and
        the claim instant; returns True only if the row matched. Past the ceiling the heartbeat
        stamp still lands but the lease is left as is (still True).
        """
        renew_args = (claim_started_at, lease_seconds, max_enrichment_seconds)
        if any(v is not None for v in renew_args):
            if any(v is None for v in renew_args) or worker_id is None:
                raise ValueError(
                    "claim_started_at, lease_seconds, max_enrichment_seconds and worker_id "
                    "must be given together"
                )
            renew_query = (
                Cypher()
                .match("(n:Episodic)")
                .where(
                    "n.uuid = $episode_uuid",
                    "n.processing_state = 'ENRICHING'",
                    "n.processing_owner = $worker_id",
                    EPISODE_NOT_MARKED,
                    f"n.processing_started_at IS NOT NULL AND {self._claim_instant_expression}",
                )
                .set(
                    [
                        f"n.processing_heartbeat_at = {self._clock_expression}",
                        f"n.processing_lease_expires_at = CASE WHEN {self._within_enrichment_window_expression} THEN "
                        f"{self._lease_deadline_expression} ELSE n.processing_lease_expires_at END",
                    ]
                )
                .return_raw("count(n) AS updated")
                .build()
            )
            rows = self._execute(
                renew_query,
                params={
                    "episode_uuid": episode_uuid,
                    "worker_id": worker_id,
                    "claim_started_at": claim_started_at,
                    "lease_seconds": int(lease_seconds),
                    "max_enrichment_seconds": int(max_enrichment_seconds),
                },
                # No safe_to_reexecute (CF-158 ratchet): an ambiguous failure propagates and the
                # heartbeat loop retries on its next tick, well inside the lease.
            )
            return bool(rows and int(rows[0].get("updated", 0)) > 0)
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.uuid = $episode_uuid",
                "($worker_id IS NULL OR (n.processing_state = 'ENRICHING' AND n.processing_owner = $worker_id))",
                EPISODE_NOT_MARKED,
            )
            .set(f"n.processing_heartbeat_at = {self._clock_expression}")
            .return_raw("count(n) AS updated")
            .build()
        )
        rows = self._execute(query, params={"episode_uuid": episode_uuid, "worker_id": worker_id})
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def increment_episode_llm_usage(
        self,
        episode_uuid: str,
        *,
        task_delta: int = 1,
        phase: str = "started",
        kind: str | None = None,
        model: str | None = None,
        endpoint: str | None = None,
        task: str | None = None,
        error: str | None = None,
    ) -> bool:
        delta = max(0, int(task_delta))
        phase_normalized = (phase or "started").strip().lower()
        if delta == 0 and phase_normalized == "started":
            return False

        substage_map = {
            "started": "llm_request_started",
            "completed": "llm_response_received",
            "failed": "llm_request_failed",
        }
        sets: list[str] = [
            "n.processing_llm_tasks_total = coalesce(toInteger(n.processing_llm_tasks_total), 0) + $task_delta",
            f"n.processing_substage_started_at = {self._clock_expression}",
        ]
        params: dict[str, Any] = {"episode_uuid": episode_uuid, "task_delta": delta}
        if phase_normalized == "started":
            sets.append(
                "n.processing_llm_tasks_attempt ="
                " coalesce(toInteger(n.processing_llm_tasks_attempt), 0) + $task_delta"
            )

        params["substage"] = substage_map.get(phase_normalized, "llm_activity_observed")
        sets.append("n.processing_substage = $substage")
        if phase_normalized in ("started", "completed", "failed"):
            sets.append(f"n.processing_llm_last_task_at = {self._clock_expression}")
        if phase_normalized == "failed" and error is not None:
            params["error"] = error
            sets.append("n.processing_error = $error")
        if kind is not None:
            params["kind"] = kind
            sets.append("n.processing_llm_active_kind = $kind")
        if model is not None:
            params["model"] = model
            sets.append("n.processing_llm_active_model = $model")
        if endpoint is not None:
            params["endpoint"] = endpoint
            sets.append("n.processing_llm_active_endpoint = $endpoint")
        if task is not None:
            params["task"] = task
            sets.append("n.processing_llm_active_task = $task")

        # Never on an erased tombstone: this unfenced stamp overwrote the erase's deleted_by_user
        # substage mid-extraction, hiding the erase from compensation (e2e-21).
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where("n.uuid = $episode_uuid", "n['erased_at'] IS NULL", EPISODE_NOT_MARKED)
            .set(sets)
            .return_raw("count(n) AS updated")
            .build()
        )
        rows = self._execute(query, params=params)
        return bool(rows and int(rows[0].get("updated", 0)) > 0)
