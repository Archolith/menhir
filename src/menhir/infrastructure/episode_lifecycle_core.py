"""Shared constants, Cypher fragments, and clock base for episode lifecycle modules.

Part of menhir.infrastructure.episode_lifecycle; re-exported by that facade.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend

import logging
import re
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from typing import Any

from menhir.domain.recall_visibility import default_recall_visibility_cypher
from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.falkor import (
    FalkorLiteRepository,
    encode_instant,
)
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    EPISODE_NOT_MARKED,
)
from menhir.infrastructure.erasure_fence import (
    fence_key_cypher,
    marker_absent_for_param_cypher,
)
from menhir.domain.graphiti_replay_receipt import (
    CONTEXT_TWIN_FIELDS,
    REUSABLE_TWIN_FIELDS,
    TWIN_PREFIX,
)
from menhir.domain.graphiti_coverage_receipt import coverage_set_clauses
from menhir.infrastructure.publish_fence import LINK_COMPLETION_OUTCOMES


# Kept under the original logger name after the split into topic modules.
logger = logging.getLogger("menhir.infrastructure.episode_lifecycle")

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
    def _dialect(self) -> CypherDialect:
        return dialect_for(self.neo4j)

    @property
    def _clock_expression(self) -> str:
        return self._dialect.now("episode_now")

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
