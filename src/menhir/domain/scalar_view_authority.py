"""How a question relates to a scalar value over time, and which evidence tiers let a View lead.

:class:`QueryIntent` names the relation (current state, history, previous value, comparison,
ambiguous). :func:`authority_query_intent` maps a question to it with the deterministic temporal lens.
:data:`FOUNDATION_TIERS` lists the evidence tiers on which a current ``scalar_state`` View may lead
recall as the authoritative current verdict. Pure and side-effect free.
"""

from __future__ import annotations

from enum import Enum

from menhir.domain.temporal import TemporalQuery
from menhir.domain.temporal_intent import classify_temporal_intent
from menhir.domain.typed_assertion import EVIDENCE_TIERS

__all__ = [
    "FOUNDATION_TIERS",
    "QueryIntent",
    "authority_query_intent",
]

#: FOUNDATION tiers (decision 7.G/10.G, gotcha G10): a View may LEAD as the authoritative CURRENT
#: verdict only when its effective tier rests on a SOURCE FOUNDATION -- an admitted user statement or a
#: trusted non-probabilistic write -- NOT merely that a probabilistic extractor produced a typed
#: assertion. `agent` is exactly that probabilistic-extraction tier (`PERCEPTION_EVIDENCE_TIER`), which
#: `memory-governance.md` forbids from self-authorizing, so it is EXCLUDED here. A View whose effective
#: tier is `agent`-only stays ADVISORY (injected + visible, but never marked the current authority).
#: NOTE: today typed perception forces every assertion to `agent`, so until a user-asserted foundation
#: tier becomes reachable (the G14 `:TurnEvidence` declarant bridge + a write path that stamps a
#: foundation tier), this correctly yields advisory-only -- the safe governance posture, degrading to
#: leading automatically once a real foundation exists. This is the tier PROXY for the declarant-admission
#: check; the full 10.G basis gate (declarant=user independent of tier) supersedes it when G14 lands.
FOUNDATION_TIERS: frozenset[str] = frozenset(EVIDENCE_TIERS) - {"agent"}


class QueryIntent(str, Enum):
    """How the user's question relates to a slot's value over time."""

    CURRENT_STATE = "current_state"   # "How many coins do I own now?"
    HISTORY = "history"               # "How many coins have I owned over time?"
    PREVIOUS_VALUE = "previous_value" # "How many coins did I used to own?"
    COMPARISON = "comparison"         # "Do I own more coins than last year?"
    AMBIGUOUS = "ambiguous"           # intent could not be resolved


def authority_query_intent(query_text: str) -> QueryIntent:
    """Map a query to the authority intent via the deterministic temporal lens (conservative).

    CURRENT_STATE only when an EXPLICIT current cue matched (now/currently/today/...); a history
    cue -> PREVIOUS_VALUE; an as-of world-time query -> COMPARISON; a bare default -> AMBIGUOUS.
    A View does not lead a PREVIOUS_VALUE question; the other intents leave that to recall's own checks."""
    ti = classify_temporal_intent(query_text or "")
    if ti.query is TemporalQuery.AS_KNOWN_AT:
        return QueryIntent.PREVIOUS_VALUE
    if ti.query is TemporalQuery.AS_OF_WORLD:
        return QueryIntent.COMPARISON
    if ti.query is TemporalQuery.CURRENT_BELIEF and ti.cue is not None:
        return QueryIntent.CURRENT_STATE
    return QueryIntent.AMBIGUOUS
