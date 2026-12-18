"""Adjacency computation, post-recall updates, and assertion shadow pass.

Part of RecallSupportMixin; composed by menhir.services.recall_support.
"""

from __future__ import annotations

from menhir.domain.temporal import (
    RecallTemporalContext, TemporalRole, temporal_fact_metadata, temporal_role,
)

import asyncio
import math
from typing import Any
from menhir.domain.models import FreshnessState
from menhir.domain.recall import ScoredMemory
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.retrieval_trace_models import AssertionShadowRow, AssertionShadowTrace
from menhir.services.recall_policies import _oracle_similarity
from menhir.services.recall_support_core import logger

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
        eligible_uuid_set = set(eligible_uuids)
        try:
            adjacency_rows = await asyncio.to_thread(
                self.graph_adapter.fetch_adjacency_pairs,
                eligible_uuids,
                context_node_ids,
                namespace,
            )
        except Exception:
            logger.exception(
                "Recall adjacency fetch failed for %d candidates; continuing without adjacency",
                len(eligible_uuids),
            )
            if degradation_notes is not None:
                degradation_notes.append(
                    "Graph adjacency unavailable; results were ranked without adjacency scores.")
            return {}, {}
        adjacency_map: dict[str, float] = {}
        edge_index: dict[tuple[str, str], list[str]] = {}
        temporal = temporal or RecallTemporalContext.capture()
        for row in adjacency_rows:
            try:
                if temporal_role(temporal_fact_metadata(row), context=temporal) not in (
                    TemporalRole.CURRENT, TemporalRole.UNKNOWN,
                ):
                    continue
                source = str(row["source"] or "").strip()
                target = str(row["target"] or "").strip()
                if not source or not target:
                    raise ValueError("adjacency row is missing source or target")
                weight = float(row.get("weight") or 1.0)
                if not math.isfinite(weight):
                    raise ValueError("adjacency weight is not finite")
                edge_uuid = row.get("edge_uuid")
                if source in eligible_uuid_set:
                    adjacency_map[source] = adjacency_map.get(source, 0.0) + weight
                if target in eligible_uuid_set:
                    adjacency_map[target] = adjacency_map.get(target, 0.0) + weight
                if edge_uuid:
                    pair = (min(source, target), max(source, target))
                    edge_index.setdefault(pair, []).append(str(edge_uuid))
            except Exception as exc:
                logger.error(
                    "Recall skipped malformed adjacency row source=%r target=%r edge_uuid=%r: %s: %s",
                    row.get("source"),
                    row.get("target"),
                    row.get("edge_uuid"),
                    exc.__class__.__name__,
                    exc,
                    exc_info=True,
                )

        max_adj = max(adjacency_map.values(), default=0.0)
        if max_adj > 0:
            adjacency_map = {k: v / max_adj for k, v in adjacency_map.items()}

        return adjacency_map, edge_index

    async def _post_recall_updates(
        self,
        top_results: list[ScoredMemory],
        metadata_by_uuid: dict[str, Any],
        edge_index: dict[tuple[str, str], list[str]],
    ) -> int:
        """Touch accessed nodes, increment traversed edge weights, schedule rehydration.

        Returns the count of nodes whose last_accessed was updated.
        """
        result_uuids = [r.uuid for r in top_results if r.memory_type != "EPISODIC_PENDING"]
        nodes_touched = await asyncio.to_thread(self.graph_adapter.touch_retrieved_nodes, result_uuids)

        # CF-75: one ratchet query for every traversed edge, not one per edge. Each call was an
        # all-relationship scan, so the serial loop cost N scans of the whole relationship store --
        # 3,150,400 dbHits for 50 edges on a 21k-edge graph, growing with the graph as well as the
        # result set. Dedupe stays here (it decides which edges are traversed at all); the ratchet
        # itself is one round trip.
        result_uuid_set = set(result_uuids)
        traversed_edge_uuids: list[str] = []
        seen_edges: set[str] = set()
        for (a, b), edge_uuids in edge_index.items():
            if a in result_uuid_set and b in result_uuid_set:
                for edge_uuid in edge_uuids:
                    if edge_uuid not in seen_edges:
                        traversed_edge_uuids.append(edge_uuid)
                        seen_edges.add(edge_uuid)
        if traversed_edge_uuids:
            await asyncio.to_thread(
                self.graph_adapter.increment_edge_weights, traversed_edge_uuids,
            )

        if self.lifecycle_service is not None:
            for result in top_results:
                if result.memory_type == "EPISODIC_PENDING":
                    continue
                meta = metadata_by_uuid.get(result.uuid)
                if meta and str(meta.get("freshness") or FreshnessState.ACTIVE) == FreshnessState.COMPRESSED:
                    self._schedule_rehydration(result.uuid)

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
