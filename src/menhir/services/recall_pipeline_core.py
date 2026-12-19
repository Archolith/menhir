"""Shared constants, types and small helpers for the recall pipeline.

Part of menhir.services.recall_pipeline; re-exported by that facade.
"""

from __future__ import annotations

import logging
import math
from typing import Any, NamedTuple

from menhir.domain.assertion_operations import (
    adjusts_value,
    is_counting_occurrence,
    is_value_claim,
)
from menhir.infrastructure.self_binding import SelfBindMode, resolve_inferred_mode
from menhir.domain.recall import (
    NewerApproximateValue,
)
from menhir.domain.retrieval_tuning import (
    CandidateSource,
)

from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,  # noqa: F401  (re-export pinned by test_cf60_scoring_constants_owned_by_domain)
    )




logger = logging.getLogger("menhir.services.recall_pipeline")

# Distinct newer attributes read per stale-lead check; a full page is treated as unproven (advisory).
_STALE_LEAD_ATTR_LIMIT = 500

def _inferred_self_on(service: object) -> bool:
    """MENHIR_INFERRED_SELF_MODE observe/enforce: recall reads the inferred self tier too."""
    return resolve_inferred_mode(getattr(service, "inferred_self_mode", None)) is not SelfBindMode.OFF

# Degradation is deliberate: a slow or unavailable graph must not fail recall. But a programming
# error raised by a call whose signature we control is a bug, not an outage -- a stale signature
# once surfaced as a wrong answer (swallowed into `assert 0 == 1`) instead of an error. Split them.
_PROGRAMMING_ERRORS = (TypeError, AttributeError, NameError, KeyError)

# Synthetic result types with no contributing Graphiti episodes to attribute.
_NO_PROVENANCE_TYPES = frozenset({"SCALAR_STATE", "SCALAR_HISTORY", "OBSERVATION"})







def _listed_approximate(
    stale_by: tuple[str, ...], approx_by_id: dict[str, NewerApproximateValue],
) -> tuple[NewerApproximateValue, ...]:
    """Approximate rows among the ids that made a verdict advisory, by valid_at then id (#519)."""
    listed = [approx_by_id[i] for i in stale_by if i in approx_by_id]
    return tuple(sorted(listed, key=lambda a: (_valid_at_sort_key(a.valid_at), a.assertion_id)))


def _valid_at_sort_key(raw: object) -> float:
    """valid_at as epoch seconds for ordering; unparsable or missing sorts lowest."""
    from menhir.domain.temporal import parse_iso8601  # strips Neo4j's "[UTC]" suffix (S3.6.2/F06)
    parsed = parse_iso8601(raw)
    return float("-inf") if parsed is None else parsed.timestamp()


_LANE_INJECTED_SOURCES = frozenset({CandidateSource.SCALAR_AUTHORITY, CandidateSource.OBSERVATION})


