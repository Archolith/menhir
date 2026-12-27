"""Embed-breaker notes and small recall-note helpers.

Part of menhir.services.recall_pipeline; re-exported by that facade.
"""

from __future__ import annotations

import math
from typing import Any

from menhir.domain.count_anchor_hint import count_unavailable_hint
from menhir.domain.stale_lead import attribute_nouns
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




def _verdict_answers_count_query(verdict: Any, query: str) -> bool:
    """True when a current/as-of authority verdict actually answers this count question (#1192)."""
    if getattr(verdict, "kind", None) not in ("current", "as_of"):
        return False
    attribute = getattr(verdict, "attribute", None)
    if attribute is None:
        return True
    query_nouns = attribute_nouns(query)
    slot_nouns = attribute_nouns(str(attribute)) | attribute_nouns(getattr(verdict, "scope", None))
    if getattr(verdict, "basis", None) == "counted":
        return not slot_nouns or bool(slot_nouns & query_nouns)
    return bool(slot_nouns) and slot_nouns <= query_nouns


def _count_unavailable_note(service: Any, query: str, namespace: str | None, authority_layer: Any) -> str | None:
    """The #1110 note for a count question that recall answers with mentions and no total.

    Only where a total could have come back: counting and the authority layer on. A current or
    as-of verdict suppresses the note only when its slot answers the question (#1192)."""
    applies = (
        getattr(service, "counting_enabled", False)
        and getattr(service, "scalar_view_authority_enabled", False)
        and not any(_verdict_answers_count_query(v, query) for v in (authority_layer or ()))
    )
    return count_unavailable_hint(query, has_counted_total=not applies)
