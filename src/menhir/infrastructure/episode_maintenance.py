"""Episode maintenance, reset, and cleanup helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING as _TYPE_CHECKING

if _TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend

from typing import Any

from menhir.domain.namespace import (
    namespace_spellings,
    namespace_to_group_id,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.infrastructure.episode_lifecycle import _EpisodeGraphTime
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    departures_for_rows,
    record_departures,
)
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    episode_erasure_lookup_cypher,
    row_erasure_gate_cypher,
)
from menhir.domain.secret_scrub import ensure_scrubbed, non_refusing_policy
from menhir.domain.verbatim_skip_status import skip_projection_lookup_cypher, skip_projection_map_cypher
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    EPISODE_NOT_MARKED,
    Cypher,
    EPISODE_PROCESSING_FIELDS,
    LLM_RESET_SET,
    RETRY_STATE_RESET_SET,
    build_reset_or_fail_query,
)
from menhir.infrastructure.namespace_rebuild_erase import (
    NamespaceEraseResult,
    erase_namespace_for_rebuild,
)

#: Rows per terminal-failure sweep. Each row becomes a full-content read plus one MERGE on
#: ``:Entity`` by ``raw_capture_for``, so this bounds both the fetch and the write loop above it.
_EXHAUSTED_EPISODE_FETCH_LIMIT = 200

#: Minimum age before an orphan episode is eligible for cleanup. Inlined into the query text
#: rather than passed as a parameter so the parameter set stays exactly ``{session_id}``.
_ORPHAN_EPISODE_MIN_AGE_DAYS = 7

#: Text-bearing entries of ``EPISODE_PROCESSING_FIELDS``: withheld from recovery reads while an
#: active namespace erase holds the fence.
_PROCESSING_TEXT_FIELDS = ("n.name AS name", "n.processing_error AS processing_error")


class EpisodeMaintenanceRepository(_EpisodeGraphTime):
    """Scheduled reset, recovery, and cleanup operations."""

    neo4j: Any
    _backend: GraphBackend | None = None

    def reset_stale_enriching_episodes(self, *, max_attempts: int) -> int:
        query = build_reset_or_fail_query(
            now_expression=self._clock_expression,
            where=[
                "n.processing_state = 'ENRICHING'",
                f"(n.processing_lease_expires_at < {self._clock_expression} OR n.processing_lease_expires_at IS NULL)",
            ],
            exhausted_substage=(
                "CASE WHEN n.processing_lease_expires_at IS NULL"
                " THEN 'lease_missing_attempts_exhausted'"
                " ELSE 'lease_expired_attempts_exhausted' END"
            ),
            reset_substage=(
                "CASE WHEN n.processing_lease_expires_at IS NULL"
                " THEN 'lease_missing_reset'"
                " ELSE 'lease_expired_reset' END"
            ),
            exhausted_error=(
                "CASE WHEN n.processing_lease_expires_at IS NULL"
                " THEN 'lease_missing_reset_attempts_exhausted'"
                " ELSE 'lease_expired_reset_attempts_exhausted' END"
            ),
            reset_error=(
                "CASE WHEN n.processing_lease_expires_at IS NULL"
                " THEN 'lease_missing_reset'"
                " ELSE 'lease_expired_reset' END"
            ),
        )
        rows = self._execute(query, params={"max_attempts": max(1, max_attempts)})
        return int(rows[0].get("reset", 0)) if rows else 0

    def reset_orphaned_enriching_episodes(self, *, max_attempts: int) -> int:
        query = build_reset_or_fail_query(
            now_expression=self._clock_expression,
            where=[
                "n.processing_state = 'ENRICHING'",
                "(n.processing_owner IS NULL OR trim(toString(n.processing_owner)) = '')",
            ],
            exhausted_substage="'orphaned_reset_attempts_exhausted'",
            reset_substage="'orphaned_reset'",
            exhausted_error="'orphaned_enriching_reset_attempts_exhausted'",
            reset_error="'orphaned_enriching_reset'",
        )
        rows = self._execute(query, params={"max_attempts": max(1, max_attempts)})
        return int(rows[0].get("reset", 0)) if rows else 0

    def fail_exhausted_pending_episodes(self, *, max_attempts: int) -> int:
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state = 'PENDING'",
                "coalesce(toInteger(n.processing_attempts), 0) >= $max_attempts",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
            )
            .set(
                (
                    "n.processing_state = 'FAILED'",
                    "n.processing_stage = 'failed'",
                    "n.processing_substage = 'pending_attempts_exhausted'",
                    f"n.processing_substage_started_at = {self._clock_expression}",
                    "n.processing_progress = 100.0",
                    "n.processing_steps_completed = coalesce("
                    " toInteger(n.processing_steps_total),"
                    " coalesce(toInteger(n.processing_steps_completed), 5))",
                    *LLM_RESET_SET,
                    "n.processing_owner = null",
                    "n.processing_lease_expires_at = null",
                    f"n.processing_heartbeat_at = {self._clock_expression}",
                    "n.processing_started_at = null",
                    f"n.processing_completed_at = {self._clock_expression}",
                    "n.processing_error = CASE"
                    " WHEN n.processing_error IS NULL OR trim(toString(n.processing_error)) = ''"
                    " THEN 'pending_attempts_exhausted'"
                    " ELSE n.processing_error END",
                )
            )
            .return_raw("count(n) AS failed")
            .build()
        )
        rows = self._execute(query, params={"max_attempts": max(1, max_attempts)})
        return int(rows[0].get("failed", 0)) if rows else 0

    def force_reset_failed_episode(self, episode_uuid: str) -> bool:
        query = (
            Cypher()
            .match("(n:Episodic {uuid: $uuid})")
            .where("n.processing_state IN ['FAILED', 'PENDING']", EPISODE_NOT_ERASED, EPISODE_NOT_MARKED)
            .set(
                (
                    "n.processing_state = 'PENDING'",
                    "n.processing_stage = 'queued'",
                    "n.processing_progress = 0.0",
                    "n.processing_steps_completed = 0",
                    # Every retry, backoff and park field, so a parked row is claimable again.
                    *RETRY_STATE_RESET_SET,
                    "n.processing_owner = null",
                    "n.processing_lease_expires_at = null",
                    f"n.processing_heartbeat_at = {self._clock_expression}",
                    "n.processing_started_at = null",
                    "n.processing_completed_at = null",
                    "n.processing_error = null",
                )
            )
            .return_raw("count(n) AS reset")
            .build()
        )
        rows = self._execute(query, {"uuid": episode_uuid})
        return bool(rows and int(rows[0].get("reset", 0)) > 0)

    def erase_namespace_for_rebuild(
        self, namespace_key: str, planned: list[tuple[str, str]], *, run_id: str,
        max_unknown: int = 0,
    ) -> NamespaceEraseResult:
        """In-place rebuild (#469): erase a namespace's Graphiti layer and requeue its episodes.

        Raises ``EraseRefused`` with nothing written.
        """
        return erase_namespace_for_rebuild(
            self.neo4j, namespace_key, planned, run_id=run_id, max_unknown=max_unknown
        )

    def force_release_episode_lease(self, episode_uuid: str, *, max_attempts: int) -> bool:
        query = build_reset_or_fail_query(
            now_expression=self._clock_expression,
            match="(n:Episodic {uuid: $uuid})",
            where=["n.processing_state = 'ENRICHING'"],
            exhausted_substage="'lease_released_attempts_exhausted'",
            reset_substage="'lease_released'",
            exhausted_error="'manual_lease_release_attempts_exhausted'",
            reset_error="'manual_lease_release'",
            return_alias="released",
        )
        rows = self._execute(query, {"uuid": episode_uuid, "max_attempts": max(1, max_attempts)})
        return bool(rows and int(rows[0].get("released", 0)) > 0)

    def release_worker_episode_leases(self, worker_id: str, *, max_attempts: int) -> int:
        query = build_reset_or_fail_query(
            now_expression=self._clock_expression,
            where=[
                "n.processing_state = 'ENRICHING'",
                "n.processing_owner = $worker_id",
            ],
            exhausted_substage="'worker_shutdown_release_attempts_exhausted'",
            reset_substage="'worker_shutdown_release'",
            exhausted_error="'worker_shutdown_release_attempts_exhausted'",
            reset_error="'worker_shutdown_release'",
            return_alias="released",
        )
        rows = self._execute(query, {"worker_id": worker_id, "max_attempts": max(1, max_attempts)})
        return int(rows[0].get("released", 0)) if rows else 0

    def list_episode_processing(
        self,
        *,
        processing_states: list[str] | None = None,
        limit: int = 25,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """List episode processing rows, newest work first.

        ``namespace`` is opt-in per the namespace contract: ``None``/empty does not filter,
        preserving today's behavior. The rows carry `session_id`, `source` and the enrichment
        error text, which is tenant-identifying operational metadata rather than memory content
        -- milder than a content read, but it was reaching every silo at readonly tier.
        """
        safe_limit = max(1, min(limit, 200))
        states = [str(state).strip().upper() for state in (processing_states or []) if str(state).strip()]
        scoped = namespace_spellings(namespace) is not None
        # The listing is filtered on the raw state (it is the queue); the extra columns let
        # reporters of a row's status project a verbatim-skipped client.
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where_if(bool(states), "n.processing_state IN $states")
            .where(EPISODE_NOT_ERASED, EPISODE_NOT_MARKED)
            .where_if(scoped, tenant_scope_cypher("n"))
            # Erased rows (marker or active namespace fence) must not consume a page slot.
            .raw(row_erasure_gate_cypher("n", "n"))
            .raw(skip_projection_lookup_cypher("n", "p"))
            .return_fields(
                EPISODE_PROCESSING_FIELDS,
                "n.extraction_skipped_for AS extraction_skipped_for",
                f"{skip_projection_map_cypher('p')} AS skip_projection",
                "n.resolved_episode_uuid AS resolved_episode_uuid",
                "n.session_id AS session_id",
                "n.source AS source",
                "n.created_at AS created_at",
            )
            .order_by("coalesce(n.processing_started_at, n.queued_at, n.created_at) ASC, n.uuid")
            .limit()
            .build()
        )
        params: dict[str, Any] = {"states": states, "limit": safe_limit}
        if scoped:
            params.update(tenant_scope_params(namespace))
        return self._execute(query, params=params)

    def fetch_stale_enriching_episodes(
        self,
        *,
        include_missing_lease: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        fields = tuple(f for f in EPISODE_PROCESSING_FIELDS if f not in _PROCESSING_TEXT_FIELDS)
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state = 'ENRICHING'",
                f"(n.processing_lease_expires_at < {self._clock_expression}"
                " OR ($include_missing_lease = true AND n.processing_lease_expires_at IS NULL))",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
            )
            .raw(episode_erasure_lookup_cypher("n"))
            # Recovery keeps a fenced row (it must still be reset), but withholds its text.
            # DISTINCT collapses the fence lookup to one row per episode; `n.*` stays valid below.
            .raw("WITH DISTINCT n, (_episode_fence IS NOT NULL) AS _erase_fenced")
            .return_fields(
                fields,
                "CASE WHEN _erase_fenced THEN null ELSE n.name END AS name",
                "CASE WHEN _erase_fenced THEN null "
                "ELSE n.processing_error END AS processing_error",
                "n.source AS source",
                "n.session_id AS session_id",
            )
            .order_by("coalesce(n.processing_started_at, n.queued_at, n.created_at) ASC, n.uuid")
            .limit()
            .build()
        )
        return self._execute(query, params={"include_missing_lease": include_missing_lease, "limit": safe_limit})

    def reset_zero_extraction_episodes(self) -> int:
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state = 'READY'",
                menhir_queue_episode_cypher("n"),
                "NOT EXISTS { MATCH (n)-[]-(e:Entity) }",
                "coalesce(toInteger(n.enriched_nodes_touched), 0) <= 1",
                "coalesce(toInteger(n.enriched_edges_touched), 0) = 0",
                # A labelled policy-empty is a decided outcome, not a lost extraction.
                "n.policy_empty_reason IS NULL",
                # A verbatim skip is a decided outcome too. Both READY writers set the substage,
                # so this matches only when the skip itself made the row READY; a stale
                # extraction_skipped_for on a later normal READY does not exempt it.
                "NOT (n.processing_substage = 'verbatim_skipped'"
                " AND n.extraction_skipped_for IS NOT NULL)",
                # Store-only episodes are never extracted; resetting one would loop forever.
                "coalesce(n.extraction_mode, '') <> 'store_only'",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
            )
            .set(
                (
                    "n.processing_state = 'PENDING'",
                    "n.processing_stage = 'queued'",
                    "n.processing_progress = 0.0",
                    "n.processing_steps_completed = 0",
                    *RETRY_STATE_RESET_SET,
                    "n.processing_owner = null",
                    "n.processing_lease_expires_at = null",
                    f"n.processing_heartbeat_at = {self._clock_expression}",
                    "n.processing_error = 'zero_extraction_reset'",
                )
            )
            .return_raw("count(n) AS reset")
            .build()
        )
        rows = self._execute(query)
        return int(rows[0].get("reset", 0)) if rows else 0

    def count_pending_episodes(self, session_id: str | None = None) -> int:
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).count_pending_episodes(session_id=session_id)

    def _orphan_episode_query(
        self, session_id: str | None, min_age_days: int = _ORPHAN_EPISODE_MIN_AGE_DAYS
    ) -> tuple[Cypher, dict[str, Any]]:
        """The one predicate for orphan-episode eligibility, shared by the sweep and its preview.

        An episode carrying an :ErasureMarker is never eligible (#1255): the erasure saga
        owns it, and deleting its queue node out from under the saga would strand the marker.
        """
        params: dict[str, Any] = {}
        if session_id is not None:
            params["session_id"] = session_id
        age_days = max(_ORPHAN_EPISODE_MIN_AGE_DAYS, int(min_age_days))
        query_builder = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.scope = 'SESSION'",
                "n.processing_state = 'READY'",
                menhir_queue_episode_cypher("n"),
                "coalesce(n.user_flagged, false) = false",
                "NOT EXISTS { MATCH (n)-[]-(e:Entity) }",
                "coalesce(trim(n.content), '') = ''",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
                f"n.created_at < datetime() - duration({{days: {age_days}}})",
            )
            .where_if(session_id is not None, "n.session_id = $session_id")
        )
        return query_builder, params

    def fetch_orphan_episode_uuids(
        self, session_id: str | None = None, *, min_age_days: int = _ORPHAN_EPISODE_MIN_AGE_DAYS
    ) -> list[str]:
        """Read-only: uuids ``cleanup_orphan_episodes`` would delete now (same predicate)."""
        query_builder, params = self._orphan_episode_query(session_id, min_age_days)
        rows = self.neo4j.execute(query_builder.return_raw("n.uuid AS uuid").build(), params=params)
        return [str(r["uuid"]) for r in rows or [] if r.get("uuid")]

    def cleanup_orphan_episodes(
        self, session_id: str | None = None, *, dry_run: bool = False,
        min_age_days: int = _ORPHAN_EPISODE_MIN_AGE_DAYS,
    ) -> int:
        """Delete SESSION episodes that are edgeless, empty, and old, from the daily job.

        **Isolation is not authorization.** Two siblings forbid that inference by name --
        ``delete_coordinator`` ("Evidence that becomes unreferenced is REPORTED, never deleted")
        and ``lifecycle_decay`` ("A normal decay sweep must never delete a node for being
        isolated") -- and this sweep, which runs from the default-on daily consolidation job,
        was making it with no age bound and no journal.

        The blast radius was specific: an episode whose extraction produced no entities is
        ``READY``, unflagged, and has zero ``:Entity`` edges, because ``stamp_and_finalize``
        marks that state READY as a *success*. So the rows most likely to be destroyed were ones
        the pipeline considered correctly processed, and their text is unrecoverable -- recall
        searches ``:Entity``, and the ``:Episodic`` node is not one.

        Two conditions now gate the delete, and neither is inferable from isolation:

        - **the episode carries no text.** Isolation alone never authorizes destroying content;
          if there is text to lose, this sweep is not the thing that may lose it.
        - **the episode is at least ``_ORPHAN_EPISODE_MIN_AGE_DAYS`` old**, so a just-processed
          episode is out of reach of a sweep that runs every day.

        The deleted uuids are captured from the mutation itself and logged, so the delete is
        journalled rather than reported as a bare count.
        """
        import logging

        query_builder, params = self._orphan_episode_query(session_id, min_age_days)
        # The bound _orphan_episode_query inlined, for the journal line below.
        age_days = max(_ORPHAN_EPISODE_MIN_AGE_DAYS, int(min_age_days))
        if dry_run:
            query = query_builder.return_raw("count(n) AS eligible").build()
            rows = self._execute(query, params=params)
            return int(rows[0].get("eligible", 0)) if rows else 0
        # Read the eligible rows with the SAME shared predicate and record each departing node
        # (with its fence key, reserved twins and resolved episode) BEFORE deleting anything
        # (#895). No durable record, no delete: recording failure deletes nothing.
        # ``Cypher`` mutates in place, so the read and the delete each get their own builder.
        read_builder, params = self._orphan_episode_query(session_id, min_age_days)
        read_query = (
            read_builder
            .return_raw(
                f"n.uuid AS uuid, {fence_key_cypher('n')} AS fence_key, "
                "n.reserved_twin_uuids AS reserved_twin_uuids, "
                "n.resolved_episode_uuid AS resolved_episode_uuid"
            )
            .build()
        )
        candidates = self._execute(read_query, params=params)
        departures = departures_for_rows(candidates or [])
        if not departures:
            return 0
        try:
            record_departures(departures)
        except Exception:  # noqa: BLE001 -- without a durable record nothing is deleted
            logging.getLogger(__name__).warning(
                "cleanup_orphan_episodes recorded no departures; deleting nothing", exc_info=True
            )
            return 0
        recorded = [d.subject_uuid for d in departures if d.kind == KIND_NODE]
        # Delete only nodes that STILL match the full predicate and whose uuid was recorded.
        delete_builder, _params = self._orphan_episode_query(session_id, min_age_days)
        query = (
            delete_builder
            .where("n.uuid IN $recorded_uuids")
            .with_clause("n, n.uuid AS deleted_uuid")
            .detach_delete("n")
            .return_raw("collect(deleted_uuid) AS deleted_uuids, count(*) AS deleted")
            .build()
        )
        rows = self._execute(query, params={**params, "recorded_uuids": recorded})
        if not rows:
            return 0
        deleted = int(rows[0].get("deleted", 0))
        if deleted:
            logging.getLogger(__name__).info(
                "cleanup_orphan_episodes deleted %d empty orphan episode(s) older than %d days: %s",
                deleted,
                age_days,
                rows[0].get("deleted_uuids") or [],
            )
        return deleted

    def create_raw_capture_entity(
        self,
        episode_uuid: str,
        name: str,
        content: str,
        namespace: str,
        session_id: str,
        user_id: str,
        source: str,
        *,
        read_epoch: int,
    ) -> str | None:
        """Create a degraded raw-capture Entity for a failed episode with memorable content.

        This is called when an episode fails terminally (preflight oversize rejection,
        exhausted-retry failure) but has content worth preserving for recall.

        Args:
            episode_uuid: The failed episode's UUID (for provenance link).
            name: Short identifier for the raw capture (e.g., first 60 chars of content).
            content: Full episode text to store.
            namespace: The episode's namespace.
            session_id: Session ID for stamping.
            user_id: User ID for stamping.
            source: Source for stamping.

            read_epoch: the namespace fence epoch read together with ``content`` (G-copy,
                CF-327).

        Returns:
            UUID of the created raw-capture Entity, or None if creation failed or the erasure
            fence refused it. (Idempotent on re-failure: MERGE on raw_capture_for = episode_uuid.)
        """
        from uuid import uuid4

        from menhir.infrastructure.publish_fence import (
            CopyFenced,
            execute_copy_fenced,
        )

        name = ensure_scrubbed(name, policy=non_refusing_policy())
        content = ensure_scrubbed(content, policy=non_refusing_policy())
        entity_uuid = str(uuid4())
        # One statement (CF-327): the entity and its MENTIONS provenance exist together or not at
        # all, and only while the episode exists and is not an erase tombstone.
        query = (
            Cypher()
            .match("(ep:Episodic { uuid: $episode_uuid })")
            .where(
                "ep.erased_at IS NULL",
                "coalesce(ep.processing_substage, '') <> 'deleted_by_user'",
            )
            .merge(
                "(n:Entity { raw_capture_for: $episode_uuid })"
            )
            .on_create_set(
                (
                    "n.uuid = $entity_uuid",
                    "n.name = $name",
                    "n.content = $content",
                    "n.type = 'ENTITY'",
                    "n.scope = 'SESSION'",
                    "n.raw_capture = true",
                    # BOTH tenancy properties. `namespace` alone is the defense-in-depth
                    # stamp; `group_id` is the load-bearing isolation boundary, and it is
                    # what every namespace-scoped READ predicates on (see
                    # domain/namespace.py and memory_queries.search_episode_embeddings).
                    # This was the ONE :Entity writer of eight that omitted it, so raw
                    # captures were invisible to exactly the scoped recall they exist to
                    # be found by.
                    "n.group_id = $group_id",
                    "n.namespace = $namespace",
                    "n.session_id = $session_id",
                    "n.user_id = $user_id",
                    "n.source = $source",
                    f"n.created_at = {self._clock_expression}",
                    "n.freshness = 'ACTIVE'",
                )
            )
            .merge("(ep)-[:MENTIONS]->(n)")
            .return_raw("n.uuid AS entity_uuid")
            .build()
        )
        params = {
            "episode_uuid": episode_uuid,
            "entity_uuid": entity_uuid,
            "name": name,
            "content": content,
            "namespace": namespace,
            "group_id": namespace_to_group_id(namespace),
            "session_id": session_id,
            "user_id": user_id,
            "source": source,
        }
        import logging

        log = logging.getLogger(__name__)
        fence_key = str(namespace or "").strip() or "default"
        try:
            exec_params = self._native_params(params)
            rows = execute_copy_fenced(
                self.neo4j, fence_key, read_epoch, [episode_uuid],
                lambda tx: tx.execute(query, exec_params),
            )
            if rows:
                captured_uuid = rows[0].get("entity_uuid")
                return str(captured_uuid) if captured_uuid else None
        except CopyFenced as fenced:
            log.info(
                "Raw capture for episode %s refused by the erasure fence (%s)",
                episode_uuid,
                fenced.reason,
            )
        except (OSError, RuntimeError) as e:
            # Capture failure must not break the failure handling itself
            log.warning(
                "Failed to create raw-capture entity for episode %s: %s",
                episode_uuid,
                e,
            )
        return None

    def mark_raw_capture_superseded(self, episode_uuid: str) -> bool:
        """Mark raw-capture entities for this episode as GONE when repair succeeds.

        Called after a previously-failed episode is requeued and succeeds, so the
        degraded copy never shadows the enriched result.
        """
        query = (
            Cypher()
            .match("(entity:Entity { raw_capture_for: $episode_uuid })")
            .set("entity.freshness = 'GONE'")
            .return_raw("count(entity) AS updated")
            .build()
        )
        try:
            rows = self._execute(query, params={"episode_uuid": episode_uuid})
            return bool(rows and int(rows[0].get("updated", 0)) > 0)
        except (OSError, RuntimeError) as e:
            import logging

            logging.getLogger(__name__).warning(
                "Failed to mark raw-capture superseded for episode %s: %s",
                episode_uuid,
                e,
            )
        return False

    def fetch_exhausted_pending_episodes(
        self, *, max_attempts: int, limit: int = _EXHAUSTED_EPISODE_FETCH_LIMIT
    ) -> list[dict[str, Any]]:
        """Fetch episodes that will be marked as exhausted.

        Bounded: the caller creates one raw-capture entity per row, so an unbounded fetch of
        full episode content feeds an unbounded per-row MERGE. Ordered by ``queued_at`` so
        successive sweeps drain the backlog oldest-first instead of re-reading the same page.

        Returns:
            List of dicts with uuid, content, session_id, user_id, source, namespace.
        """
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state = 'PENDING'",
                "coalesce(toInteger(n.processing_attempts), 0) >= $max_attempts",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
            )
            # The fence epoch is read with the content it guards (G-copy, CF-327).
            .return_raw(
                "n.uuid AS episode_uuid, n.content AS content, "
                "n.session_id AS session_id, n.user_id AS user_id, "
                "n.source AS source, n.namespace AS namespace, "
                "head(COLLECT { MATCH (f:EvidenceNamespaceFence) WHERE f.namespace_key = "
                + fence_key_cypher("n")
                + " RETURN coalesce(f.erasure_epoch, 0) }) AS fence_epoch"
            )
            .order_by("coalesce(n.queued_at, n.created_at) ASC, n.uuid")
            .limit()
            .build()
        )
        rows = self._execute(
            query, params={"max_attempts": max(1, max_attempts), "limit": limit}
        )
        return list(rows) if rows else []
