"""Adjacency computation, post-recall updates, and assertion shadow pass.

Part of RecallSupportMixin; composed by menhir.services.recall_support.
"""

from __future__ import annotations

from menhir.domain.temporal import (
    RecallTemporalContext, TemporalRole, temporal_fact_metadata, temporal_role,
)

import asyncio
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any
from menhir.domain.models import FreshnessState
from menhir.domain.query_privacy import withheld_exc_info
from menhir.domain.recall import ScoredMemory
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.retrieval_trace_models import AssertionShadowRow, AssertionShadowTrace
from menhir.services.recall_policies import _oracle_similarity
from menhir.services.recall_support_core import logger


# Neo4j status codes (``Neo.<Classification>.<Category>.<Title>``) are fixed strings that
# name the failure class and never carry graph data, so they are safe to log.
_NEO4J_STATUS_CODE = re.compile(r"Neo(\.[A-Za-z]+){3}")


def _safe_error_code(exc: BaseException) -> str | None:
    """Return the exception's Neo4j status code, or None when it has no recognisable one."""
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and _NEO4J_STATUS_CODE.fullmatch(code) else None


def _parse_adjacency_row(row: object) -> tuple[str, str, float, str | None] | str:
    """Return a parsed row, or a data-free reason code naming why the row was skipped."""
    if not isinstance(row, Mapping):
        return "not_a_row"
    source, target = row.get("source"), row.get("target")
    if not isinstance(source, str) or not isinstance(target, str):
        return "missing_endpoint"
    source, target = source.strip(), target.strip()
    if not source or not target:
        return "missing_endpoint"
    # The graph producer excludes self-loops. Defend that contract at this boundary.
    if source == target:
        return "self_loop"
    raw_weight = row.get("weight")
    if isinstance(raw_weight, bool) or (
        raw_weight is not None and not isinstance(raw_weight, (int, float, str))
    ):
        return "bad_weight"
    try:
        # An absent graph weight means the default positive weight, not zero.
        weight = 1.0 if raw_weight is None else float(raw_weight)
    except (ValueError, OverflowError):
        return "bad_weight"
    if not math.isfinite(weight) or weight <= 0:
        return "bad_weight"
    edge_uuid = row.get("edge_uuid")
    # Legacy edges without a durable ID still rank; they cannot be reinforced.
    indexed_uuid = edge_uuid if isinstance(edge_uuid, str) and edge_uuid.strip() else None
    return source, target, weight, indexed_uuid


def _sum_adjacency(
    rows: list[tuple[str, str, float, str | None]],
    eligible: set[str],
    *,
    scale: float = 1.0,
) -> dict[str, float]:
    scores: dict[str, float] = {}
    for source, target, weight, _ in rows:
        for uuid in (source, target):
            if uuid in eligible:
                scores[uuid] = scores.get(uuid, 0.0) + weight / scale
    return scores


def _current_adjacency_rows(
    adjacency_rows: list[object] | tuple[object, ...], temporal: RecallTemporalContext,
) -> tuple[list[tuple[str, str, float, str | None]], dict[tuple[str, str], list[str]], Counter[str]]:
    """Parse rows once, keeping only edges valid at the recall's captured time."""
    rows: list[tuple[str, str, float, str | None]] = []
    skipped: Counter[str] = Counter()
    edge_index: dict[tuple[str, str], list[str]] = {}
    for raw_row in adjacency_rows:
        row = _parse_adjacency_row(raw_row)
        if isinstance(row, str):
            skipped[row] += 1
            continue
        # Edges that were not valid at this recall's captured time do not shape its ranking.
        if temporal_role(temporal_fact_metadata(raw_row), context=temporal) not in (
            TemporalRole.CURRENT, TemporalRole.UNKNOWN,
        ):
            continue
        source, target, _, edge_uuid = row
        rows.append(row)
        if edge_uuid is not None:
            pair = (min(source, target), max(source, target))
            edge_index.setdefault(pair, []).append(edge_uuid)
    return rows, edge_index, skipped


def _traversed_edges(
    result_uuid_set: set[str], edge_index: dict[tuple[str, str], list[str]],
) -> list[str]:
    # Preserve the CF-75 one-query batching and first-seen identifier order.
    return list(dict.fromkeys(
        edge_uuid
        for (a, b), edge_uuids in edge_index.items()
        if a in result_uuid_set and b in result_uuid_set
        for edge_uuid in edge_uuids
    ))