def _lane_injected_first(candidates: list[Any], top_n: int) -> list[Any]:
    """Up to half of the cross-encoder head (``top_n // 2``) goes to injected candidates,
    authority first, then observation/history, so the head scores them instead of flooring them
    behind ``rerank_top_n`` search hits. The rest keep their order (#922)."""
    injected = sorted(
        (c for c in candidates if c.source in _LANE_INJECTED_SOURCES),
        key=lambda c: c.source != CandidateSource.SCALAR_AUTHORITY,
    )[:max(0, top_n) // 2]
    head = {id(c) for c in injected}
    return injected + [c for c in candidates if id(c) not in head]


class _LaneSnapshot(NamedTuple):
    """What an injection lane mutates, so a failed lane can be undone. Dicts are copied: a View
    that won search is upgraded in place."""

    candidate_inputs: list[Any]
    metadata_by_uuid: dict[str, Any]
    authority_len: int

    @classmethod
    def take(
        cls, candidate_inputs: list[Any], metadata_by_uuid: dict[str, Any], authority_layer: list[Any],
    ) -> "_LaneSnapshot":
        return cls([dict(c) for c in candidate_inputs], dict(metadata_by_uuid), len(authority_layer))

    def restore(
        self, candidate_inputs: list[Any], metadata_by_uuid: dict[str, Any], authority_layer: list[Any],
    ) -> None:
        candidate_inputs[:] = self.candidate_inputs
        metadata_by_uuid.clear()
        metadata_by_uuid.update(self.metadata_by_uuid)
        del authority_layer[self.authority_len:]


def _protected_leads(scored: list[Any], n: int) -> set[str]:
    """Leading authority candidates the result cut must keep: at most ``max(1, n // 2)``, by
    rank, so injected Views can never push out every search result (#922)."""
    if n <= 0:
        return set()
    return set([m.uuid for m in scored if m.is_scalar_authority][:max(1, n // 2)])


def _cut_keeping(scored: list[Any], n: int, keep: set[str]) -> list[Any]:
    """``scored[:n]``, except ranked entries in ``keep`` past the cut displace the lowest-ranked
    others. Rank order is preserved and the count is still ``n`` (#922)."""
    must = [m.uuid for m in scored if m.uuid in keep][:max(0, n)]
    rest = [m.uuid for m in scored if m.uuid not in keep][:max(0, n - len(must))]
    chosen = set(must) | set(rest)
    return [m for m in scored if m.uuid in chosen]


# Cap on anchor rows per stale-label query; the memory_uuids filter already narrows it to the results.
_STALE_ANCHOR_ROW_CAP = 200

_ASOF_UUID_PREFIX = "scalar-asof:"
_EXPIRY_UUID_PREFIX = "scalar-expiry:"


def _slot_uuid_suffix(subj: Any, attr: Any, scope: Any, value_kind: Any, unit: Any) -> str:
    return f":{subj}:{attr}:{scope}:{value_kind}:{unit}"


def _asof_candidate_uuid(
    namespace: str, as_of: str, subj: Any, attr: Any, scope: Any, value_kind: Any, unit: Any,
) -> str:
    return (f"{_ASOF_UUID_PREFIX}{namespace}:{as_of}"
            f"{_slot_uuid_suffix(subj, attr, scope, value_kind, unit)}")


def _expiry_candidate_uuid(
    namespace: str, subj: Any, attr: Any, scope: Any, value_kind: Any, unit: Any,
) -> str:
    return (f"{_EXPIRY_UUID_PREFIX}{namespace}"
            f"{_slot_uuid_suffix(subj, attr, scope, value_kind, unit)}")


def _verdict_candidate_uuid(verdict: Any, candidate_uuids: set[str]) -> str | None:
    """The ranked candidate a verdict stands for: its View, or for as-of / expiry verdicts (no
    View) the synthetic ``scalar-asof:`` / ``scalar-expiry:`` candidate of the same slot."""
    if verdict.view_uuid:
        return verdict.view_uuid
    prefix = {"as_of": _ASOF_UUID_PREFIX, "expired": _EXPIRY_UUID_PREFIX}.get(verdict.kind)
    if prefix is None:
        return None
    suffix = _slot_uuid_suffix(
        verdict.subject_uuid, verdict.attribute, verdict.scope, verdict.value_kind, verdict.unit)
    return next((u for u in candidate_uuids if u.startswith(prefix) and u.endswith(suffix)), None)


def _relevance_ordered_slots(slots, best_cosine) -> list[tuple[str, str, str, str, str]]:
    """Slots ordered by best observation cosine descending, ties by slot tuple ascending.

    Clients cap how many verdicts they render, and set iteration order is hash-random, so
    the authority and history lanes iterate in this deterministic relevance order instead.
    A slot missing from best_cosine sorts last.
    """
    return sorted(
        slots,
        key=lambda s: (
            -best_cosine.get(s, float("-inf")),
            tuple(str(x or "") for x in s),
        ),
    )


def _observation_dedup_skip_ids(obs_hits: list[dict[str, Any]]) -> set[str]:
    """Assertion ids to skip so identical stated text injects one observation per slot.

    Hits are grouped by slot (subject, attribute, scope, value kind, unit) plus normalized
    stated_span (strip, collapse whitespace, casefold); per group the highest cosine wins,
    then latest valid_at, then lowest assertion_id. Grouping per slot keeps every slot's
    own observation, so a later per-slot drop (echo drop, verdict gate) cannot remove the
    only copy of a text. Occurrence rows (counted happenings) and delta rows (separate
    increments) are never deduped.
    """
    groups: dict[tuple[str, ...], list[tuple[float, float, str]]] = {}
    for hit in obs_hits:
        _op = hit.get("operation")
        if is_counting_occurrence(_op) or adjusts_value(_op) or not is_value_claim(_op):
            continue
        aid = str(hit.get("assertion_id") or "").strip()
        span = " ".join(str(hit.get("stated_span") or "").split()).casefold()
        try:
            cos = float(hit.get("cosine"))
        except (TypeError, ValueError):
            continue
        if not aid or not span or not math.isfinite(cos):
            continue
        slot = tuple(str(hit.get(k) or "") for k in ("subject_uuid", "attribute", "scope",
                                                     "value_kind", "unit"))
        groups.setdefault((*slot, span), []).append(
            (cos, _valid_at_sort_key(hit.get("valid_at")), aid))
    skip: set[str] = set()
    winners: set[str] = set()
    for members in groups.values():
        if len(members) < 2:
            winners.add(members[0][2])
            continue
        # Best first: cosine desc, valid_at desc (missing lowest), assertion_id asc.
        ranked = sorted(members, key=lambda m: m[2])
        ranked.sort(key=lambda m: (m[0], m[1]), reverse=True)
        winners.add(ranked[0][2])
        skip.update(m[2] for m in ranked[1:])
    return skip - winners


def _projection_is_recall_eligible(view: dict[str, Any]) -> bool:
    """Consume the repository's read-side eligibility decision without filtering inspection reads.

    The decision is fail-closed for production and test doubles alike: only explicit ``True`` may
    enter context. Missing, false, or malformed status is ineligible.
    """
    return view.get("recall_eligible") is True
