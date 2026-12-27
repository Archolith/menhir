"""Failed/pending transitions and processing-state fetches.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

from typing import Any, Mapping

from menhir.domain.recall_visibility import (
    default_recall_visibility_cypher,
    memory_retired_cypher,
)
from menhir.domain.episode_nodes import EPISODE_RECALL_VISIBLE_FIELD, menhir_queue_episode_cypher
from menhir.domain.namespace import (
    EPISODE_RECALL_NAMESPACE_FIELD,
    effective_memory_namespace_cypher,
    optional_recall_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
    tenant_scope_prefilter_cypher,
)
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.domain.verbatim_skip_status import skip_projection_map_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    EPISODE_ERASURE_CLEAR,
    episode_erasure_filter_cypher,
    episode_erasure_lookup_cypher,
)
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    EPISODE_NOT_MARKED,
    Cypher,
    EPISODE_PROCESSING_FIELDS,
    MEMORY_RETURN_FIELDS,
)
from menhir.domain.graphiti_coverage_receipt import (
    GraphitiCoverageReceipt,
    coverage_params,
    coverage_set_clauses,
)
from menhir.infrastructure.episode_failure_text import (
    GUARDED_ERROR_CYPHER,
    FailureTextGuard,
    guard_error_text,
    guard_params,
)
from menhir.infrastructure.episode_lifecycle_core import _PENDING_EPISODE_TOKEN_PATTERN


# Separate ownership evidence from the historical status-display fallback.
_RECALL_EPISODE_OWNER = f"{effective_memory_namespace_cypher('n')} AS {EPISODE_RECALL_NAMESPACE_FIELD}"


# An erased/marked episode's text and error never leave a processing read: only state
# fields, resolved_episode_uuid and erased_or_marked stay. skip_projection's own
# processing_error is cleared too, since effective_processing_row copies it over the row's.
def _hide_erased_row_details(row: dict[str, Any]) -> dict[str, Any]:
    if not row.get("erased_or_marked"):
        return row
    hidden = dict(row)
    for field in ("name", "content", "summary", "processing_error"):
        hidden[field] = None
    projection = hidden.get("skip_projection")
    if isinstance(projection, Mapping):
        hidden["skip_projection"] = {**projection, "processing_error": None}
    return hidden


class EpisodeProcessingMixin:
    """Failed/pending transitions and processing-state fetches."""

    def mark_episode_failed(
        self,
        episode_uuid: str,
        error: str,
        *,
        worker_id: str | None = None,
        transient_requeue: bool = False,
        claim_started_at: object | None = None,
        coverage: GraphitiCoverageReceipt | None = None,
        text_guard: FailureTextGuard | None = None,
    ) -> bool:
        """``text_guard`` is required when *error* can quote a message (#895)."""
        # Neo4j temporal equality includes timezone identity: a stored `Z` value round-trips
        # through the Python driver as `[UTC]` and compares unequal despite naming one instant.
        # Epoch seconds + nanoseconds preserve full instant precision for the claim fence.
        # With an instant supplied, a non-transient owner path requires it too (the transient
        # path already does); without one the legacy text is unchanged.
        if claim_started_at is not None and not transient_requeue:
            owner_instant = (
                f' AND n.processing_started_at IS NOT NULL AND {self._claim_instant_expression}))'
            )
        else:
            owner_instant = (
                f' AND (NOT $transient_requeue OR ($claim_started_at IS NOT NULL AND n.processing_started_at IS NOT NULL AND {self._claim_instant_expression}))))'
            )
        claimed = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.uuid = $episode_uuid",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
                "(($worker_id IS NULL AND NOT $transient_requeue)"
                " OR (n.processing_state = 'ENRICHING' AND n.processing_owner = $worker_id"
                + owner_instant,
            )
        )
        query = (
            (guard_error_text(claimed) if text_guard is not None else claimed)
            .set(
                (
                    "n.transient_retries = CASE WHEN $transient_requeue"
                    " THEN coalesce(toInteger(n.transient_retries), 0) + 1"
                    " ELSE n.transient_retries END",
                    "n.processing_attempts = CASE WHEN NOT $transient_requeue"
                    " THEN n.processing_attempts"
                    " WHEN coalesce(toInteger(n.processing_attempts), 0) > 0"
                    " THEN toInteger(n.processing_attempts) - 1 ELSE 0 END",
                    "n.processing_state = 'FAILED'",
                    "n.processing_stage = 'failed'",
                    "n.processing_substage = 'failed'",
                    f"n.processing_substage_started_at = {self._clock_expression}",
                    "n.processing_progress = CASE"
                    " WHEN n.processing_progress IS NULL THEN 100.0"
                    " ELSE n.processing_progress END",
                    f"n.processing_completed_at = {self._clock_expression}",
                    "n.processing_owner = null",
                    "n.processing_lease_expires_at = null",
                    f"n.processing_heartbeat_at = {self._clock_expression}",
                    "n.processing_error = "
                    + (GUARDED_ERROR_CYPHER if text_guard is not None else "$error"),
                    "n.processing_llm_active_task = null",
                    "n.processing_llm_active_kind = null",
                    "n.processing_llm_active_model = null",
                    "n.processing_llm_active_endpoint = null",
                    *coverage_set_clauses("n", "FAILED", clock_expr=self._clock_expression),
                )
            )
            .return_raw("count(n) AS updated")
            .build()
        )
        rows = self._execute(
            query,
            params={
                "episode_uuid": episode_uuid,
                "error": error,
                "worker_id": worker_id,
                "transient_requeue": transient_requeue,
                "claim_started_at": claim_started_at,
                **coverage_params(coverage),
                **(guard_params(text_guard) if text_guard is not None else {}),
            },
        )
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def mark_episode_pending(
        self,
        episode_uuid: str,
        *,
        retry_after_s: float = 0.0,
        worker_id: str | None = None,
        transient_requeue: bool = False,
        claim_started_at: object | None = None,
    ) -> bool:
        retry_clause = (
            f"n.retry_after = datetime() + duration({{seconds: {int(max(0, retry_after_s))}}})"
            if retry_after_s > 0
            else "n.retry_after = null"
        )
        native_retry = dialect_for(self.neo4j).native and retry_after_s > 0
        if native_retry:
            retry_clause = "n.retry_after = $episode_retry_at"
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.uuid = $episode_uuid",
                EPISODE_NOT_ERASED,
                EPISODE_NOT_MARKED,
                # A supplied claim instant is always checked (not only for a transient requeue), so
                # a worker whose claim expired and was re-taken cannot requeue the new claim's row.
                f"(($worker_id IS NULL AND NOT $transient_requeue) OR (n.processing_state = 'ENRICHING' AND "
                f"n.processing_owner = $worker_id AND (($claim_started_at IS NULL AND NOT $transient_requeue) "
                f"OR (n.processing_started_at IS NOT NULL AND {self._claim_instant_expression}))))",
            )
            .set(
                (
                    "n.transient_retries = CASE WHEN $transient_requeue"
                    " THEN coalesce(toInteger(n.transient_retries), 0) + 1"
                    " ELSE n.transient_retries END",
                    "n.processing_attempts = CASE WHEN NOT $transient_requeue"
                    " THEN n.processing_attempts"
                    " WHEN coalesce(toInteger(n.processing_attempts), 0) > 0"
                    " THEN toInteger(n.processing_attempts) - 1 ELSE 0 END",
                    "n.processing_state = 'PENDING'",
                    "n.processing_stage = 'queued'",
                    "n.processing_substage = 'circuit_breaker_requeue'",
                    f"n.processing_substage_started_at = {self._clock_expression}",
                    "n.processing_owner = null",
                    "n.processing_lease_expires_at = null",
                    f"n.processing_heartbeat_at = {self._clock_expression}",
                    "n.processing_error = null",
                    "n.processing_llm_active_task = null",
                    "n.processing_llm_active_kind = null",
                    "n.processing_llm_active_model = null",
                    "n.processing_llm_active_endpoint = null",
                    retry_clause,
                )
            )
            .return_raw("count(n) AS updated")
            .build()
        )
        rows = self._execute(
            query,
            params={
                "episode_uuid": episode_uuid,
                "worker_id": worker_id,
                "transient_requeue": transient_requeue,
                "claim_started_at": claim_started_at,
                **({"native_retry_seconds": int(max(0, retry_after_s))} if native_retry else {}),
            },
        )
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def fetch_episode_processing(self, episode_uuid: str) -> dict[str, Any] | None:
        rows = self._fetch_episode_processing_rows({"episode_uuid": episode_uuid}, single=True)
        return rows[0] if rows else None

    def fetch_episode_processing_batch(self, episode_uuids: list[str]) -> list[dict[str, Any]]:
        """Read processing snapshots from the same projection in one database call."""
        if not episode_uuids:
            return []
        return self._fetch_episode_processing_rows({"episode_uuids": episode_uuids}, single=False)

    def _fetch_episode_processing_rows(
        self, params: dict[str, Any], *, single: bool,
    ) -> list[dict[str, Any]]:
        # MEMORY_RETURN_FIELDS already includes processing_substage/
        # processing_substage_started_at and the active LLM task/kind/model/endpoint
        # fields (SSOT-11, see cypher.py's _PROCESSING_DETAIL_FIELDS docstring). This
        # call site used to re-add them explicitly from before that fix and was never
        # cleaned up, producing a RETURN clause with duplicate column aliases --
        # tolerated silently until now, but a genuine syntax error
        # (Neo.ClientError.Statement.SyntaxError: "Multiple result columns with the
        # same name are not supported"), caught live during a 2026-07-12 graphiti-core
        # 0.29.2 upgrade canary (this path only runs during background enrichment
        # finalize, which the offline test suite doesn't exercise against a real
        # Neo4j server).
        # The raw row is what work fences read. `extraction_skipped_for` and `skip_projection`
        # let status readers compute a verbatim-skipped client's effective state
        # (domain.verbatim_skip_status.effective_processing_row); fences ignore them.
        native = dialect_for(self.neo4j).native
        # Same as the source-memory read: FAILED stays searchable (#662). A
        # hidden status row is still available to workers, never to pending recall.
        recall_visible = " AND ".join((
            menhir_queue_episode_cypher("n"),
            EPISODE_NOT_ERASED,
            EPISODE_ERASURE_CLEAR,
            non_structural_memory_cypher("n"),
            default_recall_visibility_cypher("n", native=native),
        ))
        source_eligible = f"n.processing_state IS NOT NULL AND {recall_visible}"
        builder = (
            Cypher()
            .match("(n:Episodic)")
            # The status row is served even for an erased/marked episode (#662): the gates above
            # make source_search_eligible false for it, which is how readers learn it is hidden.
            .where("n.uuid = $episode_uuid" if single else "n.uuid IN $episode_uuids")
            .raw(episode_erasure_lookup_cypher("n"))
            .optional_match("(p:Episodic {uuid: n.extraction_skipped_for})")
            .return_fields(
                MEMORY_RETURN_FIELDS,
                _RECALL_EPISODE_OWNER,
                "n.extraction_skipped_for AS extraction_skipped_for",
                f"{skip_projection_map_cypher('p')} AS skip_projection",
                f"coalesce(({source_eligible}), false) AS source_search_eligible",
                f"coalesce(({recall_visible}), false) AS {EPISODE_RECALL_VISIBLE_FIELD}",
                "size(n.content_embedding) AS source_embedding_size",
                "n.content_embedding_model AS source_embedding_model",
                # Candidate approval (spec E3c-2 step 3) needs to tell a terminally parked
                # failure of the CURRENT failure and an erased/marked episode from a retryable one.
                "properties(n)['retry_parked_reason'] AS retry_parked_reason",
                "properties(n)['retry_parked_for'] AS retry_parked_for",
                "toString(coalesce(n.processing_completed_at, n.processing_started_at, "
                "n.queued_at, n.created_at)) AS failed_at",
                f"NOT coalesce(({EPISODE_NOT_ERASED} AND {EPISODE_ERASURE_CLEAR}), false) "
                "AS erased_or_marked",
            )
        )
        if single:
            builder.limit("1")
        rows = self._execute(builder.build(), params=params)
        return [_hide_erased_row_details(row) for row in rows]

    def fetch_relevant_pending_episodes(
        self, query: str, limit: int = 3, *, namespace: str | None = None,
        include_session: bool = True, session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        tokens = [token.lower() for token in _PENDING_EPISODE_TOKEN_PATTERN.findall(query or "")]
        if not tokens:
            normalized = (query or "").strip().lower()
            if normalized:
                tokens = [normalized]
        if not tokens:
            return []

        safe_limit = max(1, min(limit, 10))
        scope = optional_recall_namespace(namespace)
        # The index-friendly prefilter also requires a real ownership field. In
        # particular, the shared final predicate alone defaults a double-NULL row.
        # Run both before LIMIT; an unscoped caller retains its existing selection.
        scope_prefilter = [tenant_scope_prefilter_cypher("n")] if scope is not None else []
        native = dialect_for(self.neo4j).native
        # FalkorDB cannot compile the native retired predicate (a pattern comprehension) inside
        # WHERE, so it is projected first and filtered on the result.
        retired_where = [] if native else [f"NOT {memory_retired_cypher('n', native=False)}"]
        builder = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                *scope_prefilter,
                "n.processing_state IN ['PENDING', 'ENRICHING']",
                # S3.1.5/F02: only Menhir's own queue node, never an evidence-projection node.
                menhir_queue_episode_cypher("n"),
                *retired_where,
                EPISODE_NOT_ERASED,
                "coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE'",
                "coalesce(n.freshness, 'ACTIVE') <> 'GONE'",
                non_structural_memory_cypher("n"),
                tenant_scope_cypher("n"),
                "((coalesce(n.scope, '') <> '' AND n.scope <> 'SESSION') OR "
                "($include_session AND ($session_id IS NULL OR coalesce(n.session_id, '') = $session_id)))",
                "ANY(token IN $tokens"
                " WHERE toLower(coalesce(n.content, '')) CONTAINS token"
                " OR toLower(coalesce(n.name, '')) CONTAINS token)",
            )
        )
        builder.raw(episode_erasure_filter_cypher("n"))
        if native:
            builder.with_clause(f"n, ({memory_retired_cypher('n', native=True)}) AS _retired").where(
                "NOT _retired"
            )
        cypher = (
            builder
            .return_fields(
                EPISODE_PROCESSING_FIELDS,
                _RECALL_EPISODE_OWNER,
                "labels(n) AS labels",
                "n.type AS type",
                "n.scope AS scope",
                "n.session_id AS session_id",
                "n.content AS content",
                "n.summary AS summary",
                "n.resolved_episode_uuid AS resolved_episode_uuid",
            )
            .order_by("coalesce(n.processing_started_at, n.queued_at, n.created_at) ASC, n.uuid")
            .limit()
            .build()
        )
        return self._execute(
            cypher,
            params={
                "tokens": tokens, "limit": safe_limit,
                **tenant_scope_params(scope),
                "include_session": include_session, "session_id": session_id,
            },
        )
