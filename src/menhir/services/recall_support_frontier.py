"""Facet pass, frontier application/metadata, and authority suppression planning.

Part of RecallSupportMixin; composed by menhir.services.recall_support.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from menhir.domain.query_privacy import query_ref, withheld_exc_info
from menhir.domain.recall import WardenExecutionStatus, ScoredMemory
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.retrieval_trace_models import (
    FacetReaderUnavailableTrace, FacetShadowRow, FacetShadowTrace,
)
from menhir.domain.temporal import RecallTemporalContext
from menhir.infrastructure.telemetry import record_mcp_event
from menhir.services.recall_policies import (
    _blend_oracle_order, _frontier_trace_enabled, _oracle_similarity,
)
from menhir.services.recall_support_core import logger


def _provenance_values(raw: object) -> list[Any] | tuple[Any, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError("provenance field must be a list or tuple")
    return raw


def _provenance_anchors(raw: object) -> tuple[str, ...]:
    values: list[str] = []
    for value in _provenance_values(raw):
        if value is None:  # A structural anchor may lack either property.
            continue
        if not isinstance(value, str):
            raise ValueError("provenance anchor must be text")
        values.append(value)
    return tuple(values)


async def _record_frontier_failure(query: str, namespace: str | None) -> None:
    try:
        await asyncio.to_thread(
            record_mcp_event,
            kind="background",
            operation="frontier_apply",
            payload={"query_ref": query_ref(query)},
            result={"error": "frontier_apply_failed"},
            success=False,
            namespace=namespace,
        )
    except Exception as exc:
        logger.debug("Frontier failure telemetry unavailable: %s", type(exc).__name__)


class RecallFrontierMixin:
    """Facet pass, frontier application/metadata, and authority suppression planning."""

    async def _run_facet_pass(
        self,
        query: str,
        namespace: str | None,
        eligible_uuids: list[str],
        *,
        query_project: str | None = None,
        query_files: tuple[str, ...] = (),
        active: bool = False,
    ) -> FacetShadowTrace:
        """FACET candidate-generation pass over the recall pool.

        By default this is the observe-only shadow. With ``active=True`` the caller
        fuses the returned order into candidate ranking. One bounded bulk graph query
        derives facets from ANCHORED_TO/DEFINES + metadata; scope/stale discipline is
        deferred to the warden chain.
        """
        from menhir.domain.facet_candidate_source import FacetCandidateSource
        from menhir.domain.facet_derivation import derive_facets
        from menhir.domain.facets import FacetedQuery
        from menhir.infrastructure.graph_backend import GraphOperationNotImplemented

        q_facets = derive_facets(
            content=query, project=query_project, namespace=namespace, anchored_files=query_files,
        )
        query_pairs = sorted(f"{f}={v}" for f, v in q_facets.discrete_pairs())
        backend = getattr(self.graph_adapter, "backend", None)
        factory = getattr(backend, "facet_graph_reader", None)
        try:
            reader = factory(namespace=namespace) if factory is not None else None
        except GraphOperationNotImplemented:
            reader = None
        if reader is None:  # unavailable is distinct from a successful empty graph result
            return FacetReaderUnavailableTrace(
                pool=len(eligible_uuids), candidates=0, query_facets=query_pairs, rows=[],
                note=(
                    "active facet unavailable: no facet graph reader; base ranking retained."
                    if active
                    else "observe-only: no facet graph reader on the graph adapter; "
                    "facet shadow skipped."
                ),
            )

        source = FacetCandidateSource(reader)
        explanations = await asyncio.to_thread(
            source.contribute, FacetedQuery(facets=q_facets), list(eligible_uuids)
        )
        rows = [
            FacetShadowRow(
                candidate_id=e.memory_id, rank=e.rank, score=e.score,
                convergence=e.convergence, matched_required=e.matched_required,
            )
            for e in explanations
        ]
        return FacetShadowTrace(
            pool=len(eligible_uuids),
            candidates=len(explanations),
            query_facets=query_pairs,
            rows=rows,
            note=(
                "active: FACET overlap + meet-point convergence fused into candidate ranking; "
                "scope/stale discipline deferred to the warden chain."
                if active
                else "observe-only: FACET candidate generation over the recall pool by facet "
                "overlap + meet-point convergence; scope/stale discipline deferred to the "
                "warden chain. Results unchanged."
            ),
        )

    async def _apply_frontier(
        self,
        query: str,
        namespace: str | None,
        scored: list[ScoredMemory],
        metadata_by_uuid: dict[str, Any],
        tuning: RetrievalTuningConfig,
        query_project: str | None = None,
        query_files: tuple[str, ...] = (),
        warden_status: WardenExecutionStatus | None = None,
        rerank_results: dict[str, Any] | None = None,
        explain: dict[str, Any] | None = None,
        temporal: RecallTemporalContext | None = None,
    ) -> tuple[list[ScoredMemory], str | None]:
        """Apply the ACTIVE frontier portions to the post-floor survivors.

        ``rerank_results`` (oracle_combined): the rerank oracle's results for this recall. They
        join the combiner as a precomputed batch oracle and the combiner's rank becomes the
        order: rerank-scored candidates first, then the rest, no residual blend. ``explain``, when
        given, receives the combiner packets and warden decisions for the trace.

        Replaces the ScoringService order with the oracle combiner order
        (``enable_oracle_ranking``) and/or applies the warden gate
        (``enable_warden_gate``: drop REFUSED, label FLAGGED). The source-aware floor has
        already run inside ScoringService, so junk is gone either way — this only reorders
        and gates the survivors. ``enable_intent_lens`` selects the temporal lens fed to the
        oracle/warden path (no effect on its own).

        Unlike the observe-only shadow, this CHANGES results, so it must fail safe: any
        error degrades to the input (ScoringService) order — never breaks recall. Returns
        ``(results, note)``.
        """
        from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
        from menhir.domain.oracles import CandidateMemory, QueryContext
        from menhir.domain.temporal_intent import capture_recall_temporal
        from menhir.domain.temporal_lens import TemporalLens
        from menhir.services.assertion_pipeline import AssertionPipeline
        from menhir.services.oracle_executor import OracleExecutor
        from menhir.services.rerank_oracle import RERANK_ORACLE_NAME, PrecomputedBatchOracle, logits_of
        from menhir.services.retrieval_oracles import default_oracles

        try:
            rerank_logits = logits_of(rerank_results) if rerank_results is not None else None
            combined = rerank_logits is not None
            if not (combined or tuning.enable_oracle_ranking or tuning.enable_warden_gate):
                return scored, None
            temporal = temporal or capture_recall_temporal(query)
            cmems = []
            for s in scored:
                md = dict(metadata_by_uuid.get(s.uuid, {}))
                # Inject ScoringService's retrieval relevance on SemanticOracle's [0, 1]
                # contract. The source value is RRF, not cosine, for normal graph search.
                md["similarity"] = _oracle_similarity(
                    s.breakdown.semantic_similarity,
                    s.retrieval_score_kind,
                )
                cmems.append(CandidateMemory(id=s.uuid, content=str(s.content or s.name or ""), metadata=md))
            qctx = QueryContext(
                text=query,
                intent=(
                    TemporalLens.HISTORICAL
                    if temporal.cutoff is not None and tuning.enable_intent_lens
                    else TemporalLens.CURRENT
                ),
                namespace=namespace,
                project=query_project,
                files=query_files,
                temporal=temporal,
            )
            executor = (
                OracleExecutor(
                    default_oracles(),
                    batch_oracles=[PrecomputedBatchOracle(RERANK_ORACLE_NAME, rerank_results)],
                )
                if combined and rerank_results is not None else None
            )
            pipeline = AssertionPipeline(
                LogSpaceOracleCombiner(tuning.oracle_role_weights), executor=executor,
                auto_intent=tuning.enable_intent_lens,
                contradiction_interrupt=tuning.enable_contradiction_interrupt,
            )
            outcome = await pipeline.run(qctx, cmems)
            ranked = outcome.ranked

            if _frontier_trace_enabled():
                import collections
                breakdown = collections.Counter(
                    f"{r.decision.value}:{r.reason}" for r in ranked
                )
                logger.warning(
                    "FRONTIER_TRACE ns=%s query=%s cands=%d admitted=%d flagged=%d refused=%d breakdown=%s",
                    namespace, query_ref(query), len(cmems), len(outcome.admitted),
                    len(outcome.flagged), len(outcome.refused), dict(breakdown),
                )

            result = scored
            if rerank_logits is not None:
                # Head (rerank-scored) before tail whatever the weights; combiner rank inside each.
                rank_of = {r.candidate_id: r.rank for r in ranked}
                incoming = {s.uuid: i for i, s in enumerate(scored)}
                result = sorted(
                    scored,
                    key=lambda s: (
                        s.uuid not in rerank_logits,
                        rank_of.get(s.uuid, len(rank_of)),
                        incoming[s.uuid],
                    ),
                )
                # F06: rewrite final_score with a running minimum so final_score is non-increasing
                # in rank order. Smaller than changing ContextBuilderService._deduplicate.
                running_min = None
                result = [
                    replace(
                        s,
                        final_score=(running_min := s.final_score if running_min is None else min(running_min, s.final_score)),
                    )
                    for s in result
                ]
            elif tuning.enable_oracle_ranking:
                rank_of = {r.candidate_id: r.rank for r in ranked}
                result = _blend_oracle_order(
                    result,
                    rank_of,
                    oracle_weight=tuning.oracle_rank_weight,
                )
            if tuning.enable_warden_gate:
                refused = {r.candidate_id for r in outcome.refused}
                label_of = {r.candidate_id: r.label for r in outcome.flagged}
                result = [
                    replace(s, warden_label=label_of[s.uuid]) if s.uuid in label_of else s
                    for s in result
                    if s.uuid not in refused
                ]
            portions = [
                p for p, on in (
                    ("oracle_combined", combined),
                    ("oracle_ranking", tuning.enable_oracle_ranking and not combined),
                    ("warden_gate", tuning.enable_warden_gate),
                    ("intent_lens", tuning.enable_intent_lens),
                ) if on
            ]
            note = ("frontier: " + ",".join(portions)) if portions else None
            if warden_status is not None:
                warden_status.state = (
                    ("applied" if len(ranked) == len(scored) and not outcome.oracle_failures else "partial")
                    if tuning.enable_warden_gate else "computed_not_applied"
                )
                warden_status.evaluated = len(ranked)
                warden_status.unassessed = max(0, len(scored) - len(ranked))
                if tuning.enable_warden_gate:
                    warden_status.applied_guards = tuple(w.name for w in pipeline.wardens) if ranked else ()
                    warden_status.refused = len(outcome.refused)
                    warden_status.flagged = len(outcome.flagged)
                if outcome.oracle_failures > 0:
                    warden_status.add_gap("oracle_failed")
            if explain is not None:
                explain["packets"] = outcome.packets
                explain["decisions"] = {r.candidate_id: r for r in ranked}
            return result, note
        except Exception as exc:  # active path: degrade to the old order, never break recall
            logger.error(
                "Frontier apply failed query=%s -> degrading to ScoringService order: %s",
                query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
            )
            if explain is not None:
                explain.clear()  # never explain a ranking that was discarded
            if warden_status is not None:
                warden_status.state = "failed"
                warden_status.evaluated = warden_status.flagged = warden_status.refused = 0
                warden_status.unassessed = len(scored)
                warden_status.applied_guards = ()
            await _record_frontier_failure(query, namespace)
            return scored, None

    async def _attach_frontier_metadata(
        self,
        uuids: list[str],
        metadata_by_uuid: dict[str, Any],
        *, warden_status: WardenExecutionStatus | None = None,
        include_current_edge_projection: bool = True,
        namespace: str | None = None,
    ) -> None:
        """Merge DERIVED ``evidence_kinds`` and ``project`` into candidate metadata.

        Entity nodes store neither field; both are derived from graph provenance:
          - ``evidence_kinds`` from SUPPORTED_BY :Evidence, a ``file`` anchor when the
            candidate is structurally ANCHORED_TO code, and MENTIONS-ing episode sources
            mapped via ``evidence_kind_for_source``.
          - ``project`` from the structural anchor's ``structure_project``, but ONLY when all
            anchors agree on a single project (a memory spanning projects is left unscoped so
            the ScopeOracle stays permissive rather than inventing a false conflict).
        Feeds both the warden gate and the shadow (they read these metadata keys). Best-effort:
        a fetch failure leaves both absent (warden treats as unanchored; scope stays unknown)
        and never breaks recall."""
        from menhir.domain.artifact_role import derive_work_artifact_projection, merge_work_artifact_roles
        from menhir.domain.self_reinforcement import episode_source_evidence_kind
        from menhir.domain.temporal import derive_edge_temporal_projection

        def _norm_path(raw: object) -> str:
            cleaned = str(raw or "").strip().replace("\\", "/")
            while cleaned.startswith("./"):
                cleaned = cleaned[2:]
            return cleaned

        if not uuids:
            return
        try:
            rows = await asyncio.to_thread(
                self.graph_adapter.fetch_candidate_provenance, uuids,
                **({} if namespace is None else {'namespace': namespace}),
            )
            if not isinstance(rows, (list, tuple)):
                raise ValueError("provenance fetch did not return rows")
        except Exception as exc:
            if warden_status is not None:
                warden_status.add_gap("provenance_unavailable")
            logger.warning(
                "Provenance fetch failed; leaving metadata unchanged: %s", type(exc).__name__,
                exc_info=withheld_exc_info(exc),
            )
            return
        expected = set(uuids)
        seen: set[str] = set()
        for row in rows:
            try:
                if not isinstance(row, Mapping):
                    raise ValueError("provenance row is not a mapping")
                raw_uuid = row.get("uuid")
                if not isinstance(raw_uuid, str) or not (uuid := raw_uuid.strip()):
                    raise ValueError("provenance row has no uuid")
                if uuid not in expected or uuid not in metadata_by_uuid:
                    continue
                kinds: set[str] = set()
                for raw_kind in _provenance_values(row.get("evidence_node_kinds")):
                    if isinstance(raw_kind, str):
                        normalized_kind = raw_kind.strip().lower()
                        if normalized_kind:
                            kinds.add(normalized_kind)
                anchor_projects = {p for p in _provenance_anchors(row.get("anchor_projects")) if p}
                anchor_paths = tuple(
                    sorted(
                        {
                            norm
                            for p in _provenance_anchors(row.get("anchor_paths"))
                            if (norm := _norm_path(p))
                        }
                    )
                )
                if anchor_projects or anchor_paths:
                    kinds.add("file")  # anchored to real code == a file anchor
                for src in _provenance_values(row.get("episode_sources")):
                    if src is None:
                        continue
                    source_kind = episode_source_evidence_kind(src)
                    if source_kind is not None:
                        kinds.add(source_kind)
                work_proj = derive_work_artifact_projection(_provenance_values(row.get("work_artifacts")))
                edge_temporal = (
                    derive_edge_temporal_projection(row.get("fact_temporal")) if include_current_edge_projection else {}
                )
                original = metadata_by_uuid[uuid]
                if original is not None:
                    meta = dict(original)
                    meta["evidence_kinds"] = tuple(sorted(kinds))
                    if len(anchor_projects) == 1:
                        meta["project"] = next(iter(anchor_projects))
                    if anchor_paths:
                        meta["files"] = anchor_paths
                        existing_anchors = {
                            norm
                            for a in _provenance_values(meta.get("anchors"))
                            if (norm := _norm_path(a))
                        }
                        meta["anchors"] = tuple(sorted(existing_anchors | set(anchor_paths)))
                    if not meta.get("artifact_status") and work_proj.get("artifact_status"):
                        meta["artifact_status"] = work_proj["artifact_status"]
                    if not meta.get("superseded_by") and work_proj.get("superseded_by"):
                        meta["superseded_by"] = work_proj["superseded_by"]
                    merge_work_artifact_roles(meta, work_proj)
                    if not meta.get("valid_at") and edge_temporal.get("valid_at"):
                        meta["valid_at"] = edge_temporal["valid_at"]
                    if not meta.get("invalid_at") and edge_temporal.get("invalid_at"):
                        meta["invalid_at"] = edge_temporal["invalid_at"]
                    if edge_temporal.get("all_facts_expired"):
                        meta["all_facts_expired"] = True
                    original.update(meta)
                    seen.add(uuid)
            except Exception as exc:
                if warden_status is not None:
                    warden_status.add_gap("provenance_malformed_row")
                logger.error(
                    "Recall skipped malformed provenance row: %s", type(exc).__name__,
                    exc_info=withheld_exc_info(exc),
                )

        if warden_status is not None and expected - seen:
            warden_status.add_gap("provenance_missing_rows")

    async def _plan_view_authority_suppression(
        self, query: str, namespace: str, candidate_inputs: list[dict[str, object]]
    ) -> frozenset[str]:
        """Provenance-linked current-state View suppression (Step 7 canary).

        Returns the candidate uuids a current scalar_state View is authorised to suppress: empty
        unless an EXPLICIT current-state query has provenance-linked stale predecessors that pass all
        six authority gates. The candidate uuids passed here are RECALL candidate `:Entity` semantic-
        memory nodes; `suppressible_provenance` bridges each to the typed-assertion log via its shared
        source, the episode that MENTIONS it or the user turn that episode was projected from, and
        returns suppression in that SAME entity space. A shared source does not show that
        a candidate is about the slot, so its own text is checked too, and the question's subject is
        resolved from the question (#568, #1253). A memory linked only through a user turn is never
        hidden for now (`HIDE_THROUGH_USER_TURN`, #1672). Read-only; never mutates the graph."""
        from menhir.domain.scalar_view_authority import QueryIntent
        from menhir.domain.scalar_view_suppression import (
            HIDE_THROUGH_USER_TURN,
            authority_query_intent,
            plan_view_suppression,
        )
        from menhir.infrastructure.audit_trail import RECALL as _audit
        from menhir.services.recall_pipeline_core import _inferred_self_on
        from menhir.services.replaced_value_match import mark_replaced_value_rows, resolve_query_subjects

        # Audit every decision point so a replay can tell WHY suppression did or did not fire:
        # non-current intent vs no suppressible provenance surfaced (a "nothing to suppress" quirk)
        # vs a gate that advisory'd on a surfaced row (a real gap). Behavior-neutral, toggle-gated.
        _audit.begin()
        uuids = [str(c["uuid"]) for c in candidate_inputs]
        intent = authority_query_intent(query)
        _audit.audit("intent", intent.value, namespace=namespace,
                     details={"query_ref": query_ref(query), "candidates": len(uuids), "candidate_uuids": uuids})
        if intent is not QueryIntent.CURRENT_STATE:
            _audit.audit("skip", "not_current_state", namespace=namespace)
            return frozenset()
        backend = getattr(self.graph_adapter, "backend", None)
        if backend is None:
            _audit.audit("skip", "no_neo4j", namespace=namespace)
            return frozenset()
        rows = await asyncio.to_thread(
            backend.suppressible_provenance,
            namespace=namespace, candidate_uuids=uuids
        )
        _audit.audit("provenance", "fetched", namespace=namespace,
                     details={"row_count": len(rows),
                              "row_candidate_uuids": [str(r.get("candidate_uuid")) for r in rows]})
        if not rows:
            # No surfaced candidate is the source episode of a superseded predecessor for a current
            # View -> nothing suppressible was surfaced (the "quirk" branch, not a gate failure).
            _audit.audit("result", "nothing_suppressible", namespace=namespace,
                         details={"candidates": len(uuids)})
            return frozenset()
        texts = {
            str(c["uuid"]): " ".join(str(c[key]) for key in ("name", "content") if c.get(key))
            for c in candidate_inputs
        }
        # Rows the user-turn switch holds back must not decide whom the question is about either.
        displays = {
            str(r.get("subject_uuid")): str(r.get("subject_display") or "")
            for r in rows if HIDE_THROUGH_USER_TURN or not r.get("through_user_turn")
        }
        rows = await asyncio.to_thread(mark_replaced_value_rows, query, rows, texts)
        plan = plan_view_suppression(
            query, rows, uuids,
            query_subjects=resolve_query_subjects(
                query, namespace, displays, inferred_self=_inferred_self_on(self)),
        )
        # Per-row gate verdict: an advisory here on a surfaced row is where a real gap would show.
        for d in plan.decisions:
            _audit.audit("gate", d.outcome, namespace=namespace,
                         details={"candidate_uuid": d.candidate_uuid, "attribute": d.slot_attribute,
                                  "gate": d.gate, "reason": d.reason})
        _audit.audit("result", "suppressed" if plan.any_suppressed else "no_suppression",
                     namespace=namespace,
                     details={"suppressed": sorted(plan.suppressed_uuids), "rows": len(rows)})
        if plan.any_suppressed:
            logger.info(
                "View authority suppressed %d candidate(s) for current-state query=%s: %s",
                len(plan.suppressed_uuids),
                query_ref(query),
                sorted(plan.suppressed_uuids),
            )
        return plan.suppressed_uuids
