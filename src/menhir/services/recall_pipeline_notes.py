"""Embed-breaker notes and small recall-note helpers.

Part of menhir.services.recall_pipeline; re-exported by that facade.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

from menhir.domain.count_anchor_hint import count_unavailable_hint
from menhir.domain.recall import ScalarAuthorityVerdict, ScoredMemory
from menhir.services.cross_encoder_rerank import sigmoid
from menhir.services.embedding_identity import comparable_model, embedder_model_name
from menhir.infrastructure.graphiti_client import _circuit_open_cause
from menhir.infrastructure.openai_rate_limit import QUOTA_REASON_CODE

from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,  # noqa: F401  (re-export pinned by test_cf60_scoring_constants_owned_by_domain)
    )




def embed_refusal_note(graphiti_client: Any, exc: BaseException, consequence: str) -> str | None:
    """The breaker note when ``exc`` is the embed breaker stopping a call, else None (#642).

    Covers a refusal and the provider error that tripped the breaker; None while it is closed,
    so an ordinary embed failure still raises.
    """
    classify = getattr(graphiti_client, "_embed_unavailable", None)
    try:
        stopped = classify(exc) if callable(classify) else None
    except Exception:
        stopped = None
    if stopped is None and _circuit_open_cause(exc) is None:
        return None
    return embed_breaker_note(graphiti_client, consequence=consequence)


def embed_breaker_note(
    graphiti_client: Any, *, consequence: str = "results are keyword-only"
) -> str | None:
    """Say why semantic matching is off when the embed breaker is not closed (#632).

    Reads the breaker snapshot once per recall; None when closed or unreadable.
    """
    snapshots = getattr(graphiti_client, "circuit_breaker_snapshots", None)
    if not callable(snapshots):
        return None
    try:
        snap = snapshots().get("embed") or {}
    except Exception:
        return None
    state = snap.get("state")
    if state not in ("open", "half_open"):
        return None
    if snap.get("reason") == QUOTA_REASON_CODE:
        cause = "embedding provider refused for billing"
    else:
        cause = "embedding provider unavailable"
    remaining = float(snap.get("cooldown_remaining_s") or 0.0)
    if state == "half_open" or remaining <= 0:
        when = "probe due now"
    else:
        when = f"next probe in {max(1, math.ceil(remaining / 60))}m"
    return f"semantic search off: {cause} ({when}); {consequence}"



def _embedding_model_kwargs(service: Any) -> dict[str, str]:
    """``{'model': name}`` when the current embedder model resolves, else nothing (no filter)."""
    model = comparable_model(embedder_model_name(service.graphiti_client))
    return {"model": model} if model else {}




def _count_unavailable_note(service: Any, query: str, authority_layer: Any) -> str | None:
    """The #1110 note for a count question that recall answers with mentions and no total.

    Only where a total could have come back: counting and the authority layer on. A current or
    as-of verdict, stated or counted, is an answer."""
    applies = (
        getattr(service, "counting_enabled", False)
        and getattr(service, "scalar_view_authority_enabled", False)
        and not any(getattr(v, "kind", None) in ("current", "as_of") for v in (authority_layer or ()))
    )
    return count_unavailable_hint(query, has_counted_total=not applies)


# Best reranked score, as sigmoid(logit), under which recall says nothing matched well. On saved
# LME questions this held for 85% with the asker's own memories removed and about 7% of answerable ones.
NO_STRONG_MATCH_BELOW = 0.001
NO_STRONG_MATCH_NOTE = (
    "No strong match: the best result scored very low for this query, so these memories may be unrelated."
)


def no_strong_match_note(
    results: Iterable[ScoredMemory], rerank: dict[str, float] | None,
    authority_layer: Iterable[ScalarAuthorityVerdict],
) -> str | None:
    """Note for a reranked recall whose best returned memory still scored very low.

    Reads the rerank logits, not ``final_score``, which ``oracle_combined`` replaces. A leading
    verdict states a value the cross-encoder often scores low (#922), so it silences the note."""
    logits = [rerank[r.uuid] for r in results if r.uuid in rerank] if rerank else []
    if not logits or any(v.status == "leads" for v in authority_layer):
        return None
    return NO_STRONG_MATCH_NOTE if sigmoid(max(logits)) < NO_STRONG_MATCH_BELOW else None