async def _try_reinforcement_step(
    operation: str, callback: Callable[..., int], uuids: list[str], namespace: str | None,
) -> int:
    try:
        return await asyncio.to_thread(callback, uuids, namespace=namespace)
    except Exception as exc:
        # Stack frames and exception class names only: messages can echo graph data.
        logger.warning(
            "Recall %s failed for %d identifiers (%s, code=%s); returning results unchanged",
            operation, len(uuids), type(exc).__name__, _safe_error_code(exc),
            exc_info=withheld_exc_info(exc),
        )
        return 0


class RecallAdjacencyMixin:
    """Adjacency computation, post-recall updates, and assertion shadow pass."""

    async def _compute_adjacency(
        self,
        eligible_uuids: list[str],
        context_node_ids: list[str] | None,
        namespace: str | None = None,
        *,
        degradation_notes: list[str] | None = None,
        temporal: RecallTemporalContext | None = None,
    ) -> tuple[dict[str, float], dict[tuple[str, str], list[str]]]:
        """Fetch and normalize adjacency scores; return (adjacency_map, edge_index).

        ``adjacency_map`` maps uuid → normalized [0, 1] adjacency weight.
        ``edge_index`` maps (min_uuid, max_uuid) → list of edge uuids for the pair.

        ``namespace``, when set, constrains the adjacency traversal to same-namespace
        edges only (SSOT-04) -- otherwise context/structural edges from a foreign
        namespace could influence ranking even though the initial candidate fetch was
        already namespace-scoped.

        ``degradation_notes``, when given, receives a caller-facing note if the adjacency fetch
        fails, so ranking without adjacency is not reported as a normal recall (#923).
        """
        try:
            adjacency_rows = await asyncio.to_thread(
                self.graph_adapter.fetch_adjacency_pairs,
                eligible_uuids,
                context_node_ids,
                namespace,
            )
            if not isinstance(adjacency_rows, (list, tuple)):
                raise TypeError("adjacency adapter returned an invalid row collection")
        except Exception:
            logger.exception(
                "Recall adjacency fetch failed for %d candidates; continuing without adjacency",
                len(eligible_uuids),
            )
            if degradation_notes is not None:
                degradation_notes.append(
                    "Graph adjacency unavailable; results were ranked without adjacency scores.")
            return {}, {}

        rows, edge_index, skipped = _current_adjacency_rows(
            adjacency_rows, temporal or RecallTemporalContext.capture(),
        )
        if skipped:
            logger.warning(
                "Recall skipped malformed adjacency rows (count=%d %s)",
                skipped.total(),
                " ".join(f"{reason}={n}" for reason, n in sorted(skipped.items())),
            )
        eligible = set(eligible_uuids)
        adjacency_map = _sum_adjacency(rows, eligible)
        max_adj = max(adjacency_map.values(), default=0.0)
        if not math.isfinite(max_adj):
            # Positive finite weights can still overflow in aggregate. Only rescale on
            # overflow so ordinary rankings preserve their existing floating-point math.
            scale = max(row[2] for row in rows)
            adjacency_map = _sum_adjacency(rows, eligible, scale=scale)
            max_adj = max(adjacency_map.values())
        if max_adj > 0:
            adjacency_map = {k: v / max_adj for k, v in adjacency_map.items()}

        return adjacency_map, edge_index

    async def _post_recall_updates(
        self,
        top_results: list[ScoredMemory],
        metadata_by_uuid: dict[str, Any],
        edge_index: dict[tuple[str, str], list[str]],
        *,
        namespace: str | None,
    ) -> int:
        """Touch accessed nodes, increment traversed edge weights, schedule rehydration.

        All three writes (touch, edge reinforcement, rehydration) are limited to the recall's
        ``namespace`` when it has one.
        Returns the count of nodes whose last_accessed was updated.
        """
        result_uuids = [r.uuid for r in top_results if r.memory_type != "EPISODIC_PENDING"]
        if not result_uuids:
            return 0
        nodes_touched = await _try_reinforcement_step(
            "node touch", self.graph_adapter.touch_retrieved_nodes, result_uuids, namespace,
        )
        traversed_edge_uuids = _traversed_edges(set(result_uuids), edge_index)
        if traversed_edge_uuids:
            await _try_reinforcement_step(
                "edge reinforcement", self.graph_adapter.increment_edge_weights, traversed_edge_uuids,
                namespace,
            )

        if self.lifecycle_service is not None:
            for result in top_results:
                if result.memory_type == "EPISODIC_PENDING":
                    continue
                meta = metadata_by_uuid.get(result.uuid)
                if meta and str(meta.get("freshness") or FreshnessState.ACTIVE) == FreshnessState.COMPRESSED:
                    try:
                        self._schedule_rehydration(
                            result.uuid,
                            **({"namespace": namespace} if namespace is not None else {}),
                        )
                    except Exception as exc:
                        logger.warning(
                            "Recall rehydration scheduling failed (%s, code=%s); continuing",
                            type(exc).__name__, _safe_error_code(exc),
                            exc_info=withheld_exc_info(exc),
                        )

        return nodes_touched

    async def _run_assertion_shadow(
        self,
        query: str,
        namespace: str | None,
        candidate_inputs: list[dict[str, object]],
        metadata_by_uuid: dict[str, Any],
        query_project: str | None = None,
        query_files: tuple[str, ...] = (),
        tuning: RetrievalTuningConfig | None = None,
        temporal: RecallTemporalContext | None = None,
    ) -> AssertionShadowTrace:
        """Observe-only oracle/warden pass over the recall candidate set.

        SHADOW means: this records what the AssertionPipeline *would* have admitted /
        flagged / refused and how the oracle combiner *would* have ranked the
        candidates — it never changes the recall results, never writes the graph, and
        never raises into the recall path (the caller wraps it). Its only effect is the
        :class:`AssertionShadowTrace` attached to the retrieval trace, so the frontier
        oracle stack can be measured against the shipped ScoringService ranking on the
        live graph before any active wiring.

        The candidate ``metadata`` is the prefetched ``fetch_candidate_metadata`` snapshot
        plus ``evidence_kinds`` and ``project`` derived by ``_attach_frontier_metadata``
        (SUPPORTED_BY :Evidence, structural ANCHORED_TO project, episode source). ``created_at``
        + ``evidence_kinds`` give Temporal/Evidence real anchors; the candidate ``project`` +
        the query's ``file_context_project`` give the ScopeOracle a real project axis. Still
        absent by data-model limit: ``repo``/``branch`` are not modeled anywhere;
        ``valid_at``/``expired_at`` are graphiti EDGE bitemporal; and ``artifact_type``/
        ``anchors`` live on gated L4 ``Artifact`` nodes. So Scope runs on project+namespace
        only and Intent runs partial — recorded in ``note``.
        """
        from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
        from menhir.domain.oracles import CandidateMemory, QueryContext
        from menhir.domain.temporal_intent import capture_recall_temporal
        from menhir.domain.temporal_lens import TemporalLens
        from menhir.services.assertion_pipeline import AssertionPipeline

        cmems = []
        for c in candidate_inputs:
            md = dict(metadata_by_uuid.get(str(c["uuid"]), {}))
            md["similarity"] = _oracle_similarity(
                float(c.get("similarity") or 0.0),
                c.get("retrieval_score_kind"),
            )
            cmems.append(CandidateMemory(
                id=str(c["uuid"]),
                content=str(c.get("content") or c.get("name") or ""),
                metadata=md,
            ))
        temporal = temporal or capture_recall_temporal(query)
        qctx = QueryContext(
            text=query,
            intent=(
                TemporalLens.HISTORICAL
                if temporal.cutoff is not None and tuning is not None and tuning.enable_intent_lens
                else TemporalLens.CURRENT
            ),
            namespace=namespace,
            project=query_project,
            files=query_files,
            temporal=temporal,
        )
        pipeline = AssertionPipeline(
            LogSpaceOracleCombiner(),
            auto_intent=tuning.enable_intent_lens if tuning else False,
            contradiction_interrupt=tuning.enable_contradiction_interrupt if tuning else False,
        )
        resolved_lens = pipeline._resolve_intent(qctx).intent
        outcome = await pipeline.run(qctx, cmems)
        rows = [
            AssertionShadowRow(
                candidate_id=r.candidate_id,
                rank=r.rank,
                decision=r.decision.value,
                score=r.score,
                label=r.label,
            )
            for r in outcome.ranked
        ]
        return AssertionShadowTrace(
            intent=resolved_lens,
            admitted=len(outcome.admitted),
            flagged=len(outcome.flagged),
            refused=len(outcome.refused),
            rows=rows,
            note=(
                "observe-only: results unchanged. created_at feeds Temporal; evidence_kinds "
                "(SUPPORTED_BY/ANCHORED_TO/episode-source) feeds Evidence; project "
                "(ANCHORED_TO structure_project vs query file_context_project) + namespace feed "
                "Scope; artifact_type/artifact_status/superseded_by feed Intent/Temporal (#575). "
                "Still absent: repo/branch (not modeled), valid_at/expired_at (edge bitemporal) "
                "-- so Scope is project+namespace only."
            ),
        )
