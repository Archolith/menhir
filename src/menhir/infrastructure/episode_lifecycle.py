"""Episode lifecycle state machine helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING as _TYPE_CHECKING

if _TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from menhir.domain.namespace import (
    namespace_to_group_id,
    normalize_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.recall_visibility import default_recall_visibility_cypher, memory_retired_cypher
from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.ingest import EXTRACTION_MODE_STORE_ONLY
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION, ensure_scrubbed
from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.domain.self_identity import inferred_self_uuid_for_namespace
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.domain.utils import source_confidence_for
from menhir.domain.verbatim_skip_status import skip_projection_map_cypher
from menhir.infrastructure.falkor import FalkorLiteRepository, decode_instant, encode_instant
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    EPISODE_NOT_MARKED,
    Cypher,
    EPISODE_PROCESSING_FIELDS,
    EPISODE_RETRY_FIELDS,
    LLM_RESET_SET,
    MEMORY_RETURN_FIELDS,
    non_derived_view_cypher,
)
from menhir.infrastructure.erasure_fence import (
    fence_key_cypher,
    fence_lock_cypher,
    warn_if_on_event_loop,
    marker_absent_for_param_cypher,
)
from menhir.domain.graphiti_replay_receipt import (
    CONTEXT_TWIN_FIELDS,
    FINALIZE_INTERRUPTED,
    REUSABLE_TWIN_FIELDS,
    TWIN_PREFIX,
)
from menhir.domain.graphiti_coverage_receipt import (
    GraphitiCoverageReceipt,
    coverage_params,
    coverage_set_clauses,
)
from menhir.infrastructure.publish_fence import (
    LINK_COMPLETION_OUTCOMES,
    ClaimFence,
    FenceLost,
    GateFence,
    run_fenced_call,
)

logger = logging.getLogger(__name__)

# READY with receipt (#469): the twin read, the queue update (the same SET as ``mark_episode_ready``)
# and the twin receipt write. They run after the fence lock and re-check, in one transaction.
READY_TWIN_READ_CYPHER = (
    "MATCH (t:Episodic {uuid: $twin_uuid}) WHERE " + fence_key_cypher("t") + " = $namespace_key "
    "RETURN t." + TWIN_PREFIX + "pending_capture_id AS pending_capture_id, "
    + marker_absent_for_param_cypher("twin_uuid") + " AS no_marker"
)
_READY_TWIN_READ_CYPHER_NATIVE = (
    "MATCH (t:Episodic {uuid: $twin_uuid}) WHERE " + fence_key_cypher("t") + " = $namespace_key "
    "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: $twin_uuid}) "
    "RETURN t." + TWIN_PREFIX + "pending_capture_id AS pending_capture_id, "
    "count(_em) = 0 AS no_marker"
)
READY_QUEUE_CYPHER = (
    "MATCH (n:Episodic) WHERE n.uuid = $episode_uuid AND " + EPISODE_NOT_MARKED + " "
    "AND n.processing_state = 'ENRICHING' AND n.processing_owner = $worker_id "
    "AND n.processing_started_at IS NOT NULL "
    "AND n.processing_started_at.epochSeconds = datetime($claim_started_at).epochSeconds "
    "AND n.processing_started_at.nanosecond = datetime($claim_started_at).nanosecond "
    "SET n.processing_state = 'READY', n.processing_stage = 'ready', "
    "n.processing_substage = 'complete', n.processing_substage_started_at = datetime(), "
    "n.processing_progress = 100.0, "
    "n.processing_steps_completed = coalesce(toInteger(n.processing_steps_total), 5), "
    "n.processing_completed_at = datetime(), n.processing_owner = null, "
    "n.processing_lease_expires_at = null, n.processing_heartbeat_at = datetime(), "
    "n.processing_error = null, n.processing_llm_active_task = null, "
    "n.processing_llm_active_kind = null, n.processing_llm_active_model = null, "
    "n.processing_llm_active_endpoint = null, "
    "n.resolved_episode_uuid = $resolved_episode_uuid, "
    "n.enriched_nodes_touched = $nodes_touched, n.enriched_edges_touched = $edges_touched, "
    "n.policy_empty_reason = $policy_empty_reason "
    ", " + ", ".join(coverage_set_clauses("n", "READY")) + " "
    "RETURN count(n) AS updated"
)
_READY_QUEUE_CYPHER_NATIVE = (
    "MATCH (n:Episodic {uuid: $episode_uuid}) "
    "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: n.uuid}) "
    "WITH n, _em WHERE _em IS NULL "
    "AND n.processing_state = 'ENRICHING' AND n.processing_owner = $worker_id "
    "AND n.processing_started_at IS NOT NULL AND n.processing_started_at = $claim_started_at "
    "SET n.processing_state = 'READY', n.processing_stage = 'ready', "
    "n.processing_substage = 'complete', n.processing_substage_started_at = $episode_now, "
    "n.processing_progress = 100.0, "
    "n.processing_steps_completed = coalesce(toInteger(n.processing_steps_total), 5), "
    "n.processing_completed_at = $episode_now, n.processing_owner = null, "
    "n.processing_lease_expires_at = null, n.processing_heartbeat_at = $episode_now, "
    "n.processing_error = null, n.processing_llm_active_task = null, "
    "n.processing_llm_active_kind = null, n.processing_llm_active_model = null, "
    "n.processing_llm_active_endpoint = null, "
    "n.resolved_episode_uuid = $resolved_episode_uuid, "
    "n.enriched_nodes_touched = $nodes_touched, n.enriched_edges_touched = $edges_touched, "
    "n.policy_empty_reason = $policy_empty_reason "
    ", " + ", ".join(coverage_set_clauses("n", "READY", clock_expr="$episode_now")) + " "
    "RETURN count(n) AS updated"
)
#: Queue-guard failures: the claim is no longer ours. Anything else is an erase.
_NOT_OWNER_REASONS = frozenset(
    {"queue_node_missing", "not_enriching", "owner_changed", "claim_instant_changed"}
)


def _ready_twin_cypher() -> str:
    names = ("replay_outcome", "replay_reason", *CONTEXT_TWIN_FIELDS, *REUSABLE_TWIN_FIELDS)
    sets = ", ".join(f"t.{TWIN_PREFIX}{name} = ${name}" for name in names)
    return f"MATCH (t:Episodic {{uuid: $twin_uuid}}) SET {sets} RETURN count(t) AS written"

#: Canonical name for the per-namespace self :Entity (matches the extraction prompt's "user" subject
#: convention, so a materialized first-person View reads naturally).
_SELF_ENTITY_NAME = "user"

#: An episode the source-embedding repair stopped listing (#921) is listed again after this long.
SOURCE_EMBEDDING_FAILURE_COOLDOWN = "P7D"

#: Version of the scrubbed queue episode as a source artifact (ADR 0011).
QUEUE_SOURCE_CAPTURE_VERSION = 1


def source_embedding_population_cypher() -> tuple[str, ...]:
    """Predicates over ``n`` for the episodes that should carry a source-memory vector.

    Shared by the embedding listing and the snapshot coverage read, so coverage counts exactly the
    population the repair would ever embed. Tenancy is left to the caller.
    """
    return (
        "(n:Episodic)",
        "trim(coalesce(n.content, '')) <> ''",
        menhir_queue_episode_cypher("n"),
        "n.processing_state IS NOT NULL",
        EPISODE_NOT_ERASED,
        # Never send erase-sealed text to the embedder (the write would be refused anyway).
        EPISODE_NOT_MARKED,
        non_structural_memory_cypher("n"),
        # A retired episode still needs its embedding, because recall_history and timeline
        # query anchoring are vector searches over it.
        # Neo4j rendering: the FalkorDB callers (turn_evidence, the *_falkor listings) drop the
        # clauses carrying ``EXISTS {`` and apply their own visibility terms.
        default_recall_visibility_cypher("n", include_retired=True, native=False),
    )


#: A vector carries a current receipt only when the receipt was written with this vector.
#: Required because a pre-receipt writer can replace the vector and leave the old receipt.
#: Shared by snapshot coverage and the re-embed listing. Binds ``$embedding_version``.
VECTOR_RECEIPT_CURRENT_CYPHER = (
    "n.ingest_embedding_input_version = $embedding_version"
    " AND toStringOrNull(n.ingest_embedding_input_sha256) =~ '^[0-9a-f]{64}$'"
    " AND n.ingest_embedding_input_at IS NOT NULL"
    " AND n.ingest_embedding_input_at = n.content_embedding_at"
)

#: Sentinel: the caller did not condition the write on the vector it observed.
UNCHECKED = object()

_PENDING_EPISODE_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_]{3,}")

#: Context-window errors an OPERATOR can clear without the payload changing -- local
#: llama.cpp/server phrasing, where the server was started with too small an n_ctx. Reloading
#: the model with a larger window makes the SAME episode succeed, which is why these alone earn
#: the extended retry budget (`get_context_window_retry_attempts`).
_RECOVERABLE_CONTEXT_WINDOW_MARKERS = (
    "cannot truncate prompt",
    "n_keep",
    "n_ctx",
    "available context window",
    "exceeds the available context window",
    "exceeds the available context",
)

#: A hosted provider refusing the request against a fixed model limit. Also a context-window
#: error, but NOT operator-clearable: the ceiling is not ours to raise, and re-sending the same
#: payload fails identically. These must classify as terminal WITHOUT earning extra retries.
_PROVIDER_CONTEXT_LIMIT_MARKERS = (
    "maximum context length",
    "context_length_exceeded",
    "reduce the length of the messages",
)

#: Retries for TRANSIENT conditions (provider outage, circuit-open, backpressure) do not consume
#: the genuine-failure budget (#79/#70): `processing_attempts` is refunded when the requeue is
#: transient, so an outage that ends can never have parked an episode on its own. Termination
#: instead rides this separate, much larger counter — a permanently dead provider must still stop
#: consuming claim cycles eventually.
TRANSIENT_RETRY_CAP = 20

#: The failure timestamp the retry job orders FAILED candidates by (#925). Every writer that moves
#: an episode into FAILED stamps `processing_completed_at = datetime()`, so a fresh failure always
#: changes this value.
_FAILED_AT = "coalesce(n.processing_completed_at, n.processing_started_at, n.queued_at, n.created_at)"

#: A parked retry candidate is re-examined after this long, so a raised attempt cap or a
#: classifier change can still pick it up without an operator requeue (#925).
RETRY_PARK_RECHECK_S = 24 * 3600

#: The twin link finalize-from-link reads (`linked_twin_artifact`): the queue node names its twin
#: and the twin exists. Shared with the retry candidate query so the two cannot drift (#1007).
_TWIN_LINK_SET = "n.resolved_episode_uuid IS NOT NULL"
_TWIN_LINK_MATCH = "(g:Episodic {uuid: n.resolved_episode_uuid})"
#: #905: a link is a completion only when the publish recorded a completing extraction outcome or
#: the twin MENTIONS an entity. An empty twin with a collapsed outcome, or with none (a link written
#: before #905), is not; finalize-from-link clears it and re-extracts. Needs `n` and `g` bound.
_TWIN_LINK_OUTCOME_OK = (
    "coalesce(n.resolved_extraction_outcome, '') IN ["
    + ", ".join(f"'{o}'" for o in LINK_COMPLETION_OUTCOMES)
    + "]"
)
_TWIN_LINK_COMPLETE = f"({_TWIN_LINK_OUTCOME_OK} OR EXISTS {{ MATCH (g)-[:MENTIONS]->(:Entity) }})"
_HAS_COMPLETED_TWIN_LINK = (
    f"({_TWIN_LINK_SET} AND EXISTS {{ MATCH {_TWIN_LINK_MATCH} WHERE {_TWIN_LINK_COMPLETE} }})"
)


def twin_link_completed(artifact: dict[str, Any]) -> bool:
    """Whether a ``linked_twin_artifact`` result is a completion (#905).

    The repository computes ``completed`` with the same predicate the retry candidate tier uses.
    An artifact without the key (an adapter predating #905) counts as a completion only when it
    names an entity or an edge.
    """
    if "completed" in artifact:
        return bool(artifact.get("completed"))
    return bool(artifact.get("entity_uuids") or artifact.get("edge_uuids"))

#: Retry candidate tier (#925, #1007). 0: not parked for this failure. 1: parked, but a completed
#: twin link now exists, so finalize-from-link can close it (#905: a collapsed link is not one).
#: A row parked as `exhausted` has no attempt left and the worker's claim would refuse it, so it
#: waits for the normal recheck instead of being re-admitted every tick. 2: parked and due for its
#: recheck. 3: parked (excluded). Rows are ordered by tier first, so a recheck herd cannot crowd
#: out tiers 0 and 1.
_RETRY_TIER = (
    "CASE WHEN (properties(n)['retry_parked_for'] IS NULL"
    f" OR properties(n)['retry_parked_for'] <> toString({_FAILED_AT})) THEN 0"
    f" WHEN {_HAS_COMPLETED_TWIN_LINK}"
    " AND coalesce(properties(n)['retry_parked_reason'], '') <> 'exhausted' THEN 1"
    " WHEN properties(n)['retry_parked_at']"
    " < datetime() - duration({seconds: $park_recheck_s}) THEN 2"
    " ELSE 3 END"
)


def is_recoverable_context_window_error(error: object | None) -> bool:
    """Return True for a context-window error a config change could clear.

    Gates the EXTENDED retry budget. Deliberately narrower than
    `is_context_window_error_text`: retrying an unchanged payload against a hosted
    provider's fixed limit burns attempts and cannot ever succeed.
    """
    if error is None:
        return False
    error_text = str(error).lower()
    return any(marker in error_text for marker in _RECOVERABLE_CONTEXT_WINDOW_MARKERS)


def is_context_window_error_text(error: object | None) -> bool:
    """Return True when the error text indicates a context-window mismatch, from any source.

    Covers both local server misconfiguration and a hosted provider's hard limit. Used for
    CLASSIFICATION (these are terminal). For retry-budget decisions use
    `is_recoverable_context_window_error` instead -- only the local variant is retryable.

    The provider markers were missing until 2026-07-28, so an OpenAI 400
    `context_length_exceeded` fell through every list to the `manual_review` default. That
    still parked the episode correctly, so no retry behaviour depended on the gap; the
    classification was simply less accurate than it looked.
    """
    if error is None:
        return False
    error_text = str(error).lower()
    return is_recoverable_context_window_error(error) or any(
        marker in error_text for marker in _PROVIDER_CONTEXT_LIMIT_MARKERS
    )


class _EpisodeGraphTime:
    """Shared clocks for the episode owners' explicit native query templates."""

    neo4j: Any
    _backend: GraphBackend | None = None

    @property
    def _clock_expression(self) -> str:
        return dialect_for(self.neo4j).now("episode_now")

    @property
    def _lease_deadline_expression(self) -> str:
        return (
            "$episode_deadline" if isinstance(self.neo4j, FalkorLiteRepository)
            else "datetime() + duration({seconds: $lease_seconds})"
        )

    @property
    def _claim_instant_expression(self) -> str:
        if isinstance(self.neo4j, FalkorLiteRepository):
            return "n.processing_started_at = $claim_started_at"
        return (
            "n.processing_started_at.epochSeconds = datetime($claim_started_at).epochSeconds"
            " AND n.processing_started_at.nanosecond = datetime($claim_started_at).nanosecond"
        )

    @property
    def _within_enrichment_window_expression(self) -> str:
        return (
            "n.processing_started_at > $episode_oldest_start" if isinstance(self.neo4j, FalkorLiteRepository)
            else "datetime() < n.processing_started_at + duration({seconds: $max_enrichment_seconds})"
        )

    @property
    def _park_recheck_cutoff_expression(self) -> str:
        return (
            "$episode_park_recheck_cutoff" if isinstance(self.neo4j, FalkorLiteRepository)
            else "datetime() - duration({seconds: $park_recheck_s})"
        )

    def _native_params(self, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if not isinstance(self.neo4j, FalkorLiteRepository):
            return params
        now = datetime.now(UTC)
        out = dict(params or {})
        out["episode_now"] = encode_instant(now)
        out["fence_now"] = out["episode_now"]
        if "lease_seconds" in out:
            out["episode_deadline"] = encode_instant(now + timedelta(seconds=out["lease_seconds"]))
        if "max_enrichment_seconds" in out:
            out["episode_oldest_start"] = encode_instant(now - timedelta(seconds=out["max_enrichment_seconds"]))
        if "park_recheck_s" in out:
            out["episode_park_recheck_cutoff"] = encode_instant(
                now - timedelta(seconds=out["park_recheck_s"])
            )
        if "native_retry_seconds" in out:
            out["episode_retry_at"] = encode_instant(now + timedelta(seconds=out.pop("native_retry_seconds")))
        for name in ("reference_time", "claim_started_at"):
            if out.get(name) is not None:
                out[name] = encode_instant(out[name])
        return out

    @staticmethod
    def _native_not_marked_query(query: str) -> str:
        """Rewrite EPISODE_NOT_MARKED on MATCH (n:Episodic...) queries for FalkorDB 4.22.1."""
        if EPISODE_NOT_MARKED not in query:
            return query
        rewritten = re.sub(
            r"(MATCH\s*\(\s*n\s*:\s*Episodic(?:\s*\{[^}]*\})?\s*\))",
            r"\1 OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: n.uuid}) WITH n, _em",
            query,
            count=1,
        )
        return rewritten.replace(EPISODE_NOT_MARKED, "_em IS NULL")

    def _execute(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        executor: Any = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        target = executor or self.neo4j
        if isinstance(self.neo4j, FalkorLiteRepository):
            query = self._native_not_marked_query(query)
        return target.execute(query, params=self._native_params(params), **kwargs)


class EpisodeLifecycleRepository(_EpisodeGraphTime):
    """Episode creation, claiming, and state transitions."""

    def create_pending_episode(
        self,
        *,
        episode_uuid: str,
        name: str,
        content: str,
        session_id: str,
        user_id: str,
        source: str,
        source_confidence: float,
        diff: str | None = None,
        user_flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str = "default",
        reference_time: datetime | None = None,
        turn_role: str | None = None,
        ingest_key: str | None = None,
        ingest_request_sha256: str | None = None,
        extraction_mode: str | None = None,
    ) -> str:
        content = ensure_scrubbed(content)
        diff = ensure_scrubbed(diff)
        ingest_key_set = (
            "            , n.ingest_key = $ingest_key,\n"
            "                n.ingest_request_sha256 = $ingest_request_sha256\n"
            if ingest_key is not None
            else ""
        )
        params: dict[str, Any] = {
            "episode_uuid": episode_uuid,
            "name": name,
            "content": content,
            "diff": diff,
            "session_id": session_id,
            "user_id": user_id,
            "source": source,
            "turn_role": turn_role,
            "source_confidence": source_confidence,
            "user_flagged": user_flagged,
            "bootstrap_scope": bootstrap_scope,
            "namespace": namespace,
            "reference_time": reference_time,
            "extraction_mode": extraction_mode,
            "source_capture_version": QUEUE_SOURCE_CAPTURE_VERSION,
        }
        if ingest_key is not None:
            params["ingest_key"] = ingest_key
            params["ingest_request_sha256"] = ingest_request_sha256
        self._execute(
            f"""
            // CF-158 criterion 1, sibling label. `:Episodic.uuid` has no uniqueness constraint
            // either -- the duplicate census in that finding counted BOTH labels -- so this
            // carries the identical hazard as the TEMPORAL `:Entity` writes. Fixing one and
            // leaving this one is trap T26 exactly: the instance gets fixed, the class does not.
            MERGE (n:Episodic {{uuid: $episode_uuid}})
            ON CREATE SET
                n.name = $name,
                n.type = 'EPISODIC',
                n.scope = 'SESSION',
                n.content = $content,
                n.diff = $diff,
                n.source = $source,
                n.turn_role = $turn_role,
                n.source_confidence = $source_confidence,
                n.user_flagged = $user_flagged,
                n.bootstrap_scope = $bootstrap_scope,
                n.session_id = $session_id,
                n.user_id = $user_id,
                n.namespace = $namespace,
                n.created_at = {self._clock_expression},
                n.last_accessed = {self._clock_expression},
                n.sharpness = 0.0,
                n.edge_count = 0,
                n.processing_state = 'PENDING',
                n.processing_stage = 'queued',
                n.processing_progress = 0.0,
                n.processing_steps_total = 5,
                n.processing_steps_completed = 0,
                n.processing_llm_tasks_attempt = 0,
                n.processing_llm_tasks_total = 0,
                n.processing_llm_last_task_at = null,
                n.processing_attempts = 0,
                n.queued_at = {self._clock_expression},
                n.reference_time = $reference_time,
                n.processing_owner = null,
                n.processing_lease_expires_at = null,
                n.processing_heartbeat_at = {self._clock_expression},
                n.processing_error = null,
                n.resolved_episode_uuid = null,
                n.enrichment_priority = 'P1',
                n.enriched_nodes_touched = 0,
                n.enriched_edges_touched = 0,
                n.ingest_source_capture_version = $source_capture_version,
                n.extraction_mode = $extraction_mode
            """
            + ingest_key_set,
            params=params,
        )
        return episode_uuid

    def find_episode_by_ingest_key(self, ingest_key: str) -> dict | None:
        """The anchor `:Episodic` stamped with this ingest key, or None (unique by constraint)."""
        # The replay REPORTS the anchor's status, so it carries what effective_processing_row
        # needs to project a verbatim-skipped client onto its evidence projection.
        rows = self._execute(
            f"""
            MATCH (n:Episodic {{ingest_key: $ingest_key}})
            OPTIONAL MATCH (p:Episodic {{uuid: n.extraction_skipped_for}})
            RETURN n.uuid AS uuid,
                   n.processing_state AS processing_state,
                   n.processing_substage AS processing_substage,
                   n.extraction_skipped_for AS extraction_skipped_for,
                   {skip_projection_map_cypher("p")} AS skip_projection,
                   n.namespace AS namespace,
                   n.ingest_request_sha256 AS ingest_request_sha256
            LIMIT 1
            """,
            params={"ingest_key": ingest_key},
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "uuid": row["uuid"],
            "processing_state": row["processing_state"],
            "processing_substage": row.get("processing_substage"),
            "extraction_skipped_for": row.get("extraction_skipped_for"),
            "skip_projection": row.get("skip_projection"),
            "namespace": row["namespace"],
            "ingest_request_sha256": row["ingest_request_sha256"],
        }

    def episode_has_content_embedding(self, episode_uuid: str, model: str | None = None) -> bool:
        """Whether this Menhir-owned `:Episodic` node already carries a content embedding.

        With ``model``, an embedding stamped by a DIFFERENT model does not count, so the ingest
        step re-embeds it instead of keeping a vector from another space (audit F2).
        """
        if model is None:
            rows = self._execute(
                """
                MATCH (n:Episodic {uuid: $uuid})
                RETURN n.content_embedding IS NOT NULL AS has_embedding
                """,
                params={"uuid": episode_uuid},
            )
        else:
            rows = self._execute(
                """
                MATCH (n:Episodic {uuid: $uuid})
                RETURN n.content_embedding IS NOT NULL
                       AND coalesce(n.content_embedding_model, '') = $model AS has_embedding
                """,
                params={"uuid": episode_uuid, "model": model},
            )
        return bool(rows and rows[0].get("has_embedding"))

    def set_episode_content_embedding(
        self,
        episode_uuid: str,
        embedding: list[float],
        model: str,
        *,
        expected_content: str | None = None,
        embedding_input_sha256: str | None = None,
        expected_embedding_at: Any = UNCHECKED,
    ) -> bool:
        """Stamp a content embedding onto Menhir's own `:Episodic` queue node.

        ``expected_embedding_at`` (``toString`` of the listed ``content_embedding_at``, or None for
        no vector) makes the write conditional on the vector being the one the caller listed, so a
        replacement written by another process after listing is never overwritten.

        The evidence-projection guard in the WHERE clause is the backstop: evidence
        projections are an entity source, not memory (ADR 0001), and must never be
        embedded into the source-memory lane. With ``expected_content``, the write happens only
        while the node still holds exactly that content, so a vector computed from text read
        earlier is never stamped onto changed text. A worker-supplied prepared-input digest
        is recorded with the vector only when that comparison is present. A replacement
        without a digest removes the preceding vector's receipt. The receipt carries the
        vector's write time, so a pre-receipt writer that replaces the vector without
        touching the receipt leaves a receipt that no longer matches ``content_embedding_at``.
        """
        native = isinstance(self.neo4j, FalkorLiteRepository)
        marker_lookup = (
            "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: n.uuid})\n"
            "            WITH n, f, _em"
            if native else ""
        )
        not_marked_expr = "_em IS NULL" if native else EPISODE_NOT_MARKED
        rows = self._execute(
            f"""
            MATCH (n:Episodic {{uuid: $uuid}})
            WITH n
            {fence_lock_cypher(fence_key_cypher("n"), now_expression=self._clock_expression)}
            WITH n, f
            {marker_lookup}
            WHERE NOT coalesce(n.is_evidence_projection, false)
              AND {menhir_queue_episode_cypher()}
              AND coalesce(size(f.erasing_ops), 0) = 0
              AND {EPISODE_NOT_ERASED}
              AND {not_marked_expr}
              AND ($expected_content IS NULL OR n.content = $expected_content)
              AND ($check_embedding_at = false
                   OR coalesce(toString(n.content_embedding_at), '')
                      = coalesce($expected_embedding_at, ''))
            WITH n, {self._clock_expression} AS embedded_at
            SET n.content_embedding = $embedding,
                n.content_embedding_model = $model,
                n.content_embedding_at = embedded_at,
                n.ingest_embedding_input_version = $embedding_input_version,
                n.ingest_embedding_input_sha256 = $embedding_input_sha256,
                n.ingest_embedding_input_at = CASE
                    WHEN $embedding_input_version IS NULL THEN null ELSE embedded_at END
            REMOVE n.source_embedding_failures, n.source_embedding_last_failed_at
            RETURN n.uuid AS uuid
            """,
            params={
                "uuid": episode_uuid,
                "fence_nonce": uuid.uuid4().hex,
                "embedding": embedding,
                "model": model,
                "expected_content": expected_content,
                "check_embedding_at": expected_embedding_at is not UNCHECKED,
                "expected_embedding_at": (
                    None if expected_embedding_at is UNCHECKED else expected_embedding_at
                ),
                "embedding_input_version": (
                    SOURCE_EMBEDDING_INPUT_VERSION
                    if expected_content is not None and embedding_input_sha256 is not None
                    else None
                ),
                "embedding_input_sha256": (
                    embedding_input_sha256 if expected_content is not None else None
                ),
            },
        )
        return bool(rows)

    def record_source_embedding_failures(
        self, episode_uuids: list[str], limit: int | None = None,
    ) -> dict[str, int]:
        """Bump the repair-failure count and stamp the attempt time on each episode (#921).

        Read by ``list_episodes_missing_content_embedding(max_failures=...)``; cleared by a
        successful ``set_episode_content_embedding``. Returns ``{uuid: new count}`` for the episodes whose
        count reached ``limit`` (just excluded from the listing); empty when ``limit`` is None.
        """
        if not episode_uuids:
            return {}
        if isinstance(self.neo4j, FalkorLiteRepository):
            rows = self._execute(
                f"""
                MATCH (n:Episodic)
                WHERE n.uuid IN $uuids
                SET n.source_embedding_failures = coalesce(n.source_embedding_failures, 0) + 1,
                    n.source_embedding_last_failed_at = {self._clock_expression}
                RETURN n.uuid AS uuid, n.source_embedding_failures AS failures
                """,
                params={"uuids": list(episode_uuids)},
            )
        else:
            rows = self.neo4j.execute(
                """
                MATCH (n:Episodic)
                WHERE n.uuid IN $uuids
                SET n.source_embedding_failures = coalesce(n.source_embedding_failures, 0) + 1,
                    n.source_embedding_last_failed_at = datetime()
                RETURN n.uuid AS uuid, n.source_embedding_failures AS failures
                """,
                params={"uuids": list(episode_uuids)},
            )
        if limit is None:
            return {}
        return {str(r["uuid"]): int(r["failures"]) for r in rows
                if int(r.get("failures") or 0) >= limit}

    def episodic_twin_uuids(self, node_uuid: str) -> list[str]:
        """The other `:Episodic` node(s) of the same memory, in the same namespace (read-only).

        Each memory has Menhir's queue node and the Graphiti episode it resolves to
        (`resolved_episode_uuid`). Erasing one must erase the other: the Graphiti episode keeps the
        verbatim content (audit Q1 / #119). Returns the Graphiti episode for a queue node and the
        queue node(s) for a Graphiti episode; nothing for any other uuid. A twin in a different
        canonical namespace is never returned -- the erasure was authorized for the target's silo.
        """
        rows = self._execute(
            """
            MATCH (n:Episodic {uuid: $uuid})
            OPTIONAL MATCH (g:Episodic)
            WHERE n.resolved_episode_uuid IS NOT NULL AND g.uuid = n.resolved_episode_uuid
            OPTIONAL MATCH (q:Episodic)
            WHERE q.resolved_episode_uuid = n.uuid
            WITH n, [t IN collect(DISTINCT g) + collect(DISTINCT q) WHERE t IS NOT NULL] AS twins
            UNWIND CASE WHEN size(twins) = 0 THEN [null] ELSE twins END AS t
            RETURN n.namespace AS n_namespace, n.group_id AS n_group_id,
                   t.uuid AS uuid, t.namespace AS t_namespace, t.group_id AS t_group_id
            """,
            params={"uuid": node_uuid},
        )

        def silo(namespace: object, group_id: object) -> str:
            # Same precedence as the delete cascade's namespace key: namespace, then group_id.
            return normalize_namespace(namespace if namespace is not None else group_id)

        twins: list[str] = []
        for row in rows:
            twin = row.get("uuid")
            if not twin or twin == node_uuid or twin in twins:
                continue
            if silo(row.get("t_namespace"), row.get("t_group_id")) != silo(
                row.get("n_namespace"), row.get("n_group_id")
            ):
                continue
            twins.append(str(twin))
        return twins

    def episode_erased_by_user(self, episode_uuid: str) -> bool:
        """True when the queue node was flipped by an erase (substage deleted_by_user)."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid},
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def link_erased_twin(self, episode_uuid: str, resolved_episode_uuid: str) -> bool:
        """Guarded write: link an erased queue node to its Graphiti twin and flag compensation."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
              AND n.resolved_episode_uuid IS NULL
            SET n.resolved_episode_uuid = $resolved,
                n.erasure_compensation_pending = true
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid, "resolved": resolved_episode_uuid},
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def list_erased_twin_compensations(self, limit: int) -> list[dict]:
        """Erased queue nodes whose linked twin still needs erasing."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic)
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
              AND n.erasure_compensation_pending = true
            RETURN n.uuid AS uuid, n.resolved_episode_uuid AS resolved_episode_uuid,
                   n.namespace AS namespace
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [dict(row) for row in rows]

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        """True when an erased queue node still links a twin that needs erasing."""
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            erasure_compensation_pending_falkor,
        )

        if isinstance(self.neo4j, FalkorLiteRepository):
            return erasure_compensation_pending_falkor(self.neo4j, episode_uuid)
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE n.erasure_compensation_pending = true
              AND EXISTS { MATCH (t:Episodic {uuid: n.resolved_episode_uuid}) }
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid},
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def clear_erasure_compensation(self, episode_uuid: str) -> bool:
        """Clear the pending flag once the twin no longer exists."""
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            clear_erasure_compensation_falkor,
        )

        if isinstance(self.neo4j, FalkorLiteRepository):
            return clear_erasure_compensation_falkor(self.neo4j, episode_uuid)
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE NOT EXISTS { MATCH (t:Episodic {uuid: n.resolved_episode_uuid}) }
            REMOVE n.erasure_compensation_pending
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid},
        )
        return bool(rows) and int(rows[0].get("c") or 0) > 0

    def find_unlinked_erased_twin(self, episode_uuid: str) -> dict:
        """Find the unlinked Graphiti twin of an erased queue node (crash backstop).

        Returns {"match": uuid} for exactly one candidate, {"ambiguous": n} for several, {} for none.
        """
        node_rows = self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
              AND n.resolved_episode_uuid IS NULL
            RETURN n.namespace AS namespace, n.group_id AS group_id, n.name AS name,
                   coalesce(n.processing_started_at, n.created_at) AS since
            """,
            params={"episode_uuid": episode_uuid},
        )
        if not node_rows:
            return {}
        node = node_rows[0]
        if node.get("name") is None or node.get("since") is None:
            return {}
        # Never None: an unscoped tenant fragment would match twins in every namespace. '' and
        # 'default' are one silo, so the default namespace must still be searched.
        tenant = str(node.get("namespace") or node.get("group_id") or "").strip() or "default"
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            find_unlinked_erased_twin_falkor,
        )

        if isinstance(self.neo4j, FalkorLiteRepository):
            rows = find_unlinked_erased_twin_falkor(
                self.neo4j,
                episode_uuid=episode_uuid,
                name=node.get("name"),
                since=node.get("since"),
                tenant=tenant,
            )
        else:
            rows = self.neo4j.execute(
                f"""
                MATCH (e:Episodic)
                WHERE e.uuid <> $episode_uuid
                  AND {tenant_scope_cypher("e")}
                  AND e.name = $name
                  AND e.created_at >= $since
                  // Graphiti twins only: Menhir queue nodes always carry processing_state.
                  AND e.processing_state IS NULL
                  AND NOT EXISTS {{ MATCH (q:Episodic) WHERE q.resolved_episode_uuid = e.uuid }}
                RETURN e.uuid AS uuid
                """,
                params={
                    "episode_uuid": episode_uuid,
                    "name": node.get("name"),
                    "since": node.get("since"),
                    **tenant_scope_params(tenant),
                },
            )
        uuids = sorted({str(row["uuid"]) for row in rows if row.get("uuid")})
        if len(uuids) == 1:
            return {"match": uuids[0]}
        if len(uuids) > 1:
            return {"ambiguous": len(uuids)}
        return {}

    def list_unlinked_erased_queue_nodes(self, limit: int) -> list[str]:
        """Erased queue nodes with no twin link that the backstop has not yet examined."""
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            list_unlinked_erased_queue_nodes_falkor,
        )

        if isinstance(self.neo4j, FalkorLiteRepository):
            return list_unlinked_erased_queue_nodes_falkor(self.neo4j, limit)
        rows = self.neo4j.execute(
            """
            MATCH (n:Episodic)
            WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
              AND n.resolved_episode_uuid IS NULL
              AND n.erasure_compensation_checked IS NULL
              // A worker may still be inside add_episode; wait out any enrichment lease.
              AND coalesce(n.erased_at, datetime('1970-01-01T00:00:00Z'))
                  < datetime() - duration('PT1H')
            RETURN n.uuid AS uuid
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [str(row["uuid"]) for row in rows if row.get("uuid")]

    def mark_compensation_checked(self, episode_uuid: str, outcome: str) -> None:
        """Record that the backstop examined this erased queue node."""
        self.neo4j.execute(
            """
            MATCH (n:Episodic {uuid: $episode_uuid})
            SET n.erasure_compensation_checked = $outcome
            RETURN count(n) AS c
            """,
            params={"episode_uuid": episode_uuid, "outcome": outcome},
        )

    def erasure_evidence_uuids(
        self, node_uuid: str, *, caller_namespace: str | None = None
    ) -> list[str]:
        """The captured evidence that carries an erased memory's words (read-only).

        For an `:Episodic`: the turns it is `ADMITTED_ON`. For a `:TurnEvidence` (addressed by
        `turn_id`): itself. For each such turn: its evidence projection (a verbatim copy of the turn)
        and that projection's Graphiti twin. Returned as turn ids, then episode uuids; never
        `node_uuid` itself, and nothing outside the target's canonical namespace.

        Without these, erasing a memory left its turn behind and the next Phase 3 pass re-perceived
        it, so the deleted claim came back (#170 item 5). A turn admitted by several memories is
        erased with any of them: the cascade already retracts that turn's assertions in that case.

        ``caller_namespace`` (CF-326): when set and the target's home is another namespace, nothing
        is returned, so a scoped caller never expands into a foreign silo.
        """
        rows = self._execute(
            """
            MATCH (n)
            WHERE (n:Episodic AND n.uuid = $uuid) OR (n:TurnEvidence AND n.turn_id = $uuid)
            OPTIONAL MATCH (n)-[:ADMITTED_ON]->(admitted:TurnEvidence)
            WITH n, [t IN collect(DISTINCT admitted) WHERE t IS NOT NULL]
                    + CASE WHEN n:TurnEvidence THEN [n] ELSE [] END AS turns
            UNWIND CASE WHEN size(turns) = 0 THEN [null] ELSE turns END AS t
            OPTIONAL MATCH (p:Episodic)
            WHERE t IS NOT NULL AND p.evidence_projection_of = t.turn_id
            RETURN n.namespace AS n_namespace, n.group_id AS n_group_id,
                   t.turn_id AS turn_id, t.namespace AS t_namespace,
                   p.uuid AS projection_uuid, p.namespace AS p_namespace,
                   p.group_id AS p_group_id
            """,
            params={"uuid": node_uuid},
        )

        def silo(namespace: object, group_id: object = None) -> str:
            return normalize_namespace(namespace if namespace is not None else group_id)

        turn_ids: list[str] = []
        projections: list[str] = []
        scope = (caller_namespace or "").strip()
        for row in rows:
            home = silo(row.get("n_namespace"), row.get("n_group_id"))
            if scope and home != normalize_namespace(scope):
                return []
            turn_id = row.get("turn_id")
            if not turn_id or silo(row.get("t_namespace")) != home:
                continue
            if turn_id != node_uuid and turn_id not in turn_ids:
                turn_ids.append(str(turn_id))
            projection = row.get("projection_uuid")
            if (projection and projection != node_uuid and projection not in projections
                    and silo(row.get("p_namespace"), row.get("p_group_id")) == home):
                projections.append(str(projection))
        episodes = list(projections)
        for projection in projections:
            for twin in self.episodic_twin_uuids(projection):
                if twin != node_uuid and twin not in episodes:
                    episodes.append(twin)
        return turn_ids + episodes

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, Any]:
        """Classify the derived facts/entities an erasure of ``erased_uuids`` would touch (read-only).

        Mirrors the cascade's derived cleanup. ``erased_uuids[0]`` is the queue node.
        ``twin_found`` says whether a Graphiti twin was resolved; when None it is inferred as
        ``len(erased_uuids) > 1``. ``twin_missing`` is a READY queue node with no resolved episode
        and no twin: its derived content cannot be traced.
        """
        erased = [str(u) for u in erased_uuids if u]
        out: dict[str, Any] = {
            "entities_delete": [],
            "entities_flag": [],
            "edges_delete": [],
            "edges_flag": [],
            "unknown_provenance": 0,
            "twin_missing": False,
        }
        if not erased:
            return out
        edge_rows = self.neo4j.execute(
            """
            MATCH (:Entity)-[fe:RELATES_TO]->(:Entity)
            WHERE fe.fact IS NOT NULL
              AND any(u IN coalesce(fe.episodes, []) WHERE u IN $erased_uuids)
            RETURN coalesce(fe.uuid, elementId(fe)) AS uuid,
                   size([u IN coalesce(fe.episodes, []) WHERE NOT u IN $erased_uuids]) AS remaining
            """,
            params={"erased_uuids": erased},
        )
        for row in edge_rows or []:
            key = "edges_flag" if int(row.get("remaining") or 0) > 0 else "edges_delete"
            out[key].append(str(row["uuid"]))
        entity_rows = self.neo4j.execute(
            """
            MATCH (t:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e:Entity)
            WHERE t.uuid IN $erased_uuids
              AND NOT (coalesce(e.is_view, false)
                       OR coalesce(e.is_quantstate, false)
                       OR e.view_kind IS NOT NULL)
              AND NOT coalesce(e.is_artifact, false)
              AND coalesce(e.type, '') <> 'TEMPORAL'
              AND ("""
            + non_structural_memory_cypher("e")
            + """)
              AND NOT e.uuid IN $erased_uuids
            WITH DISTINCT e
            RETURN e.uuid AS uuid,
                   EXISTS {
                       MATCH (e)-[r:RELATES_TO]-(:Entity)
                       WHERE r.fact IS NOT NULL AND size(coalesce(r.episodes, [])) = 0
                   } AS unknown,
                   (EXISTS {
                       MATCH (o:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e)
                       WHERE NOT o.uuid IN $erased_uuids
                   } OR EXISTS {
                       MATCH (e)-[r2:RELATES_TO]-(:Entity)
                       WHERE r2.fact IS NOT NULL
                         AND any(u IN coalesce(r2.episodes, []) WHERE NOT u IN $erased_uuids)
                   }) AS shared
            """,
            params={"erased_uuids": erased},
        )
        for row in entity_rows or []:
            if row.get("unknown"):
                out["unknown_provenance"] += 1
            elif row.get("shared"):
                out["entities_flag"].append(str(row["uuid"]))
            else:
                out["entities_delete"].append(str(row["uuid"]))
        if twin_found is None:
            twin_found = len(erased) > 1
        if not twin_found:
            head = self.neo4j.execute(
                """
                MATCH (n:Episodic {uuid: $uuid})
                WHERE n.processing_state = 'READY' AND n.resolved_episode_uuid IS NULL
                  // verbatim_skipped/store_only rows are READY with no twin by design; only a
                  // row that recorded extracted data but lost its link is untraceable.
                  AND (coalesce(toInteger(n.enriched_nodes_touched), 0) > 0
                       OR coalesce(toInteger(n.enriched_edges_touched), 0) > 0)
                RETURN count(n) AS n
                """,
                params={"uuid": erased[0]},
            )
            out["twin_missing"] = bool(head and int(head[0].get("n") or 0) > 0)
        return out

    def list_episodes_missing_content_embedding(
        self,
        namespace: str | None = None,
        limit: int = 100,
        *,
        after_uuid: str | None = None,
        model: str | None = None,
        ready_only: bool = False,
        settled_only: bool = False,
        max_failures: int | None = None,
    ) -> list[dict[str, object]]:
        """Page through Menhir `:Episodic` nodes that need a content embedding.

        ``max_failures`` (opt-in, #921) skips episodes whose ``source_embedding_failures`` count has
        reached it, so a repair job's repeatedly failing rows stop heading every run's listing. An
        excluded episode is listed again once its last failure is older than
        ``SOURCE_EMBEDDING_FAILURE_COOLDOWN``, so a transient fault never excludes it for good.

        Needs one = no embedding yet, or (with ``model``) an embedding stamped by a different
        model. ``ready_only`` keeps only finished (READY) episodes: the ingest step is still ahead
        of PENDING/ENRICHING ones. ``settled_only`` keeps READY and FAILED ones: a FAILED episode
        is recallable through the source-memory lane too (#662), and terminal failures are never
        re-run by the retry job. Blank content is excluded IN the query and paging is by an exclusive ``after_uuid``
        cursor (``ORDER BY n.uuid``), so a page is short only at the true end and rows a caller
        skips are never re-listed ahead of the rest (audit F1).

        Same predicates as the source-memory read query: the shared structural and
        visibility predicates, the shared `tenant_scope_cypher` tenancy predicate ('' and
        'default' are the same silo; None is unscoped), `menhir_queue_episode_cypher` (only
        Menhir's own queue nodes -- never Graphiti's episodes, which the schema migration also
        stamps with `processing_state`, #215), and the guard that excludes erase tombstones -- so
        the backfill writes embeddings only for episodes the recall lane would ever
        surface. Idempotent by construction: a node gains `content_embedding` and
        drops out of this listing.
        """
        safe_limit = max(1, min(limit, 500))
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
                list_episodes_missing_content_embedding_falkor,
            )

            return list_episodes_missing_content_embedding_falkor(
                self.neo4j,
                population_clauses=source_embedding_population_cypher(),
                namespace=namespace,
                model=model,
                after_uuid=after_uuid,
                ready_only=ready_only,
                settled_only=settled_only,
                max_failures=max_failures,
                failure_cooldown_s=3600.0,
                limit=safe_limit,
            )
        where = [
            *source_embedding_population_cypher(),
            "(n.content_embedding IS NULL OR ($model IS NOT NULL"
            " AND coalesce(n.content_embedding_model, '') <> $model))",
            "($after_uuid IS NULL OR n.uuid > $after_uuid)",
            "($ready_only = false OR n.processing_state = 'READY')",
            "($settled_only = false OR n.processing_state IN ['READY', 'FAILED'])",
            "($max_failures IS NULL OR coalesce(n.source_embedding_failures, 0) < $max_failures"
            " OR n.source_embedding_last_failed_at < datetime() - duration($failure_cooldown))",
        ]
        params: dict[str, Any] = {
            "limit": safe_limit,
            "after_uuid": after_uuid,
            "model": model,
            "ready_only": bool(ready_only),
            "settled_only": bool(settled_only),
            "max_failures": max_failures,
            "failure_cooldown": SOURCE_EMBEDDING_FAILURE_COOLDOWN,
            **tenant_scope_params(namespace),
        }
        where.append(tenant_scope_cypher("n"))
        rows = self._execute(
            f"""
            MATCH (n)
            WHERE {" AND ".join(where)}
            RETURN n.uuid AS uuid, n.content AS content
            ORDER BY n.uuid
            LIMIT $limit
            """,
            params=params,
        )
        return list(rows)

    def list_episodes_needing_reembed(
        self,
        namespaces: list[str],
        *,
        model: str,
        uuids: list[str] | None = None,
        after_uuid: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        """Settled episodes in scope whose vector is not current for ``model`` (ADR 0011 repair).

        Current means a vector from ``model`` with a current receipt, the same test snapshot
        coverage counts as complete. Scope is keyed like the erasure fence. ``uuids`` restricts
        the listing to an approved target set. Each row carries ``content_embedding_at`` so the
        write can be conditioned on the vector that was listed.
        """
        if not model:
            raise ValueError("a re-embed listing needs a resolved embedder model")
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
                list_episodes_needing_reembed_falkor,
            )

            return list_episodes_needing_reembed_falkor(
                self.neo4j,
                population_clauses=source_embedding_population_cypher(),
                namespaces=list(namespaces),
                model=model,
                uuids=list(uuids) if uuids is not None else None,
                after_uuid=after_uuid,
                limit=max(1, min(int(limit), 1000)),
            )
        rows = self.neo4j.execute(
            f"""
            MATCH (n)
            WHERE {" AND ".join(source_embedding_population_cypher())}
              AND {fence_key_cypher("n")} IN $namespaces
              AND n.processing_state IN ['READY', 'FAILED']
              AND ($uuids IS NULL OR n.uuid IN $uuids)
              AND ($after_uuid IS NULL OR n.uuid > $after_uuid)
              AND NOT (coalesce(size(n.content_embedding), 0) > 0
                       AND coalesce(n.content_embedding_model, '') = $model
                       AND {VECTOR_RECEIPT_CURRENT_CYPHER})
            RETURN n.uuid AS uuid, n.content AS content, {fence_key_cypher("n")} AS namespace,
                   toString(n.content_embedding_at) AS content_embedding_at
            ORDER BY n.uuid
            LIMIT $limit
            """,
            params={
                "namespaces": list(namespaces),
                "model": model,
                "uuids": list(uuids) if uuids is not None else None,
                "after_uuid": after_uuid,
                "limit": max(1, min(int(limit), 1000)),
                "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
            },
            timeout_s=60.0,
        )
        return list(rows)

    def reembed_scope_state(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        """Per namespace: active erasure ops and queue episodes a worker may still embed."""
        if isinstance(self.neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
                reembed_scope_state_falkor,
            )

            return reembed_scope_state_falkor(self.neo4j, namespaces)
        rows = self.neo4j.execute(
            f"""
            UNWIND $namespaces AS namespace
            OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: namespace}})
            WITH namespace, coalesce(size(f.erasing_ops), 0) AS erasing
            CALL (namespace) {{
                MATCH (n:Episodic)
                WHERE {menhir_queue_episode_cypher()}
                  AND n.processing_state IN ['PENDING', 'ENRICHING']
                  AND {fence_key_cypher("n")} = namespace
                RETURN count(n) AS in_flight
            }}
            RETURN namespace, erasing, in_flight
            """,
            params={"namespaces": list(namespaces)},
            timeout_s=60.0,
        )
        return {
            str(row["namespace"]): {
                "erasing": int(row["erasing"]),
                "in_flight": int(row["in_flight"]),
            }
            for row in rows
        }

    def create_evidence_projection(
        self, *, turn_evidence_uuid: str, projection_uuid: str, name: str,
        session_id: str, user_id: str, namespace: str,
    ) -> str | None:
        # No scrub here: content is copied from :TurnEvidence.text in-query, already scrubbed at record_turn_evidence (#577).
        """Mint a NON-RECALLABLE `:Episodic` carrying a captured turn's VERBATIM text, so entities
        exist in the user's own vocabulary. Returns the projection uuid, or None when nothing was
        created (turn absent, not user-declared, or already projected).

        WHY THIS EXISTS. A typed scalar assertion is extracted from the USER's words while the
        entities it must bind to come from the AGENT's memory text -- a paraphrase. The two
        vocabularies need not agree, so the bind fails. `:TurnEvidence` holds the user's actual words
        but is deliberately never enriched (ADR 0001), so it yields no entities to bind to. This
        projection is the missing step: the turn's text, enriched like any episode, kept out of recall.

        NOT A PROMOTION TO MEMORY. ADR 0001 rejected mixing raw turns into `:Episodic` memory
        (Option A) because raw chat would pollute recall and decay. This carries
        `is_evidence_projection: true` so lifecycle and listing paths can exclude it; semantic recall
        needs no change, because recall candidates are `:Entity`, not `:Episodic`.

        FAIL-CLOSED ON DECLARANT. Projects ONLY a turn that is BOTH `role='user'` and
        `declarant='user'`. The declarant boundary is load-bearing (ADR 0001): an assistant restating
        a user's fact must never become evidence for it. Anything else projects nothing.

        THE TEXT is not caller-chosen: `content` is copied from `t.text` inside this query, so a
        caller cannot choose the words that land in a node stamped `source='user'`. That is the
        specific guarantee, and it is worth having.

        IT IS NOT PROOF A HUMAN SPOKE. `/api/turn-evidence` accepts `role` and `declarant` FROM THE
        CALLER (`api/routes_support.py:256`), so anyone holding the agent key can post a turn
        claiming `declarant='user'` and have it projected here. The chain is producer-trust end to
        end; the governance ledger's "convention-sound, not adversarially-sound" verdict still
        applies. An earlier version of this docstring claimed the link was unforgeable -- retracted,
        see the CORRECTION in `.agent/archive/plans/menhir-evidence-projection-episodes.md`.

        IDEMPOTENT on the turn: `MERGE` keys on `evidence_projection_of`, so N memories citing one
        turn yield ONE projection, not N.

        THE PROJECTION INHERITS THE TURN'S NAMESPACE, and `namespace` is a FILTER on which turns
        this caller may reach -- two separate things that were previously one.

        It used to stamp the CALLER's namespace on a turn matched globally. That is a content
        EXFILTRATION, not merely a mis-scoped link: it copies another tenant's verbatim user text
        into a node in the caller's own silo, where their recall then enriches and surfaces it.
        Worse than the admission link it accompanies, because it moves content across the
        boundary rather than drawing an edge across it.

        Stamping from `t.namespace` is what makes the fix correct rather than merely restrictive.
        A projection is a COPY OF THE TURN, so its home is wherever the turn lives; deriving it
        from the caller meant an unpinned caller projecting a turn in namespace X produced a
        projection in the default silo -- the content separated from its own tenant, a latent
        mis-filing that predates the tenancy work and that a caller-derived value could never fix.

        `namespace=None` does not filter, so an unpinned deployment reaches every turn exactly as
        before and each projection now lands in the right silo.
        """
        warn_if_on_event_loop("create_evidence_projection")
        # G-create: lock the turn's namespace fence in the same statement; refuse while an erase holds
        # it or when the turn or projection uuid is marked. A refusal creates nothing (returns None).
        native = isinstance(self.neo4j, FalkorLiteRepository)
        marker_lookup = (
            "OPTIONAL MATCH (_em_t:ErasureMarker {subject_uuid: $turn_evidence_uuid})\n"
            "            OPTIONAL MATCH (_em_p:ErasureMarker {subject_uuid: $projection_uuid})\n"
            "            WITH t, f, _em_t, _em_p"
            if native else ""
        )
        marker_guard = (
            "_em_t IS NULL AND _em_p IS NULL"
            if native
            else f"{marker_absent_for_param_cypher('turn_evidence_uuid')}\n"
            f"              AND {marker_absent_for_param_cypher('projection_uuid')}"
        )
        rows = self._execute(
            f"""
            MATCH (t:TurnEvidence {{turn_id: $turn_evidence_uuid}})
            WHERE t.role = 'user' AND t.declarant = 'user'
              AND t.text IS NOT NULL AND trim(t.text) <> ''
              AND ($namespace IS NULL OR coalesce(t.namespace, 'default') = $namespace)
            WITH t
            {fence_lock_cypher(fence_key_cypher("t"), now_expression=self._clock_expression)}
            WITH t, f
            {marker_lookup}
            WHERE coalesce(size(f.erasing_ops), 0) = 0
              AND {marker_guard}
            MERGE (p:Episodic {{evidence_projection_of: t.turn_id}})
            ON CREATE SET
                p.created_epoch = coalesce(f.erasure_epoch, 0),
                p.uuid = $projection_uuid,
                p.name = $name,
                p.type = 'EPISODIC',
                p.scope = 'SESSION',
                p.content = t.text,
                p.is_evidence_projection = true,
                p.source = 'user',
                p.source_confidence = $source_confidence,
                p.diff = null,
                p.user_flagged = false,
                p.bootstrap_scope = null,
                p.session_id = $session_id,
                p.user_id = $user_id,
                p.namespace = coalesce(t.namespace, 'default'),
                p.created_at = {self._clock_expression},
                p.last_accessed = {self._clock_expression},
                p.sharpness = 0.0,
                p.edge_count = 0,
                p.processing_state = 'PENDING',
                p.processing_stage = 'queued',
                p.processing_progress = 0.0,
                p.processing_steps_total = 5,
                p.processing_steps_completed = 0,
                p.processing_llm_tasks_attempt = 0,
                p.processing_llm_tasks_total = 0,
                p.processing_llm_last_task_at = null,
                p.processing_attempts = 0,
                p.queued_at = {self._clock_expression},
                p.reference_time = coalesce(t.occurred_at, t.recorded_at),
                p.processing_owner = null,
                p.processing_lease_expires_at = null,
                p.processing_heartbeat_at = {self._clock_expression},
                p.processing_error = null,
                p.resolved_episode_uuid = null,
                p.enrichment_priority = 'P1',
                p.enriched_nodes_touched = 0,
                p.enriched_edges_touched = 0
            MERGE (p)-[:ADMITTED_ON]->(t)
            // `created` WITHOUT a flag property: our uuid is written only ON CREATE, so it comes back
            // only when this call is the one that made the node. A stored `created = true` would
            // survive on the node and report true forever, defeating the idempotency check.
            RETURN p.uuid AS uuid, (p.uuid = $projection_uuid) AS created
            """,
            params={
                "fence_nonce": uuid.uuid4().hex,
                "turn_evidence_uuid": turn_evidence_uuid,
                "projection_uuid": projection_uuid,
                "name": name,
                "session_id": session_id,
                "user_id": user_id,
                # A FILTER on which turns this caller may reach -- NOT the value stamped on the
                # projection, which is inherited from the turn itself. None means "do not
                # filter" and keeps an unpinned caller's reach exactly as it was.
                "namespace": (str(namespace).strip() or None) if namespace else None,
                # From the SSOT, never a literal. `source_confidence_for`'s own docstring records
                # that hardcoding this value here was drift (SSOT-09), and the tier ladder is the
                # kind of thing that gets tuned -- a literal would keep passing tests while silently
                # disagreeing with every other writer.
                "source_confidence": source_confidence_for("user"),
            },
        )
        if not rows:
            return None
        row = rows[0]
        if not row.get("created"):
            return None  # already projected on an earlier memory citing the same turn
        return str(row["uuid"])

    def link_episode_admission(
        self, *, episode_uuid: str, turn_evidence_uuid: str, namespace: str | None = None
    ) -> bool:
        """Record WHICH `:TurnEvidence` an apex-tier memory was admitted on:
        `(:Episodic)-[:ADMITTED_ON]->(:TurnEvidence)`.

        The admission gate already resolves this pair to decide the claim's tier, then drops it, so the
        same user turn lived in the graph twice under two identities with nothing joining them: a
        scalar View could prove a human said something (`:TurnEvidence-[:FOUNDS]->(:TypedAssertion)`)
        but could not reach the memory built from that turn, and recall could return the memory without
        knowing a View existed about it. This edge closes that traversal.

        It does NOT merge the two stores (ADR 0001): `:TurnEvidence` stays raw evidence, out of normal
        recall, and stays independently writable — the hook captures triaged prompts whether or not
        anyone calls `add_memory`, so most evidence has no memory and the edge is legitimately absent.

        MATCH-only on both sides: never MERGE a node, so a bad uuid draws nothing rather than creating a
        stub that would later read as evidence that does not exist. Idempotent on the relationship, so a
        replayed ingest does not fan out duplicates. Returns True when the edge exists after the call.

        ``namespace`` scopes BOTH endpoints and is opt-in (``None`` does not filter). Both ids come
        from the caller, and matching them globally meant a caller could join ANY episode to ANY
        turn -- including two nodes neither of which was its own, drawing a permanent provenance
        edge inside another tenant's graph. The predicate is on both MATCHes rather than one,
        because scoping only the episode would still let a caller's own memory be joined to
        someone else's captured turn, which is the direction that leaks.
        """
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self._execute(
            """
            MATCH (e:Episodic {uuid: $episode_uuid})
            WHERE $namespace IS NULL OR coalesce(e.namespace, 'default') = $namespace
            MATCH (t:TurnEvidence {turn_id: $turn_evidence_uuid})
            WHERE $namespace IS NULL OR coalesce(t.namespace, 'default') = $namespace
            MERGE (e)-[:ADMITTED_ON]->(t)
            RETURN count(*) AS linked
            """,
            params={
                "episode_uuid": episode_uuid,
                "turn_evidence_uuid": turn_evidence_uuid,
                "namespace": ns or None,
            },
        )
        return bool(rows and int(rows[0].get("linked") or 0) > 0)

    def find_pending_evidence_projection_uuid(
        self, *, turn_evidence_uuid: str, namespace: str | None = None
    ) -> str | None:
        """Return the existing pending projection for an idempotent admission retry."""

        rows = self._execute(
            """
            MATCH (p:Episodic {evidence_projection_of: $turn_evidence_uuid})
            WHERE coalesce(p.is_evidence_projection, false)
              AND p.processing_state = 'PENDING'
              AND """ + tenant_scope_cypher("p") + """
            RETURN p.uuid AS uuid
            ORDER BY coalesce(p.queued_at, p.created_at) ASC, p.uuid ASC
            LIMIT 1
            """,
            params={
                "turn_evidence_uuid": turn_evidence_uuid,
                **tenant_scope_params(namespace),
            },
        )
        if not rows or not str(rows[0].get("uuid") or "").strip():
            return None
        return str(rows[0]["uuid"])

    def list_pending_episode_uuids(self, *, max_attempts: int, limit: int = 100) -> list[str]:
        safe_limit = max(1, min(limit, 500))
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state = 'PENDING'",
                "coalesce(toInteger(n.processing_attempts), 0) < $max_attempts",
                "coalesce(toInteger(n.transient_retries), 0) < $transient_max",
                f"coalesce(properties(n)['retry_after'], {self._clock_expression}) <= {self._clock_expression}",
                EPISODE_NOT_MARKED,
            )
            .return_raw("n.uuid AS uuid")
            .order_by("coalesce(n.queued_at, n.created_at) ASC, n.uuid")
            .limit()
            .build()
        )
        rows = self._execute(
            query,
            params={
                "limit": safe_limit,
                "max_attempts": max(1, max_attempts),
                "transient_max": TRANSIENT_RETRY_CAP,
            },
        )
        return [str(row["uuid"]) for row in rows if row.get("uuid")]

    def fail_transient_exhausted_pending_episodes(
        self, *, transient_max: int = TRANSIENT_RETRY_CAP
    ) -> int:
        """Park PENDING episodes whose transient requeues hit the cap (#79/#70).

        The genuine-failure sibling (`fail_exhausted_pending_episodes`) can never fire on a
        purely transient history because those attempts are refunded; without this arm a
        permanently dead provider would leave episodes bouncing PENDING forever.
        """
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state = 'PENDING'",
                "coalesce(toInteger(n.transient_retries), 0) >= $transient_max",
                EPISODE_NOT_MARKED,
            )
            .set(
                (
                    "n.processing_state = 'FAILED'",
                    "n.processing_stage = 'failed'",
                    "n.processing_substage = 'pending_transient_exhausted'",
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
                    " THEN 'pending_transient_exhausted'"
                    " ELSE n.processing_error END",
                )
            )
            .return_raw("count(n) AS failed")
            .build()
        )
        rows = self._execute(query, params={"transient_max": max(1, transient_max)})
        return int(rows[0].get("failed", 0)) if rows else 0

    def fetch_failed_episode_retry_candidates(self, limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        if isinstance(self.neo4j, FalkorLiteRepository):
            retry_tier = (
                "CASE WHEN (properties(n)['retry_parked_for'] IS NULL"
                f" OR properties(n)['retry_parked_for'] <> toString({_FAILED_AT})) THEN 0"
                f" WHEN ({_TWIN_LINK_SET} AND g IS NOT NULL"
                f" AND ({_TWIN_LINK_OUTCOME_OK} OR twin_has_entity))"
                " AND coalesce(properties(n)['retry_parked_reason'], '') <> 'exhausted' THEN 1"
                f" WHEN properties(n)['retry_parked_at'] < {self._park_recheck_cutoff_expression} THEN 2"
                " ELSE 3 END"
            )
            query = (
                Cypher()
                .match("(n:Episodic)")
                .where("n.processing_state = 'FAILED'", EPISODE_NOT_ERASED, EPISODE_NOT_MARKED)
                .optional_match(f"{_TWIN_LINK_MATCH}")
                .optional_match("(g)-[:MENTIONS]->(ge:Entity)")
                .with_clause("n, g, count(ge) > 0 AS twin_has_entity")
                .with_clause(f"n, {retry_tier} AS retry_tier")
                .where("retry_tier < 3")
                .return_fields(EPISODE_RETRY_FIELDS)
                .order_by(f"retry_tier ASC, {_FAILED_AT} ASC")
                .limit()
                .build()
            )
        else:
            query = (
                Cypher()
                .match("(n:Episodic)")
                .where("n.processing_state = 'FAILED'", EPISODE_NOT_ERASED, EPISODE_NOT_MARKED)
                # #925: skip a row parked for THIS failure. The marker names the failure it was
                # parked for, so a later failure (new timestamp) is a candidate again even if no
                # requeue path cleared the marker. #1007: a parked row with a twin link is re-admitted.
                .with_clause(f"n, {_RETRY_TIER} AS retry_tier")
                .where("retry_tier < 3")
                .return_fields(EPISODE_RETRY_FIELDS)
                .order_by(f"retry_tier ASC, {_FAILED_AT} ASC")
                .limit()
                .build()
            )
        return self._execute(
            query, params={"limit": safe_limit, "park_recheck_s": RETRY_PARK_RECHECK_S}
        )

    def park_failed_episode_retry(self, episode_uuid: str, *, failed_at: str, reason: str) -> bool:
        """Mark a FAILED episode the retry job judged not retryable for this failure (#925).

        Only the retry candidate query reads the marker; the episode stays FAILED for every
        other reader. `failed_at` is the candidate row's `processing_completed_at` (the ordering
        timestamp as a string): the write is a no-op if the episode has failed again since.
        """
        query = (
            Cypher()
            .match("(n:Episodic {uuid: $episode_uuid})")
            .where(
                "n.processing_state = 'FAILED'",
                f"toString({_FAILED_AT}) = $failed_at",
                EPISODE_NOT_MARKED,
            )
            .set(
                (
                    f"n.retry_parked_at = {self._clock_expression}",
                    "n.retry_parked_for = $failed_at",
                    "n.retry_parked_reason = $reason",
                )
            )
            .return_raw("count(n) AS parked")
            .build()
        )
        rows = self._execute(
            query,
            params={"episode_uuid": episode_uuid, "failed_at": failed_at, "reason": reason},
        )
        return bool(rows and int(rows[0].get("parked", 0)) > 0)

    def fetch_failed_error_signatures(self, limit: int = 25) -> list[dict[str, Any]]:
        """Group FAILED episodes by their error text, most common first.

        Feeds the queue-health job's stuck-backlog warning. Grouping first keeps the
        classification cost proportional to the number of DISTINCT causes (small) rather
        than to the size of the backlog, which can be hundreds of episodes.

        Classification itself deliberately stays in Python (`classify_enrichment_failure`)
        rather than being reimplemented in Cypher, so the marker lists cannot drift apart.
        """
        safe_limit = max(1, min(limit, 200))
        return self._execute(
            """
            MATCH (e:Episodic) WHERE e.processing_state = 'FAILED'
            WITH coalesce(e.processing_error, '(no error recorded)') AS error,
                 count(*) AS count,
                 min(coalesce(e.processing_completed_at, e.created_at)) AS oldest
            RETURN error, count, toString(oldest) AS oldest_at
            ORDER BY count DESC, error ASC
            LIMIT $limit
            """,
            params={"limit": safe_limit},
        )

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
            if isinstance(self.neo4j, FalkorLiteRepository)
            else _TWIN_LINK_COMPLETE
        )
        rows = self._execute(
            f"""
            MATCH (n:Episodic {{uuid: $episode_uuid}})
            WHERE {_TWIN_LINK_SET} AND {EPISODE_NOT_MARKED}
            MATCH {_TWIN_LINK_MATCH}
            WITH n, g,
                 [(g)-[:MENTIONS]->(e:Entity)
                  | {{uuid: e.uuid, name: e.name, content: e.content}}] AS entities,
                 [(s:Entity)-[r:RELATES_TO]->(t:Entity)
                  WHERE g.uuid IN coalesce(r.episodes, [])
                  | {{uuid: r.uuid, name: r.name, fact: r.fact, fact_source: r.fact_source,
                     source_node_uuid: s.uuid, target_node_uuid: t.uuid}}] AS edges
            RETURN g.uuid AS resolved_episode_uuid,
                   [x IN entities | x.uuid] AS entity_uuids,
                   [x IN edges | x.uuid] AS edge_uuids,
                   entities, edges,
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
            if isinstance(self.neo4j, FalkorLiteRepository):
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
        twin (exists in ``namespace``, no marker), then writes. The receipt is reusable only when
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

        native = isinstance(self.neo4j, FalkorLiteRepository)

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
            ready_rows = ex.execute(
                _READY_QUEUE_CYPHER_NATIVE if native else READY_QUEUE_CYPHER,
                ready_params,
            )
            if not ready_rows or not int(dict(ready_rows[0]).get("updated") or 0):
                raise FenceLost("not_enriching")
            params: dict[str, Any] = {
                "twin_uuid": twin_uuid,
                "replay_outcome": fields.get("outcome") if reusable else "unavailable",
                "replay_reason": reason,
            }
            for name in CONTEXT_TWIN_FIELDS:
                params[name] = fields.get(name)
            for name in REUSABLE_TWIN_FIELDS:
                params[name] = fields.get(name) if reusable else None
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
            WITH n, [(n)-[:ADMITTED_ON]->(t:TurnEvidence) | t] AS turns
            WHERE size(turns) = 1 AND n.content = turns[0].text
            WITH n, turns[0] AS t
            MATCH (p:Episodic {{evidence_projection_of: t.turn_id}})-[:ADMITTED_ON]->(t)
            WHERE p.uuid <> n.uuid
              AND coalesce(p.is_evidence_projection, false)
              AND p.content = n.content
              AND p.diff IS NULL
              AND p.processing_state IN ['PENDING', 'ENRICHING', 'READY']
              AND CASE WHEN trim(coalesce(p.namespace, '')) = '' THEN 'default'
                  ELSE trim(p.namespace) END
                = CASE WHEN trim(coalesce(n.namespace, '')) = '' THEN 'default'
                  ELSE trim(n.namespace) END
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

    def mark_episode_failed(
        self,
        episode_uuid: str,
        error: str,
        *,
        worker_id: str | None = None,
        transient_requeue: bool = False,
        claim_started_at: object | None = None,
        coverage: GraphitiCoverageReceipt | None = None,
    ) -> bool:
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
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.uuid = $episode_uuid",
                EPISODE_NOT_MARKED,
                "(($worker_id IS NULL AND NOT $transient_requeue)"
                " OR (n.processing_state = 'ENRICHING' AND n.processing_owner = $worker_id"
                + owner_instant,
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
                    "n.processing_error = $error",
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
        native_retry = isinstance(self.neo4j, FalkorLiteRepository) and retry_after_s > 0
        if native_retry:
            retry_clause = "n.retry_after = $episode_retry_at"
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.uuid = $episode_uuid",
                EPISODE_NOT_MARKED,
                f"(($worker_id IS NULL AND NOT $transient_requeue) OR (n.processing_state = 'ENRICHING' AND "
                f"n.processing_owner = $worker_id AND (NOT $transient_requeue OR ($claim_started_at IS NOT NULL "
                f"AND n.processing_started_at IS NOT NULL AND {self._claim_instant_expression}))))",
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
        native = isinstance(self.neo4j, FalkorLiteRepository)
        source_eligible = " AND ".join((
            menhir_queue_episode_cypher("n"),
            "n.processing_state IS NOT NULL",
            # Same as the source-memory read: FAILED stays searchable (#662).
            EPISODE_NOT_ERASED,
            EPISODE_NOT_MARKED,
            non_structural_memory_cypher("n"),
            default_recall_visibility_cypher("n", native=native),
        ))
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where("n.uuid = $episode_uuid")
            .optional_match("(p:Episodic {uuid: n.extraction_skipped_for})")
            .return_fields(
                MEMORY_RETURN_FIELDS,
                "n.extraction_skipped_for AS extraction_skipped_for",
                f"{skip_projection_map_cypher('p')} AS skip_projection",
                f"coalesce(({source_eligible}), false) AS source_search_eligible",
                "size(n.content_embedding) AS source_embedding_size",
                "n.content_embedding_model AS source_embedding_model",
            )
            .limit("1")
            .build()
        )
        rows = self._execute(query, params={"episode_uuid": episode_uuid})
        return rows[0] if rows else None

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
        native = dialect_for(self.neo4j).native
        # FalkorDB cannot compile the native retired predicate (a pattern comprehension) inside
        # WHERE, so it is projected first and filtered on the result.
        retired_where = [] if native else [f"NOT {memory_retired_cypher('n', native=False)}"]
        builder = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state IN ['PENDING', 'ENRICHING']",
                *retired_where,
                "($namespace IS NULL OR n.namespace = $namespace)",
                "((coalesce(n.scope, '') <> '' AND n.scope <> 'SESSION') OR "
                "($include_session AND ($session_id IS NULL OR coalesce(n.session_id, '') = $session_id)))",
                "ANY(token IN $tokens"
                " WHERE toLower(coalesce(n.content, '')) CONTAINS token"
                " OR toLower(coalesce(n.name, '')) CONTAINS token)",
            )
        )
        if native:
            builder.with_clause(f"n, ({memory_retired_cypher('n', native=True)}) AS _retired").where(
                "NOT _retired"
            )
        cypher = (
            builder
            .return_fields(
                EPISODE_PROCESSING_FIELDS,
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
                "tokens": tokens, "limit": safe_limit, "namespace": namespace,
                "include_session": include_session, "session_id": session_id,
            },
        )

    def fetch_linked_entity_uuids_for_episode(self, episode_uuid: str) -> list[str]:
        query = (
            Cypher()
            .match("(e:Episodic)-[]-(n:Entity)")
            .where("e.uuid = $episode_uuid")
            .return_raw("DISTINCT n.uuid AS uuid")
            .build()
        )
        rows = self._execute(query, params={"episode_uuid": episode_uuid})
        return [str(row["uuid"]) for row in rows if row.get("uuid")]

    def fetch_linked_entity_uuids_for_episodes(
        self, episode_uuids: list[str]
    ) -> dict[str, list[str]]:
        """Same as the singular form, for many episodes in ONE round trip.

        CF-75: the recall path ran the singular query once per resolved episode, serially, each
        awaiting a full round trip before starting the next. The saving here is round trips, NOT
        database work -- measured against Neo4j 5, the batched form costs slightly MORE dbHits
        (1,150 vs 900 for 50 episodes) because of the UNWIND and the aggregation. That is the
        opposite of the edge-weight loop, where batching removes N whole-store scans, and the
        difference is why the two were measured separately rather than assumed to share a profile.

        Returns a uuid -> linked-entity-uuids map. The caller re-orders by its own input list, so
        this deliberately does not promise UNWIND's row order survives the aggregation.
        """
        if not episode_uuids:
            return {}
        rows = self._execute(
            """
            UNWIND $episode_uuids AS episode_uuid
            MATCH (e:Episodic)-[]-(n:Entity)
            WHERE e.uuid = episode_uuid
            RETURN episode_uuid AS episode_uuid, collect(DISTINCT n.uuid) AS uuids
            """,
            params={"episode_uuids": list(dict.fromkeys(episode_uuids))},
        )
        return {
            str(row["episode_uuid"]): [str(u) for u in (row.get("uuids") or []) if u]
            for row in rows
            if row.get("episode_uuid")
        }

    def ensure_self_entity(
        self, namespace: str, *, entity_kind: str | None = None
    ) -> str | None:
        """Idempotently MERGE the ONE canonical self :Entity for `namespace` and return its uuid.

        The uuid is DETERMINISTIC per namespace (uuid5), so replay never forks a second self node and
        distinct namespaces never collide (one stable self identity per user silo). It is a PLAIN
        :Entity (no is_view/is_quantstate/view_kind), so the typed-assertion write's
        `OPTIONAL MATCH (n:Entity {uuid})` binding check resolves it and clears `binding_pending` for a
        first-person scalar assertion. It is intentionally NOT episode-linked: first-person binding goes
        through the perception self-seam, not lexical MENTIONS matching, so no per-episode `user` node is
        ever minted. Marked `is_self` + `entity_role='self'` for provenance/observability.

NON-DESTRUCTIVE. It creates or updates the canonical target and nothing else. If same-named
        forks exist it REPORTS them (`SELF_FORKS_REQUIRE_MIGRATION`) and leaves them untouched;
        consolidating them is an operator-only, journaled migration, never a side effect of a write."""
        warn_if_on_event_loop("ensure_self_entity")
        if not namespace:
            raise ValueError("ensure_self_entity requires a non-empty namespace")
        self_uuid = self_uuid_for_namespace(namespace)
        # G-create: lock the namespace fence in the same statement; refuse while an erase holds it.
        # A refusal returns None (callers treat a falsy uuid as "self-binding skipped").
        entity_kind_set = (
            ",\n                    n.entity_kind = $entity_kind" if entity_kind is not None else ""
        )
        params: dict[str, Any] = {
            "fence_nonce": uuid.uuid4().hex,
            "fence_key": str(namespace).strip() or "default",
            "self_uuid": self_uuid,
            "name": _SELF_ENTITY_NAME,
            "namespace": namespace,
            # Logical `default` maps to physical "". Writing the logical name here is the
            # activation hazard the RCA recorded: it would target a partition holding none of
            # the production data.
            "group_id": namespace_to_group_id(namespace),
            "summary": "Canonical first-person self identity for this namespace.",
        }
        if entity_kind is not None:
            params["entity_kind"] = entity_kind
        created = self._execute(
            f"""
            {fence_lock_cypher("$fence_key", now_expression=self._clock_expression)}
            WITH f, coalesce(size(f.erasing_ops), 0) = 0 AS open
            FOREACH (_ IN CASE WHEN open THEN [1] ELSE [] END |
                MERGE (n:Entity {{uuid: $self_uuid}})
                ON CREATE SET n.created_at = {self._clock_expression}, n.summary = $summary
                ON CREATE SET n.created_epoch = coalesce(f.erasure_epoch, 0)
                SET n.name = $name,
                    n.namespace = $namespace,
                    n.group_id = $group_id,
                    n.is_self = true,
                    n.entity_role = 'self'{entity_kind_set})
            RETURN open AS open
            """,
            params=params,
        )
        if created and created[0].get("open") is False:
            logger.info("ensure_self_entity refused namespace=%s: erase in progress", namespace)
            return None
        forks = self.detect_self_forks(namespace=namespace, self_uuid=self_uuid)
        if forks:
            # DO NOT absorb here. The old path bulk-rewired and DETACH DELETEd every same-named
            # node, which is lossy (it drops fork-to-canonical edges as "split artifacts") and
            # cannot be reviewed or undone. Consolidation is now an operator-only, journaled
            # migration driven by an approved UUID manifest -- never a side effect of a write.
            logger.warning(
                "SELF_FORKS_REQUIRE_MIGRATION namespace=%s canonical=%s forks=%d",
                namespace, self_uuid, len(forks),
            )
        return self_uuid

    def link_self_tiers(self, namespace: str, *, executor: Any = None) -> bool:
        """Link the anchored self to the inferred self with an INFERRED_VIEW_OF edge.

        Structural link only: created only when BOTH tiers already exist (MATCH-only, never
        creates either node), and it carries no fact and no authority. Returns True when the
        link exists after the call."""
        if not namespace:
            raise ValueError("link_self_tiers requires a non-empty namespace")
        rows = self._execute(
            f"""
            MATCH (a:Entity {{uuid: $anchored}})
            WHERE a.group_id = $group_id AND coalesce(a.is_self, false)
            MATCH (i:Entity {{uuid: $inferred}})
            WHERE i.group_id = $group_id AND toLower(coalesce(i.entity_role, '')) = 'inferred_self'
            MERGE (a)-[r:INFERRED_VIEW_OF]->(i)
            ON CREATE SET r.created_at = {self._clock_expression}
            RETURN count(r) AS linked
            """,
            params={
                "anchored": self_uuid_for_namespace(namespace),
                "inferred": inferred_self_uuid_for_namespace(namespace),
                "group_id": namespace_to_group_id(namespace),
            },
        )
        return any(int(row.get("linked") or 0) > 0 for row in rows)

    def detect_self_forks(self, *, namespace: str, self_uuid: str) -> list[str]:
        """Return the uuids of same-named self forks in `namespace`. READ ONLY.

        Replaces `_absorb_self_entity_forks`, which rewired every incident relationship and ended
        in `DETACH DELETE` as a side effect of an ordinary write. That was lossy and unreviewable:
        its `m.uuid <> $self_uuid` predicates deliberately DROPPED fork-to-canonical relationships
        as "split artifacts". Consolidation is now an operator-only, journaled migration driven by
        an approved UUID manifest, and its relationship contract preserves exactly those edges --
        so that Cypher must not be revived, adapted, or used as a migration template.

        Transitional read: accepts BOTH physical spellings. The old writer stamped
        `group_id = $namespace`, so a `default` namespace wrote group "default", while the
        namespace SSOT maps `default` -> "". Detection must see forks under either.

        Matches only the exact canonical name, and never `is_view`/`is_quantstate` nodes: a View is
        a projection, and folding one into the subject it describes would destroy a derived answer.
        """
        group_ids = [namespace_to_group_id(namespace)]
        if namespace not in group_ids:
            group_ids.append(namespace)
        return [
            str(row["uuid"])
            for row in self._execute(
                f"""
                MATCH (f:Entity)
                WHERE f.group_id IN $group_ids AND f.uuid <> $self_uuid
                      AND toLower(f.name) = $name
                      AND f.self_tier IS NULL AND toLower(coalesce(f.entity_role, '')) <> 'inferred_self'
                      AND {non_derived_view_cypher("f")}
                RETURN f.uuid AS uuid
                """,
                params={
                    "group_ids": group_ids,
                    "self_uuid": self_uuid,
                    "name": _SELF_ENTITY_NAME,
                },
            )
            if row.get("uuid")
        ]

    def lookup_entities_by_normalized_names(
        self, namespace: str, spellings: list[str],
    ) -> list[dict[str, str]]:
        """Exact same-namespace :Entity lookup by a bounded list of NORMALIZED name spellings — the
        optional repository fallback for typed-scalar binding AFTER exact local episode matching fails
        (C.4.3). Returns `{uuid, name}` rows, or [] when nothing matches.

        Deliberately exact and bounded — this is a name-equality query over a caller-provided list of
        normalized spellings, NOT fuzzy/substring/stem/synonym matching; the caller still runs the
        unique fail-closed binder over the returned rows. Fail-closed on every axis:
          * requires a NONBLANK `namespace` — an empty/absent namespace returns [] (never a
            namespace-blind lookup that could leak across tenants);
          * applies the shared tenant-scope predicate, including both persisted spellings of the
            default silo, so a subject cannot bind to another namespace's entity;
          * matches only `toLower(trim(n.name)) IN $spellings` — the SAME normalize-then-lower form the
            unique binder uses (`str(name).strip().lower()`), so a name that carries surrounding
            whitespace is still found;
          * EXCLUDES derived View nodes (`is_view`/`is_quantstate`/`view_kind`), so a scalar assertion
            can never bind to a projection;
          * EXCLUDES blank-uuid rows.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).lookup_entities_by_normalized_names(
            namespace, spellings
        )

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Surviving REAL entities linked to an episode as {uuid, name} rows — the post-finalization
        binding candidates for ScalarStateView typed-scalar perception (C.4.3). Name-carrying variant
        of `fetch_linked_entity_uuids_for_episode`: binding matches the extracted subject_text against
        these names, so the uuid list alone is insufficient.

        `episode_uuid` accepts EITHER identifier kind, because the scalar batch does not always key on
        an episode. When `:TurnEvidence` exists, `load_next_scalar_batch` takes the G14 branch and
        returns rows keyed by `turn_id` ("turn_id as the grounding anchor"), which then flows through
        `build_episodes` into the proposal's `episode_uuid`. Matching that id against `Episodic.uuid`
        alone can NEVER hit, so the candidate list came back empty on every call and every non-self
        subject abstained from authority — silently, because `_resolve_subject` tries the self seam
        first and that path bypasses this lookup entirely. So a turn_id is resolved to its episode
        through the `ADMITTED_ON` admission join. Accepting both kinds here (rather than at the call
        site) keeps the single-id contract the binder and the repair pass share.

        DERIVED View nodes are EXCLUDED. Recallable Views (counter and scalar_state) are themselves
        stored as `:Entity` (carrying `is_view`/`view_kind`, and counters `is_quantstate`) and are
        linked to their source episodes via `(:Episodic)-[:MENTIONS]->(view:Entity)` — and the
        scheduler writes counter Views BEFORE typed-scalar binding runs, so an unfiltered lookup would
        offer a View as a binding target and could bind a scalar assertion to a projection. Filtered
        BOTH in Cypher (at source) and in Python (defense-in-depth on the returned rows). DISTINCT by
        uuid."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_linked_entities_for_episode(episode_uuid)
