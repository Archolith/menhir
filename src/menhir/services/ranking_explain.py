"""Ranking explain rows for traced recalls: one row per returned result, for every strategy."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from menhir.domain.retrieval_trace_models import RankingExplainRow
from menhir.domain.retrieval_tuning import RANKER_RERANKER_ONLY


def build_ranking_rows(
    results: Sequence[Any],
    strategy: str,
    rerank: Mapping[str, float],
    explain: Mapping[str, Any],
    weights: Mapping[str, float],
) -> list[RankingExplainRow]:
    """``explain`` is what ``_apply_frontier`` recorded (``packets``, ``decisions``), or empty."""
    packets = explain.get("packets") or {}
    decisions = explain.get("decisions") or {}
    rows: list[RankingExplainRow] = []
    for rank, item in enumerate(results, start=1):
        uuid = str(getattr(item, "uuid", ""))
        packet = packets.get(uuid)
        decision = decisions.get(uuid)
        # In reranker-only mode the combiner can run for warden decisions without
        # ordering results. Keep rationale/logits but do not report an ordering score.
        ordering_packet = packet if strategy != RANKER_RERANKER_ONLY else None
        contributions = dict(ordering_packet.contributions) if ordering_packet is not None else {}
        rows.append(RankingExplainRow(
            candidate_id=uuid,
            rank=rank,
            strategy=strategy,
            rerank_logit=rerank.get(uuid),
            role_logits=dict(packet.role_logits) if packet is not None else {},
            weights={role: weights.get(role, 1.0) for role in contributions},
            contributions=contributions,
            ranking_score=ordering_packet.ranking_score if ordering_packet is not None else None,
            combiner_rank=decision.rank if decision is not None else None,
            decision=decision.decision.value if decision is not None else None,
            reason=decision.reason if decision is not None else "",
            label=decision.label if decision is not None else None,
            labels=decision.labels if decision is not None else (),
            rationale=list(packet.rationale) if packet is not None else [],
        ))
    return rows
