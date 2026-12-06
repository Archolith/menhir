"""Candidate acquisition, scoring, enrichment, and result assembly for recall."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import replace
from functools import partial
from time import perf_counter
from typing import Any, NamedTuple

from menhir.domain.assertion_operations import (
    adjusts_value,
    approximates_value,
    is_counting_occurrence,
    is_value_claim,
)
from menhir.domain.count_anchor_hint import count_anchor_hint, count_unavailable_hint
from menhir.domain.count_match import match_slot_row
from menhir.domain.models import FreshnessState, NodeScope
from menhir.domain.namespace import namespace_to_group_ids, stamped_namespace
from menhir.services.embedding_identity import comparable_model, embedder_model_name
from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.domain.self_identity import inferred_self_uuid_for_namespace
from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.self_binding import SelfBindMode, resolve_inferred_mode
from menhir.domain.recall_provenance import derive_recall_provenance
from menhir.domain.scalar_view_freshness import ObservationTime, newer_unfolded_evidence
from menhir.domain.recall import (
    MAX_EXPLICIT_RECALL_RESULTS,
    CandidateData,
    QueryPreset,
    RecallHistoryResult,
    RecallResult,
    WardenExecutionStatus,
    RetrievalScoreKind,
    ScalarAuthorityContributor,
    NewerApproximateValue,
    ScalarAuthorityVerdict,
    ScoredMemory,
    SourceMemory,
    parse_verifier_evidence,
)
from menhir.domain.oracles import OracleResult, QueryContext
from menhir.domain.retrieval_tuning import (
    RANKER_ORACLE_COMBINED,
    RANKER_ORACLE_ONLY,
    CandidateSource,
    RetrievalTuningConfig,
)
from menhir.domain.retrieval_trace_models import (
    FacetShadowTrace,
    RetrievalTrace,
    ScoringTrace,
    ViewReachability,
)
from menhir.infrastructure.graphiti_client import _circuit_open_cause
from menhir.infrastructure.openai_rate_limit import QUOTA_REASON_CODE
from menhir.services.cross_encoder_rerank import order_by_rerank
from menhir.services.ranking_explain import build_ranking_rows
from menhir.services.rerank_oracle import CrossEncoderRerankOracle, logits_of, rerank_candidate
from menhir.services.hybrid_retrieval import FusionLane, weighted_rrf_multi

from menhir.infrastructure.telemetry import record_mcp_event
from menhir.domain.utils import days_ago
from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,  # noqa: F401  (re-export pinned by test_cf60_scoring_constants_owned_by_domain)
    MIN_SIMILARITY_THRESHOLD,
)

logger = logging.getLogger(__name__)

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


from menhir.services.recall_policies import label_and_collapse_self_tiers
from menhir.services.recall_policies import (
    FILE_LINKED_BASELINE_SIMILARITY,
    PENDING_ENTITY_SIMILARITY,
    _authority_contributors,
    _build_temporal_facts,
    _filter_to_current_beliefs,
    _query_wants_history,
    _render_scalar_history_content,
    _scalar_history_evidence_days_ago,
    _scalar_history_has_occurrences,
    _scalar_history_records_change,
    _select_candidate_content,
)



def _listed_approximate(
    stale_by: tuple[str, ...], approx_by_id: dict[str, NewerApproximateValue],
) -> tuple[NewerApproximateValue, ...]:
    """Approximate rows among the ids that made a verdict advisory, by valid_at then id (#519)."""
    listed = [approx_by_id[i] for i in stale_by if i in approx_by_id]
    return tuple(sorted(listed, key=lambda a: (_valid_at_sort_key(a.valid_at), a.assertion_id)))


def _valid_at_sort_key(raw: object) -> float:
    """valid_at as epoch seconds for ordering; unparsable or missing sorts lowest."""
    from datetime import datetime, timezone
    try:
        parsed = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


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
    for members in groups.values():
        if len(members) < 2:
            continue
        # Best first: cosine desc, valid_at desc (missing lowest), assertion_id asc.
        ranked = sorted(members, key=lambda m: m[2])
        ranked.sort(key=lambda m: (m[0], m[1]), reverse=True)
        skip.update(m[2] for m in ranked[1:])
    return skip


def _projection_is_recall_eligible(view: dict[str, Any]) -> bool:
    """Consume the repository's read-side eligibility decision without filtering inspection reads.

    The decision is fail-closed for production and test doubles alike: only explicit ``True`` may
    enter context. Missing, false, or malformed status is ineligible.
    """
    return view.get("recall_eligible") is True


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


async def _build_source_memories(
    service: Any,
    query: str,
    namespace: str | None,
    tuning: RetrievalTuningConfig,
    source_memory_limit: int | None,
    *,
    include_session: bool,
    sources: tuple[str, ...] | None = None,
) -> tuple[tuple[SourceMemory, ...] | None, str | None, int]:
    """Run the additive source-memory lane; never raises.

    Returns ``(section, failure_note, elapsed_ms)``. Effective limit: ``None`` -> the tuning
    default when the deployment flag is on, else 0; ``0`` -> off for this call; ``>0`` ->
    that limit (an explicit request enables the lane for this call even when the flag is off).
    The lane is also off for ``include_session=False`` calls: the section carries
    SESSION-scoped raw episodes, and that flag means promoted knowledge only.
    Scoped by namespace only: ``session_id`` is deliberately not applied, because the lane (and
    its session spread, #386) exists to surface other sessions' episodes in the same namespace;
    the #148 own-session rule governs ranked SESSION-scope candidates, not this section.
    ``sources`` keeps only episodes with one of those ingest sources; it does not turn the
    lane on by itself.
    """
    if source_memory_limit is None:
        effective_limit = tuning.source_memory_limit if tuning.enable_source_memories else 0
    else:
        effective_limit = max(0, int(source_memory_limit))
    if effective_limit <= 0 or not include_session:
        return None, None, 0
    started = perf_counter()
    try:
        query_vector = await service.graphiti_client.embed_query(query)
        spread = tuning.source_memory_spread
        if spread:
            from menhir.domain.source_memory_spread import pool_size, session_key, spread_by_session
        rows = await asyncio.to_thread(
            service.graph_adapter.search_episode_embeddings,
            query_vector,
            limit=pool_size(effective_limit) if spread else effective_limit,
            namespace=namespace,
            **_embedding_model_kwargs(service),
            **({"sources": sources} if sources is not None else {}),
        )
        if spread:
            rows = spread_by_session(
                [row for row in rows if str(row.get("uuid") or "").strip()], effective_limit)
        session_window = max(0, int(tuning.source_memory_session_window))
        # A repeated session key means spread used at least one slot for same-session backfill.
        if (
            session_window > 0
            and spread
            and len(rows) == effective_limit
            and len({session_key(row) for row in rows}) == effective_limit
            and hasattr(service.graph_adapter, "get_session_episode_neighbors")
        ):
            top = rows[0]
            top_sid = str(top.get("session_id") or "").strip()
            top_uuid = str(top.get("uuid") or "").strip()
            if top_sid and top_uuid:
                try:
                    neighbors = await asyncio.to_thread(
                        service.graph_adapter.get_session_episode_neighbors,
                        top_sid,
                        top_uuid,
                        window=session_window,
                        namespace=namespace,
                        sources=sources,
                    )
                except GraphOperationNotImplemented:
                    raise
                except Exception as exc:
                    logger.warning("Source-memory session-window expansion skipped: %s", exc)
                    neighbors = []
                seen_uuids = {str(r.get("uuid") or "").strip() for r in rows}
                seen_texts = {
                    " ".join(str(r.get("content") or "").split()).casefold() for r in rows
                }
                for nb in neighbors:
                    nu = str(nb.get("uuid") or "").strip()
                    nt = " ".join(str(nb.get("content") or "").split()).casefold()
                    if nu and nu not in seen_uuids and (not nt or nt not in seen_texts):
                        rows.append({**nb, "_is_neighbor": True})
                        seen_uuids.add(nu)
                        if nt:
                            seen_texts.add(nt)
        section: list[SourceMemory] = []
        for row in rows:
            uuid = str(row.get("uuid") or "").strip()
            if not uuid:
                continue
            raw_content = str(row.get("content") or "")
            text = " ".join(raw_content.split())
            if row.get("_is_neighbor"):
                max_chars = max(0, min(tuning.source_memory_max_chars, tuning.source_memory_neighbor_max_chars))
            else:
                max_chars = max(0, tuning.source_memory_max_chars)
            if len(text) > max_chars:
                text = text[:max_chars] + "…"
            section.append(SourceMemory(
                uuid=uuid,
                content=text,
                reference_time=row.get("reference_time") or None,
                cosine=float(row.get("cosine") or 0.0),
                source=row.get("source") or None,
            ))
        # Rank by relevance before the chronological display sort, so consumers that must
        # cut the section (build_context's budget) keep the best matches. The sort is stable,
        # so equal cosines keep the lane's order (search order, or spread's pick order).
        by_relevance = sorted(range(len(section)), key=lambda i: -section[i].cosine)
        for rank, i in enumerate(by_relevance, start=1):
            section[i] = replace(section[i], rank=rank)
        # #1161: break equal reference_time on content, so a random uuid only orders true duplicates.
        section.sort(key=lambda sm: (sm.reference_time or "", sm.content, sm.uuid))
        return tuple(section), None, int((perf_counter() - started) * 1000)
    except Exception as exc:
        if _circuit_open_cause(exc) is not None:
            # Expected while the embed breaker refuses, and recall already carries its note.
            logger.info("Source-memory lane skipped: embedding unavailable (%s)", exc)
            return None, "Source-memory lane unavailable", int((perf_counter() - started) * 1000)
        logger.error(
            "Source-memory lane unavailable: %s: %s",
            exc.__class__.__name__,
            exc,
            exc_info=True,
        )
        return None, "Source-memory lane unavailable", int((perf_counter() - started) * 1000)


def _embedding_model_kwargs(service: Any) -> dict[str, str]:
    """``{'model': name}`` when the current embedder model resolves, else nothing (no filter)."""
    model = comparable_model(embedder_model_name(service.graphiti_client))
    return {"model": model} if model else {}


#: recall_history drill-down: full content up to this many chars, then a trailing ellipsis.
_RECALL_HISTORY_MAX_CHARS = 4000

#: recall_history empty-result note: the lane only reads embeddings, so an empty
#: result means no embedded memory matched -- not that no memory exists.
_RECALL_HISTORY_EMPTY_NOTE = (
    "No embedded memories matched. Memories are embedded when "
    "source-memory embedding is on; run scripts/backfill_episode_embeddings.py "
    "for older memories."
)


def _memory_admitted(
    service: Any,
    meta: dict[str, object],
    *,
    include_session: bool,
    session_id: str | None,
    namespace: str | None,
) -> bool:
    """Node-level recall admission, shared by ranked candidates and appended fact endpoints."""
    # Structural graph nodes (project-scan Directory/File/Project entities) carry a
    # structure_role. They exist for query_structure, never semantic recall, but leak in
    # here via BM25 token collisions (e.g. "rules" -> the .continue/rules directory node).
    # Drop them before scoring, mirroring fetch_recent_memories' structural exclusion.
    if meta.get("structure_role") is not None:
        return False
    # A raw-capture copy of a failed episode (written before #662) duplicates the episode, which
    # the source-memory lane now returns, and was never retired when the episode later succeeded.
    if meta.get("raw_capture") is True:
        return False
    scope = str(meta.get("scope") or NodeScope.SESSION)
    freshness = str(meta.get("freshness") or FreshnessState.ACTIVE)
    # CANDIDATE is the human-review tier: never recalled until approved
    # (which promotes it to PERSISTENT). This is the load-bearing guarantee
    # of staged review - candidates must not influence ranking or results.
    if scope == NodeScope.CANDIDATE:
        return False
    if freshness == FreshnessState.GONE:
        return False
    # Operator-retired memory (retire_memory) is hidden from ranked recall; Views never carry it.
    if not bool(meta.get("is_view")) and bool(meta.get("memory_retired")):
        return False
    if not service._session_scope_admitted(
        scope, meta.get("session_id"), include_session=include_session, session_id=session_id,
    ):
        return False
    # Materialized Views have a fail-closed context contract. Historical/debug inspection uses
    # direct getters and operator listings; ``include_superseded`` must not turn ordinary recall
    # into an inspection API. Missing lifecycle stamps, OPERATOR audience, retirement, or a
    # receipt/MENTIONS mismatch therefore excludes the View unconditionally. Ordinary memories
    # have ``is_view`` unset/false and pass through untouched.
    if bool(meta.get("is_view")) and (
        meta.get("view_class") != "FACT"
        or meta.get("view_audience") != "RECALL"
        or meta.get("view_current") is not True
        or bool(meta.get("retired"))
        or not bool(meta.get("view_provenance_live"))
    ):
        return False
    # scalar_history exclusion: when the feature flag is OFF, stored scalar_history
    # Entities must be excluded from generic recall — not merely omitted from the
    # dedicated lane. This makes rollback real and prevents an old View from leaking
    # through vector/entity retrieval.
    if meta.get("view_kind") == "scalar_history" and not service.scalar_history_enabled:
        return False
    # Counted scalar_state Views, and history Views listing occurrences, are hidden when
    # counting is OFF (read-side kill switch).
    if not service.counting_enabled and (
        (meta.get("view_kind") == "scalar_state" and meta.get("scalar_basis") == "counted")
        or (meta.get("view_kind") == "scalar_history" and _scalar_history_has_occurrences(meta))
    ):
        return False
    # Defense-in-depth: if namespace is explicitly set, filter candidates by namespace.
    # The candidate's metadata namespace property (or "default" if missing/None)
    # must match the target namespace.
    if namespace is not None:
        candidate_namespace = meta.get("namespace") or stamped_namespace(None)
        if candidate_namespace != stamped_namespace(namespace):
            return False
    elif (
        meta.get("view_kind") in ("scalar_state", "scalar_history")
        and (getattr(service, "scalar_view_authority_enabled", False)
             or getattr(service, "scalar_history_enabled", False))
        and (meta.get("namespace") or stamped_namespace(None)) != stamped_namespace(None)
    ):
        # #1183: with no namespace the scalar lanes answer from the default silo, so another
        # silo's scalar View would sit beside that verdict as a second, conflicting total.
        return False
    return True


def _drop_counted_occurrence_observations(
    candidate_inputs: list[dict[str, Any]],
    metadata_by_uuid: dict[str, dict[str, Any]],
    authority_layer: list[ScalarAuthorityVerdict],
    occurrence_ids: set[str],
) -> list[dict[str, Any]]:
    """Unit R: drop injected occurrence observations whose slot has a counted current verdict.

    Runs after the authority layer is built, so an occurrence whose View was skipped (no verdict)
    stays as the only carrier of that slot.
    """
    def _key(subject, attribute, scope, value_kind, unit):
        return tuple(str(x or "") for x in (subject, attribute, scope, value_kind, unit))

    counted_slots = {
        _key(v.subject_uuid, v.attribute, v.scope, v.value_kind, v.unit)
        for v in authority_layer if v.kind == "current" and v.basis == "counted"
    }
    if not counted_slots or not occurrence_ids:
        return candidate_inputs
    kept = []
    for c in candidate_inputs:
        uuid = str(c.get("uuid") or "")
        if uuid in occurrence_ids:
            m = metadata_by_uuid.get(uuid) or {}
            if _key(m.get("subject_uuid"), m.get("ss_attribute"), m.get("ss_scope"),
                    m.get("ss_value_kind"), m.get("ss_unit")) in counted_slots:
                continue
        kept.append(c)
    return kept


async def run_recall_history(
    service: Any,
    query: str,
    *,
    namespace: str | None = None,
    limit: int = 30,
) -> RecallHistoryResult:
    """recall_history drill-down: matching episode memories, strictly oldest first.

    Read-only re-use of the source-memory lane's embed + episode-embedding search.
    Unlike the lane, failures RAISE (the tool/route layers convert errors); no
    ``last_accessed`` touches, no access updates. Works whether or not
    the source-memory lane is on for the request: it only reads embeddings.
    """
    stripped = (query or "").strip()
    if not stripped:
        raise ValueError("recall_history requires a non-empty query")
    effective_limit = max(1, min(50, int(limit)))
    try:
        query_vector = await service.graphiti_client.embed_query(stripped)
    except Exception as exc:
        note = embed_refusal_note(
            service.graphiti_client, exc, "recall_history needs embeddings, so nothing was searched"
        )
        if note is None:
            raise
        return RecallHistoryResult(query=stripped, memories=(), note=note)
    rows = await asyncio.to_thread(
        service.graph_adapter.search_episode_embeddings,
        query_vector,
        limit=effective_limit,
        namespace=namespace,
        # History is a historical surface: retired memories stay, labelled.
        include_retired=True,
        **_embedding_model_kwargs(service),
    )
    memories: list[SourceMemory] = []
    for row in rows:
        uuid = str(row.get("uuid") or "").strip()
        if not uuid:
            continue
        raw_content = str(row.get("content") or "")
        text = " ".join(raw_content.split())
        if len(text) > _RECALL_HISTORY_MAX_CHARS:
            text = text[:_RECALL_HISTORY_MAX_CHARS] + "…"
        memories.append(SourceMemory(
            uuid=uuid,
            content=text,
            reference_time=row.get("reference_time") or None,
            cosine=float(row.get("cosine") or 0.0),
            source=row.get("source") or None,
            retired=bool(row.get("memory_retired")),
        ))
    memories.sort(key=lambda sm: (sm.reference_time or "", sm.content, sm.uuid))  # #1161
    return RecallHistoryResult(
        query=stripped,
        memories=tuple(memories),
        note=_RECALL_HISTORY_EMPTY_NOTE if not memories else None,
    )


async def run_recall(service: Any, query: str, **kwargs: Any) -> RecallResult:
    """Recall entry point (parameters: ``_run_recall``). Cancels any lane task still running
    when recall raises or is cancelled, so no embed/Neo4j work outlives the call."""
    owned: list[asyncio.Task[Any]] = []
    try:
        # #577: the credential scrub runs on every return path and ignores tuning flags.
        from menhir.domain.recall_secret_guard import scrub_recall_result

        return scrub_recall_result(await _run_recall(service, query, owned_tasks=owned, **kwargs))
    finally:
        for task in owned:
            if not task.done():
                task.cancel()


def _count_unavailable_note(service: Any, query: str, namespace: str | None, authority_layer: Any) -> str | None:
    """The #1110 note for a count question that recall answers with mentions and no total.

    Only where a total could have come back: counting and the authority layer on. A current or
    as-of verdict, stated or counted, is an answer."""
    applies = (
        getattr(service, "counting_enabled", False)
        and getattr(service, "scalar_view_authority_enabled", False)
        and not any(getattr(v, "kind", None) in ("current", "as_of") for v in (authority_layer or ()))
    )
    return count_unavailable_hint(query, has_counted_total=not applies)


async def _run_recall(
    service: Any,
    query: str,
    *,
    preset: QueryPreset = QueryPreset.KNOWLEDGE,
    limit: int = 10,
    limit_is_explicit: bool = False,
    candidate_k: int = 50,
    context_node_ids: list[str] | None = None,
    include_session: bool = False,
    session_id: str | None = None,
    include_superseded: bool = False,
    wait_for_pending: bool = False,
    pending_wait_timeout_s: float = 3.0,
    file_context: str | None = None,
    file_context_project: str | None = None,
    namespace: str | None = None,
    include_invalidated: bool = False,
    tuning: RetrievalTuningConfig | None = None,
    include_warden_status: bool = False,
    trace: bool = False,
    update_access: bool = True,
    source_memory_limit: int | None = None,
    counted_verdict_limit: int | None = None,
    source_memory_sources: tuple[str, ...] | None = None,
    owned_tasks: list[asyncio.Task[Any]],
) -> RecallResult:
    # update_access=False makes recall a pure read: no last_accessed touches, no
    # edge-weight reinforcement, no rehydration scheduling. For measurement probes
    # (view-entropy) that must not reinforce the very nodes they measure.
    _t_total = perf_counter()
    _t_phases: dict[str, int] = {}
    tuning = tuning or RetrievalTuningConfig()
    limit_note = None
    if limit_is_explicit and limit > MAX_EXPLICIT_RECALL_RESULTS:
        limit_note = f"Requested {limit} results. Recall allows up to {MAX_EXPLICIT_RECALL_RESULTS}."
        limit = MAX_EXPLICIT_RECALL_RESULTS
    configured_guards = tuple(name for name, enabled in (
        ("scope", tuning.enable_warden_gate), ("oracle_admission", tuning.enable_warden_gate),
        ("contradiction", tuning.enable_contradiction_interrupt),
    ) if enabled)
    warden_status = WardenExecutionStatus(
        configured_guards=configured_guards, master_enabled=tuning.enable_warden_gate,
        state="not_run" if configured_guards else "disabled",
    )
    authority_layer: list[ScalarAuthorityVerdict] = []

    # --- Pending episode wait ---
    visible_pending_rows: list[dict[str, object]] = []
    pending_entity_uuids: list[str] = []
    if wait_for_pending:
        _t = perf_counter()
        try:
            visible_pending_rows, pending_entity_uuids = (
                await service._wait_for_pending_episodes(
                    query, limit, pending_wait_timeout_s, namespace=namespace,
                    include_session=include_session, session_id=session_id,
                )
            )
        except _PROGRAMMING_ERRORS:
            raise
        except Exception:
            logger.exception(
                "Pending-episode wait failed query=%r; continuing with normal recall",
                query[:60],
            )
        _t_phases["pending_wait"] = int((perf_counter() - _t) * 1000)

    # --- Phase 1: candidate generation (vector) ---
    # source_map records each candidate's origin so the scoring floor can be
    # source-aware. A single fused vector+BM25 search whose hits are all
    # attributed VECTOR.
    _t = perf_counter()
    group_ids = namespace_to_group_ids(namespace)
    source_map: dict[str, CandidateSource] = {}
    contributing_source_map: dict[str, frozenset[CandidateSource]] = {}
    score_kind_map: dict[str, RetrievalScoreKind] = {}
    rank_shadow: dict[str, dict[str, int]] = {}
    rank_shadow_warning: str | None = None
    search_error: str | None = None
    facet_active_trace: FacetShadowTrace | None = None
    facet_active_warning: str | None = None
    try:
        search_results = await service.graphiti_client.search_scored(
            query, num_results=candidate_k, group_ids=group_ids
        )
        source_map = {uuid: CandidateSource.VECTOR for uuid, _, _ in search_results}
        contributing_source_map = {
            uuid: frozenset({CandidateSource.VECTOR})
            for uuid, _, _ in search_results
        }
        score_kind_map = {
            uuid: RetrievalScoreKind.GRAPHITI_RRF for uuid, _, _ in search_results
        }
        if trace:
            try:
                ranked = await service.graphiti_client.search_ranked_by_method(
                    query,
                    methods=["bm25", "cosine_similarity"],
                    num_results=candidate_k,
                    group_ids=group_ids,
                )
                for method, rows in ranked.items():
                    rank_key = "bm25_rank" if method == "bm25" else "cosine_rank"
                    for rank, (uuid, _name) in enumerate(rows, start=1):
                        rank_shadow.setdefault(uuid, {})[rank_key] = rank
            except Exception as exc:
                rank_shadow_warning = (
                    f"rank_method_shadow_unavailable:{exc.__class__.__name__}"
                )
                logger.error(
                    "Rank-method shadow unavailable: %s: %s",
                    exc.__class__.__name__,
                    exc,
                    exc_info=True,
                )
    except Exception as exc:
        search_error = f"graphiti_search_unavailable:{exc.__class__.__name__}"
        logger.error(
            "Graphiti search unavailable (degraded mode); query=%r preset=%s namespace=%r "
            "falling back to empty results: %s: %s",
            query,
            preset.value,
            namespace,
            exc.__class__.__name__,
            exc,
            exc_info=True,
        )
        search_results = []
        source_map = {}
        contributing_source_map = {}
        score_kind_map = {}

    # Experimental active FACET lane. FACET can only rank candidates already
    # retrieved into the bounded pool; it never expands graph scope. Fuse its
    # convergence order with the existing best-first order so downstream scoring
    # and oracle ranking receive a real facet-influenced similarity signal.
    if tuning.enable_facet_candidates and search_results:
        try:
            facet_active_trace = await service._run_facet_pass(
                query,
                namespace,
                [uuid for uuid, _name, _score in search_results],
                query_project=file_context_project,
                active=True,
            )
            facet_name_map = {uuid: name for uuid, name, _score in search_results}
            facet_hits = [
                (row.candidate_id, facet_name_map[row.candidate_id])
                for row in facet_active_trace.rows
                if row.candidate_id in facet_name_map
            ]
            for rank, (uuid, _name) in enumerate(facet_hits, start=1):
                rank_shadow.setdefault(uuid, {})["facet_rank"] = rank
            if facet_hits and tuning.facet_weight > 0.0:
                previous_sources = dict(source_map)
                previous_contributors = dict(contributing_source_map)
                fused = weighted_rrf_multi(
                    [
                        FusionLane(
                            CandidateSource.VECTOR,
                            [(uuid, name) for uuid, name, _score in search_results],
                        ),
                        FusionLane(
                            CandidateSource.FACET,
                            facet_hits,
                            weight=tuning.facet_weight,
                        ),
                    ],
                    limit=candidate_k,
                )
                search_results = [(row.uuid, row.name, row.similarity) for row in fused]
                # FACET changes ranking but does not grant a new floor exemption;
                # retain the original admission source and add FACET as provenance.
                source_map = {
                    row.uuid: previous_sources.get(row.uuid, row.source)
                    for row in fused
                }
                contributing_source_map = {
                    row.uuid: frozenset(
                        set(previous_contributors.get(row.uuid, frozenset()))
                        | set(row.contributing_sources)
                    )
                    for row in fused
                }
                score_kind_map = {
                    row.uuid: RetrievalScoreKind.WEIGHTED_RRF_NORMALIZED
                    for row in fused
                }
                facet_active_warning = "facet: active_rank_fusion"
            elif not facet_hits:
                facet_active_warning = "active facet found no overlaps; base ranking retained."
            else:
                facet_active_warning = "active facet weight is zero; base ranking retained."
        except Exception as exc:
            facet_active_warning = f"active facet unavailable:{exc.__class__.__name__}"
            logger.error(
                "Active FACET lane unavailable; retaining base ranking: %s: %s",
                exc.__class__.__name__,
                exc,
                exc_info=True,
            )
    _t_phases["vector_search"] = int((perf_counter() - _t) * 1000)

    # menhir #171: start the source-memory lane now so its episode search overlaps the
    # metadata and adjacency phases instead of adding to them. Its query embedding is a cache
    # hit (Graphiti's vector search just embedded the same text). Awaited below where it was
    # awaited before, so results, notes and return paths are unchanged. The helper never raises
    # and is read-only. If recall raises before awaiting it, ``run_recall`` cancels it.
    source_memory_task = asyncio.create_task(_build_source_memories(
        service, query, namespace, tuning, source_memory_limit,
        include_session=include_session, sources=source_memory_sources,
    ))
    owned_tasks.append(source_memory_task)

    # Independent sources below must run even when semantic search is empty or failed.
    # Pending-only fallback is assembled after those sources have had a chance to contribute.
    if not search_results and pending_entity_uuids:
        search_results = [(uuid, uuid, PENDING_ENTITY_SIMILARITY) for uuid in pending_entity_uuids]

    candidate_uuids = list(dict.fromkeys(pending_entity_uuids + [uuid for uuid, _, _ in search_results]))
    similarity_map = {uuid: score for uuid, _, score in search_results}
    for uuid in pending_entity_uuids:
        similarity_map[uuid] = max(similarity_map.get(uuid, 0.0), PENDING_ENTITY_SIMILARITY)
        # Pending entities are injected by provenance; their PENDING source
        # overrides any search attribution and exempts them from the floor.
        source_map[uuid] = CandidateSource.PENDING
        contributing_source_map[uuid] = frozenset({CandidateSource.PENDING})
        score_kind_map[uuid] = RetrievalScoreKind.SOURCE_PRIOR

    # --- File context: inject file-linked semantic candidates ---
    if file_context:
        _t = perf_counter()
        try:
            file_linked_uuids = await service._resolve_file_context(file_context, file_context_project)
        except Exception:
            logger.exception(
                "File context resolution failed path=%r project=%r; continuing without linked candidates",
                file_context,
                file_context_project,
            )
            file_linked_uuids = []
        _t_phases["file_context"] = int((perf_counter() - _t) * 1000)
        if file_linked_uuids:
            logger.debug(
                "File context resolved %d semantic UUIDs from path=%r project=%s",
                len(file_linked_uuids), file_context, file_context_project,
            )
            candidate_uuids = list(dict.fromkeys(candidate_uuids + file_linked_uuids))
            for uuid in file_linked_uuids:
                if uuid not in similarity_map:
                    similarity_map[uuid] = FILE_LINKED_BASELINE_SIMILARITY
                    # Only attribute FILE_LINKED when this uuid is a pure
                    # file-context injection (not already a search/pending
                    # hit), matching the similarity-prior condition above.
                    source_map[uuid] = CandidateSource.FILE_LINKED
                    contributing_source_map[uuid] = frozenset({CandidateSource.FILE_LINKED})
                    score_kind_map[uuid] = RetrievalScoreKind.SOURCE_PRIOR

    # --- Metadata fetch + filter (before adjacency, so hidden nodes don't affect ranking) ---
    _t = perf_counter()
    metadata_rows = (
        await asyncio.to_thread(service.graph_adapter.fetch_candidate_metadata, candidate_uuids)
        if candidate_uuids else []
    )
    metadata_by_uuid: dict[str, dict[str, object]] = {}
    for row in metadata_rows:
        uuid = str(row.get("uuid") or "").strip()
        if not uuid:
            logger.error(
                "Recall skipped malformed metadata row with no uuid; keys=%s",
                sorted(str(key) for key in row),
            )
            continue
        metadata_by_uuid[uuid] = row

    warden_status.missing_candidate_metadata = sum(u not in metadata_by_uuid for u in candidate_uuids)
    candidate_inputs: list[dict[str, object]] = []
    for uuid in candidate_uuids:
        meta = metadata_by_uuid.get(uuid)
        if meta is None:
            continue
        if not _memory_admitted(
            service, meta, include_session=include_session, session_id=session_id,
            namespace=namespace,
        ):
            continue
        scope = str(meta.get("scope") or NodeScope.SESSION)
        freshness = str(meta.get("freshness") or FreshnessState.ACTIVE)
        is_superseded_view = bool(meta.get("is_view")) and meta.get("view_current") is not True
        try:
            edge_count = int(meta.get("edge_count") or 0)
            similarity = float(similarity_map.get(uuid, 0.0))
            if not math.isfinite(similarity):
                raise ValueError("candidate similarity is not finite")
            candidate_inputs.append(
                {
                    "uuid": uuid,
                    "name": str(meta.get("name") or uuid),
                    "content": _select_candidate_content(meta, preset=preset),
                    "scope": scope,
                    "memory_type": str(meta.get("type") or "SEMANTIC"),
                    "similarity": similarity,
                    "last_accessed_days_ago": days_ago(meta.get("last_accessed")),
                    "edge_count": edge_count,
                    "freshness": freshness,
                    "has_conflict": bool(meta.get("conflict_group_id")),
                    "conflict_status": meta.get("conflict_status") or None,
                    "source": source_map.get(uuid, CandidateSource.VECTOR),
                    "contributing_sources": contributing_source_map.get(uuid, frozenset()),
                    "retrieval_score_kind": score_kind_map.get(
                        uuid, RetrievalScoreKind.GRAPHITI_RRF
                    ),
                    "bm25_rank": rank_shadow.get(uuid, {}).get("bm25_rank"),
                    "cosine_rank": rank_shadow.get(uuid, {}).get("cosine_rank"),
                    "content_rank": rank_shadow.get(uuid, {}).get("content_rank"),
                    "content_cosine": None,
                    "is_superseded_view": is_superseded_view,
                    "view_kind": meta.get("view_kind"),
                    "status": meta.get("status"),
                    "artifact_status": meta.get("artifact_status"),
                    "superseded_by": meta.get("superseded_by"),
                    "needs_review": meta.get("needs_review") is True,
                    "review_reason": meta.get("review_reason"),
                    "review_flagged_at": meta.get("review_flagged_at"),
                    "verifier_evidence": parse_verifier_evidence(meta.get("verifier_evidence")),
                }
            )
        except Exception as exc:
            logger.error(
                "Recall skipped malformed candidate metadata uuid=%r keys=%s: %s: %s",
                uuid,
                sorted(str(key) for key in meta),
                exc.__class__.__name__,
                exc,
                exc_info=True,
            )
    _t_phases["metadata_fetch"] = int((perf_counter() - _t) * 1000)

    # Pre-initialize: populated by the observation lane if it runs; read by the scalar_history
    # advisory lane below regardless of whether authority injection is enabled.
    _obs_slots_for_history: set[tuple[str, str, str, str, str]] = set()
    # Best observation cosine per slot: the history lane's relevance score (#243).
    _obs_slot_best_cosine: dict[tuple[str, str, str, str, str], float] = {}
    # Counted authority only (unit R): counted Views and their occurrences stay out of the ranked
    # list. _occurrence_obs_ids are the injected occurrence observations, dropped below when their
    # slot gets a counted verdict.
    _counted_authority_only = bool(
        getattr(service, "counting_recall_authority_only", True)
        and getattr(service, "counting_enabled", False))
    _occurrence_obs_ids: set[str] = set()
    observation_lane_note: str | None = None
    history_lane_note: str | None = None

    # --- Observation candidates (Phase 4a.2, flag-gated): inject :TypedAssertion observations ---
    # The recall pipeline is otherwise :Entity-only (fetch_candidate_metadata matches (n:Entity)),
    # so a typed-scalar observation ("I own 20 rare coins") is never a candidate. Search the
    # observation lane whenever either scalar feature needs query-dependent slots. Only
    # scalar_view_authority_enabled adds observations to candidate_inputs and performs the current-
    # value authority work below; history-only mode uses the same hits as a neutral discovery seam.
    # Injected HERE (before the empty-candidate early-return below) so observations can surface even
    # when NO :Entity candidate matched -- the exact "the fact lives only on the assertion log" case.
    # Only MATERIALIZABLE observations surface (the lane query filters superseded/binding_pending).
    # Flag-OFF -> no search, byte-identical recall. Failures never break recall.
    # No namespace reads the default silo here (#1183): lane reads pass stamped_namespace(None),
    # the key the scalar and counting lanes write namespace-less evidence under.
    if service.scalar_view_authority_enabled or service.scalar_history_enabled:
        _t = perf_counter()
        # Phase 4b instrumentation: the additive authority path emits its own recall_audit events
        # (the legacy suppression path's events cover only suppression). One `authority_annotation`
        # event per injected slot records whether it LEADS or stays ADVISORY and the basis
        # (tier vs user-FOUNDS) -- so a MEASURE run can compute the wrongful-authority rate (a
        # `leads` with no user foundation) and confirm the lane fired. No-op when the toggle is off.
        from menhir.infrastructure.audit_trail import RECALL as _authority_audit
        if service.scalar_view_authority_enabled:
            _authority_audit.begin()
        # #923: the lane commits in two atomic stages, observations then authority. A failure
        # part-way restores the snapshot taken before the failing stage, so the caller never gets a
        # partial authority set (dicts are copied: a View that won search is upgraded in place).
        _lane_snapshot = _LaneSnapshot.take(candidate_inputs, metadata_by_uuid, authority_layer)
        _obs_stage_done = False
        try:
            obs_vec = await service.graphiti_client.embed_query(query)
            obs_hits = await asyncio.to_thread(
                service.graph_adapter.search_assertion_embeddings,
                obs_vec, limit=10, namespaces=[stamped_namespace(namespace)],
            )
            # Counting off: occurrence rows never enter recall. An operation the table does not know
            # is neither a value nor a counted happening, so it never enters recall either.
            # Approximate rows never enter the ranked list or the fold; they feed only the freshness
            # gate and the newer-approximate listing (#519), so they are taken before the filter.
            _approx_hits = [h for h in obs_hits if approximates_value(h.get("operation"))]
            obs_hits = [
                h for h in obs_hits
                if is_value_claim(h.get("operation"))
                or (service.counting_enabled and is_counting_occurrence(h.get("operation")))
            ]
            existing_uuids = (
                {str(c["uuid"]) for c in candidate_inputs}
                if service.scalar_view_authority_enabled else set()
            )
            obs_added = 0
            _obs_recall_mode = tuning.scalar_observation_recall
            _obs_recall_min_sim = float(tuning.scalar_verdict_min_similarity or 0.0)
            obs_slots: set[tuple[str, str, str, str, str]] = set()
            _obs_times: list[ObservationTime] = []  # freshness gate input, every hit with a slot
            # G17 (4a.3): subject_uuid -> subject_display of each surfaced observation, used to
            # resolve the QUERY's subject INDEPENDENTLY of the injection's provenance row (a named
            # third party the query mentions is rescued by matching its display in the query text).
            obs_subject_displays: dict[str, str] = {}
            obs_dedup_skip: set[str] = (
                _observation_dedup_skip_ids(obs_hits) if tuning.enable_observation_dedup else set()
            )
            _occurrence_slots_injected: set[tuple[str, str, str, str, str]] = set()
            _count_match = bool(service.counting_enabled) and bool(
                getattr(service.graph_adapter, "counting_match_enabled", True))
            _approx_by_id: dict[str, NewerApproximateValue] = {}
            for hit in _approx_hits:
                _a_id = str(hit.get("assertion_id") or "").strip()
                _a_subj = str(hit.get("subject_uuid") or "")
                _a_attr = str(hit.get("attribute") or "")
                _a_kind = str(hit.get("value_kind") or "")
                if not (_a_id and _a_subj and _a_attr and _a_kind):
                    continue
                _obs_times.append(ObservationTime(
                    assertion_id=_a_id,
                    slot=(_a_subj, _a_attr, str(hit.get("scope") or ""), _a_kind,
                          str(hit.get("unit") or "")),
                    operation=str(hit.get("operation") or ""), valid_at=hit.get("valid_at")))
                _approx_by_id[_a_id] = NewerApproximateValue(
                    assertion_id=_a_id, value=hit.get("value"),
                    quote=str(hit.get("stated_span") or "").strip(), valid_at=hit.get("valid_at"))
            for hit in obs_hits:
                try:
                    aid = str(hit.get("assertion_id") or "").strip()
                    span = str(hit.get("stated_span") or "").strip()
                    cos = hit.get("cosine")
                    if not aid or not span or cos is None or not math.isfinite(float(cos)):
                        continue
                    _subj = str(hit.get("subject_uuid") or "")
                    _attr = str(hit.get("attribute") or "")
                    _scope = str(hit.get("scope") or "")
                    _shaped = _count_match and is_counting_occurrence(hit.get("operation"))
                    if _shaped:
                        _m = match_slot_row(hit)
                        _attr = str(_m.get("attribute") or "")
                        _scope = str(_m.get("scope") or "")
                    _value_kind = str(hit.get("value_kind") or "")
                    _unit = str(hit.get("unit") or "")
                    if _subj and _attr and _value_kind:
                        _slot = (_subj, _attr, _scope, _value_kind, _unit)
                        obs_slots.add(_slot)
                        _obs_slot_best_cosine[_slot] = max(
                            float(cos), _obs_slot_best_cosine.get(_slot, float("-inf")))
                        _obs_times.append(ObservationTime(
                            assertion_id=aid, slot=_slot, operation=str(hit.get("operation") or ""),
                            valid_at=hit.get("valid_at")))
                    # History-only mode deliberately collects the matched slot but does not inject
                    # the raw observation or run scalar-state authority/suppression work.
                    if not service.scalar_view_authority_enabled:
                        continue
                    if aid in obs_dedup_skip:
                        continue
                    if aid in existing_uuids:
                        continue
                    # Observation recall mode (#168): the slot is already collected above for the
                    # authority and history lanes; only the raw quote is kept out of the ranked
                    # list, where it displaced memories. The subject display still feeds G17.
                    if _obs_recall_mode == "off" or (
                        _obs_recall_mode == "gated" and float(cos) < _obs_recall_min_sim
                    ):
                        if _subj:
                            obs_subject_displays[_subj] = str(hit.get("subject_display") or "")
                        continue
                    if (_counted_authority_only and is_counting_occurrence(hit.get("operation"))
                            and _subj and _attr and _value_kind):
                        # At most one occurrence per slot; hits arrive best cosine first.
                        _occ_slot = (_subj, _attr, _scope, _value_kind, _unit)
                        if _occ_slot in _occurrence_slots_injected:
                            continue
                        _occurrence_slots_injected.add(_occ_slot)
                        _occurrence_obs_ids.add(aid)
                    existing_uuids.add(aid)
                    candidate_inputs.append({
                        "uuid": aid, "name": span, "content": span,
                        "scope": str(NodeScope.PERSISTENT), "memory_type": "OBSERVATION",
                        "similarity": float(cos), "last_accessed_days_ago": 0.0, "edge_count": 0,
                        "freshness": str(FreshnessState.ACTIVE), "has_conflict": False,
                        "conflict_status": None, "source": CandidateSource.OBSERVATION,
                        "contributing_sources": frozenset({CandidateSource.OBSERVATION}),
                        # Raw cosine in [0, 1], like scalar-history; not RRF (#572).
                        "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                        "bm25_rank": None, "cosine_rank": None, "content_rank": None,
                        "content_cosine": None, "is_superseded_view": False, "view_kind": None,
                    })
                    # Seed metadata so any oracle/provenance reader (and Phase 4a.4's slot-keyed
                    # View-authority lookup) can resolve the observation's slot + subject.
                    metadata_by_uuid[aid] = {
                        "name": span, "content": span, "namespace": hit.get("namespace"),
                        "valid_at": hit.get("valid_at"),
                        "ss_attribute": _attr if _shaped else hit.get("attribute"),
                        "ss_scope": _scope if _shaped else hit.get("scope"),
                        "ss_value_kind": hit.get("value_kind"), "ss_unit": hit.get("unit"),
                        "subject_uuid": hit.get("subject_uuid"),
                    }
                    if _subj:
                        obs_subject_displays[_subj] = str(hit.get("subject_display") or "")
                    obs_added += 1
                except Exception as exc:
                    logger.error(
                        "Recall skipped malformed observation hit id=%r: %s: %s",
                        hit.get("assertion_id"), exc.__class__.__name__, exc, exc_info=True,
                    )
            logger.debug("observation injection query=%r added=%d (k=10)", query[:60], obs_added)
            _obs_slots_for_history = obs_slots  # share with scalar_history lane below
            _lane_snapshot = _LaneSnapshot.take(candidate_inputs, metadata_by_uuid, authority_layer)
            _obs_stage_done = True

            # Phase 4a.4: for each SURFACED slot, DETERMINISTICALLY inject the current scalar_state
            # View by slot-keyed lookup (NOT embedding rank), so the authoritative CURRENT value
            # surfaces even when its View did not win ranking -- the G5 stale-value fix (the "how
            # many coins now" query returns 37, not the stale 20 the observation embedding matched).
            # A slot with no current View (abstained/expired -> current unknown by design) injects
            # nothing. Floor-exempt SCALAR_AUTHORITY source so the cosine floor never drops it.
            #
            # Phase 4b FOUNDATION GATE (G10/7.G): an injected View is always visible (additive), but
            # it is marked the CURRENT AUTHORITY (leads the answer) ONLY when its effective tier
            # rests on a SOURCE FOUNDATION (not `agent`-only probabilistic extraction, which
            # memory-governance.md forbids from self-authorizing). The effective tier is read from
            # the FOLD SSOT (current_authority) at as_of=now (G16 -- not the stamped snapshot; G19 --
            # not folding future in), cached per subject. Absent a foundation the View is injected as
            # ADVISORY (is_scalar_authority=False): the current value is still surfaced, just never
            # falsely presented as verified authority.
            from datetime import datetime, timezone
            from menhir.domain.scalar_view_authority import FOUNDATION_TIERS, QueryIntent
            from menhir.domain.scalar_view_suppression import authority_query_intent
            _now = datetime.now(timezone.utc)
            _authority_by_subject: dict[str, dict[tuple[str, str, str, str], str]] = {}
            # G13: an EXPIRED slot has NO current View by design; for a current-state (or bare) query
            # the recall must surface the EXPIRY VERDICT (last-known + date + current-UNKNOWN) so the
            # old observations never read as current. Historical/as-of intents (PREVIOUS_VALUE/
            # COMPARISON) are slice-B territory and are NOT expiry-verdicted here.
            _intent = authority_query_intent(query)
            # G13 slice B: an explicit "as of <date>" (COMPARISON) query leads with the deterministic
            # AS-OF FOLD at that date (absolutes + deltas folded up to <t>), NOT the current View and
            # NOT a raw observation ordering. History cues without a date (PREVIOUS_VALUE) carry no
            # resolvable timestamp, so they fall through to ordinary ranking (slice A already keeps the
            # expiry verdict off a history query). Only an explicit date is folded here.
            from menhir.domain.temporal_intent import classify_temporal_intent
            _as_of_str = classify_temporal_intent(query).as_of
            _as_of_dt = None
            if _intent == QueryIntent.COMPARISON and _as_of_str:
                try:
                    _as_of_dt = datetime.strptime(_as_of_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                except ValueError:
                    _as_of_dt = None
            _asof_states_by_subject: dict[str, dict[tuple[str, str, str, str], Any]] = {}

            def _asof_state_for(subject_uuid: str, slot: tuple[str, str, str, str]):
                if subject_uuid not in _asof_states_by_subject:
                    try:
                        svc = service.graph_adapter.scalar_state_service()
                        res = svc.fold_entity(
                            subject_uuid, namespace=stamped_namespace(namespace), as_of=_as_of_dt)
                        _asof_states_by_subject[subject_uuid] = {
                            (s.attribute, s.scope, s.value_kind, s.unit): s for s in res.states}
                    except Exception:
                        logger.exception("as-of fold failed subject=%r", subject_uuid)
                        _asof_states_by_subject[subject_uuid] = {}
                return _asof_states_by_subject[subject_uuid].get(slot)

            _expiries_by_subject: dict[str, dict[tuple[str, str, str, str], Any]] = {}

            def _expiry_for(subject_uuid: str, slot: tuple[str, str, str, str]):
                if subject_uuid not in _expiries_by_subject:
                    try:
                        svc = service.graph_adapter.scalar_state_service()
                        _expiries_by_subject[subject_uuid] = svc.current_expiries(
                            subject_uuid, namespace=stamped_namespace(namespace), as_of=_now)
                    except Exception:
                        logger.exception(
                            "expiry read failed subject=%r; no verdict", subject_uuid)
                        _expiries_by_subject[subject_uuid] = {}
                return _expiries_by_subject[subject_uuid].get(slot)

            # G17 (4a.3): resolve the QUERY's subject INDEPENDENTLY of the injection provenance row,
            # so a View about subject B is never injected as authority for a query about subject A
            # (the cross-subject leak; Gate 2 was tautological because query/View/fact subjects all
            # came from one row). Two deterministic, I/O-free signals: (1) a first-person query
            # resolves the namespace's canonical self subject -- whose uuid is DETERMINISTIC,
            # uuid5("menhir-self:<ns>") (episode_lifecycle.ensure_self_entity), so no DB read; (2) a
            # named third party the query MENTIONS is rescued by matching a surfaced observation's
            # subject_display as a whole word in the query ("my dad's cars" -> the `dad` View is
            # allowed). When the query subject cannot be resolved (no first-person, no named match)
            # the set is empty and the gate is OPEN (today's behavior -- do not over-restrict).
            import re as _re
            from menhir.services.typed_scalar_perception import SELF_TOKENS
            _qlow = query.lower()
            _first_person = bool(_re.search(r"\b(i|me|my|mine|myself|we|us|our)\b", _qlow))
            query_subjects: set[str] = set()
            if _first_person:
                # the canonical self subject, via the identity SSOT: deterministic and I/O-free,
                # matching what perception binds self-subject assertions to -- no DB read.
                query_subjects.add(self_uuid_for_namespace(namespace))
                if _inferred_self_on(service):
                    # View gate only; event-history authority below stays anchored-only.
                    query_subjects.add(inferred_self_uuid_for_namespace(namespace))
            for _s_uuid, _s_disp in obs_subject_displays.items():
                _disp = (_s_disp or "").strip().lower()
                if not _disp:
                    continue
                if _first_person and _disp in SELF_TOKENS:
                    query_subjects.add(_s_uuid)                     # a self observation (display)
                elif _re.search(rf"\b{_re.escape(_disp)}\b", _qlow):
                    query_subjects.add(_s_uuid)                     # a named third party in the query

            def _effective_tier(subject_uuid: str, slot: tuple[str, str, str, str]) -> str | None:
                if subject_uuid not in _authority_by_subject:
                    try:
                        svc = service.graph_adapter.scalar_state_service()
                        _authority_by_subject[subject_uuid] = svc.current_authority(
                            subject_uuid, namespace=stamped_namespace(namespace), as_of=_now)
                    except Exception:
                        logger.exception(
                            "foundation-gate authority read failed subject=%r; advisory", subject_uuid)
                        _authority_by_subject[subject_uuid] = {}
                return _authority_by_subject[subject_uuid].get(slot)

            async def _assertion_contributor_payload(
                assertion_ids: list[str], relations: dict[str, str]
            ) -> dict[str, Any]:
                try:
                    return await asyncio.to_thread(
                        service.graph_adapter.fetch_assertion_contributors,
                        assertion_ids=assertion_ids, relations=relations, limit=8)
                except Exception:
                    logger.exception("structured assertion provenance unavailable; returning head only")
                    return {"contributors": [], "total": len(assertion_ids), "next_offset": None}

            async def _view_contributor_payload(view_uuid: str) -> dict[str, Any]:
                try:
                    return await asyncio.to_thread(
                        service.graph_adapter.fetch_scalar_authority_contributors,
                        view_uuid=view_uuid, limit=8, offset=0,
                        namespace=stamped_namespace(namespace))
                except Exception:
                    logger.exception("structured View provenance unavailable; returning head only")
                    return {"contributors": [], "total": 0, "next_offset": None}

            from menhir.domain.stale_lead import DEMOTABLE_VALUE_KINDS, related_attributes
            _stale_check = bool(getattr(service, "stale_lead_demotion", True))

            async def _newer_related(
                subject_uuid: str, attribute: str, value_kind: str, after: Any,
                before: str | None = None,
            ) -> list[str] | None:
                """Attributes of newer related count assertions that make a lead stale.

                [] = the lead stands. None = the read failed; the caller keeps the lead advisory,
                like every other authority read failure here. Required because a later statement
                can land in another slot (bike_purchase_count) and never update the lead
                (owned_bike_count); test_stale_lead_demotion covers it."""
                if not _stale_check or value_kind not in DEMOTABLE_VALUE_KINDS or not after:
                    return []
                # Both self tiers are the same human whenever recall reads both (the subject gate
                # above admits either); a newer count on the other tier is newer evidence too.
                subjects = [subject_uuid]
                _selves = (self_uuid_for_namespace(namespace),
                           inferred_self_uuid_for_namespace(namespace))
                if _inferred_self_on(service) and subject_uuid in _selves:
                    subjects = sorted(set(_selves))
                try:
                    rows = await asyncio.to_thread(
                        service.graph_adapter.newer_subject_assertions,
                        subject_uuids=subjects, value_kind=value_kind, after=str(after),
                        before=before, namespace=stamped_namespace(namespace),
                        limit=_STALE_LEAD_ATTR_LIMIT)
                except Exception:
                    logger.exception(
                        "stale-lead read failed slot=%r; advisory", (subject_uuid, attribute))
                    return None
                if len(rows) >= _STALE_LEAD_ATTR_LIMIT:
                    logger.warning(
                        "stale-lead read hit its attribute limit slot=%r; advisory",
                        (subject_uuid, attribute))
                    return None
                return sorted({str(r.get("attribute") or "") for r in rows
                               if related_attributes(attribute, str(r.get("attribute") or ""))})

            auth_added = 0
            _counted_verdicts_emitted = 0
            _verdict_min_sim = float(tuning.scalar_verdict_min_similarity or 0.0)
            _authority_slots = obs_slots if service.scalar_view_authority_enabled else set()
            for (subj, attr, scp, vk, un) in _relevance_ordered_slots(
                    _authority_slots, _obs_slot_best_cosine):
                if not subj or not attr or not vk:
                    continue
                # G17 subject safety: skip the authority injection for a subject the query is NOT
                # about (when the query subject could be resolved). The observation candidate itself
                # already surfaced additively; only the View-as-authority is subject-gated.
                if query_subjects and subj not in query_subjects:
                    logger.debug(
                        "scalar-authority injection skipped cross-subject subj=%r (query subjects=%r)",
                        subj, query_subjects)
                    continue
                # Relevance gate (MENHIR_PERSONAL_MEMORY_SCALAR_VERDICT_MIN_SIMILARITY, 0 = off): the
                # lane takes the 10 nearest assertions with no floor, so in a small namespace an
                # unrelated count (a gym visit for a clothing question) becomes a verdict. Scale is
                # Neo4j vector.similarity.cosine, (1+cos)/2: 0.5 means orthogonal.
                _best = _obs_slot_best_cosine.get((subj, attr, scp, vk, un), float("-inf"))
                if _verdict_min_sim > 0 and _best < _verdict_min_sim:
                    logger.debug(
                        "scalar-authority injection skipped low similarity slot=%r cosine=%.3f",
                        (subj, attr), _best)
                    continue
                if _intent == QueryIntent.COMPARISON and _as_of_dt is None:
                    # The as-of date matched _AS_OF_RE (so intent is COMPARISON) but did not resolve
                    # to a real calendar date -- e.g. "as of 2026-02-30". Injecting nothing is the
                    # only safe answer: falling through would hand back the CURRENT View, which is
                    # never the answer to "as of <date>", and the expiry verdict below is
                    # current-state-only so it would not correct it either.
                    continue
                if _intent == QueryIntent.COMPARISON and _as_of_dt is not None:
                    # G13 slice B: lead with the AS-OF folded value at <date>; the current View is not
                    # the answer to "as of <date>". Founds-gated like the current authority.
                    st = _asof_state_for(subj, (attr, scp, vk, un))
                    if st is not None:
                        auuid = _asof_candidate_uuid(
                            stamped_namespace(namespace), _as_of_str, subj, attr, scp, vk, un)
                        if auuid not in existing_uuids:
                            existing_uuids.add(auuid)
                            a_founded = False
                            try:
                                a_founded = await asyncio.to_thread(
                                    service.graph_adapter.assertions_have_user_foundation,
                                    assertion_ids=list(st.contributor_ids),
                                    namespace=stamped_namespace(namespace))
                            except Exception:
                                logger.exception(
                                    "as-of foundation read failed slot=%r; advisory", (subj, attr))
                            a_stale_by: list[str] | None = []
                            if a_founded:
                                # Same fold bound as the as-of value: newer evidence up to <date>.
                                a_stale_by = await _newer_related(
                                    subj, attr, vk, st.valid_at, before=_as_of_dt.isoformat())
                            a_leads = a_founded and a_stale_by == []
                            aname = (f"{st.subject_display or 'user'}'s {attr} as of {_as_of_str} = "
                                     f"{st.value}.")
                            candidate_inputs.append({
                                "uuid": auuid, "name": aname, "content": aname,
                                "scope": str(NodeScope.PERSISTENT), "memory_type": "SCALAR_STATE",
                                "similarity": 1.0, "last_accessed_days_ago": 0.0, "edge_count": 0,
                                "freshness": str(FreshnessState.ACTIVE), "has_conflict": False,
                                "conflict_status": None,
                                "source": CandidateSource.SCALAR_AUTHORITY,
                                "contributing_sources": frozenset({CandidateSource.SCALAR_AUTHORITY}),
                                "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                                "bm25_rank": None, "cosine_rank": None, "content_rank": None,
                                "content_cosine": None, "is_superseded_view": False,
                                "view_kind": "scalar_state",
                                "is_scalar_authority": a_leads,
                            })
                            metadata_by_uuid[auuid] = {
                                "name": aname, "content": aname,
                                "namespace": stamped_namespace(namespace),
                                "view_kind": "scalar_state", "view_current": True,
                                "scalar_asof": _as_of_str, "as_of_value": st.value,
                                "valid_at": st.valid_at, "has_foundation": a_founded,
                            }
                            relations = {st.anchor_id: "CURRENT_ANCHOR"}
                            relations.update({i: "CONTRIBUTED_TO"
                                              for i in st.contributed_delta_ids})
                            relations.update({i: "SUPERSEDED_ANCHOR"
                                              for i in st.superseded_anchor_ids})
                            contributor_payload = await _assertion_contributor_payload(
                                [
                                    st.anchor_id, *st.contributed_delta_ids,
                                    *st.superseded_anchor_ids,
                                ],
                                relations,
                            )
                            authority_layer.append(ScalarAuthorityVerdict(
                                kind="as_of", status="leads" if a_leads else "advisory",
                                subject_uuid=subj, attribute=attr, scope=scp,
                                value_kind=vk, unit=un, value=st.value,
                                valid_at=st.valid_at, view_uuid=None,
                                has_foundation=a_founded,
                                contributors=_authority_contributors(contributor_payload),
                                contributors_total=int(contributor_payload.get("total", 0)),
                                contributors_truncated=(
                                    contributor_payload.get("next_offset") is not None),
                                next_offset=contributor_payload.get("next_offset"),
                            ))
                            _authority_audit.audit(
                                "authority_annotation", "leads" if a_leads else "advisory",
                                namespace=stamped_namespace(namespace), subject_uuid=subj,
                                slot=[attr, scp, vk, un],
                                details={"kind": "as_of", "as_of": _as_of_str,
                                         "value": str(st.value), "user_foundation": a_founded,
                                         "related_stale_by": a_stale_by})
                            auth_added += 1
                    continue
                view = await asyncio.to_thread(
                    service.graph_adapter.fetch_current_scalar_view_for_slot,
                    subject_uuid=subj, attribute=attr, scope=scp, value_kind=vk, unit=un,
                    namespace=stamped_namespace(namespace),
                )
                if not view:
                    # G13: no current View. If the slot EXPIRED (value ended, no replacement) and the
                    # query is current-state / bare, inject the EXPIRY VERDICT so the old observations
                    # are never read as current. It LEADS only on a user foundation (the "used to own"
                    # was user-declared, via the expiry contributors' FOUNDS); else advisory.
                    if _intent in (QueryIntent.CURRENT_STATE, QueryIntent.AMBIGUOUS):
                        exp = _expiry_for(subj, (attr, scp, vk, un))
                        if exp is not None:
                            euuid = _expiry_candidate_uuid(
                                stamped_namespace(namespace), subj, attr, scp, vk, un)
                            if euuid not in existing_uuids:
                                existing_uuids.add(euuid)
                                e_founded = False
                                try:
                                    e_founded = await asyncio.to_thread(
                                        service.graph_adapter.assertions_have_user_foundation,
                                        assertion_ids=list(exp.contributor_ids),
                                        namespace=stamped_namespace(namespace))
                                except Exception:
                                    logger.exception(
                                        "expiry foundation read failed slot=%r; advisory",
                                        (subj, attr))
                                expiry_stale_by: tuple[str, ...] = ()
                                if e_founded and tuning.scalar_view_freshness_gate:
                                    expiry_stale_by = newer_unfolded_evidence(
                                        (subj, attr, scp, vk, un), exp.valid_at, _obs_times)
                                # Same slot (freshness gate) and related slot (stale-lead check).
                                e_related_by: list[str] | None = []
                                if e_founded and not expiry_stale_by:
                                    e_related_by = await _newer_related(subj, attr, vk, exp.valid_at)
                                e_leads = bool(e_founded) and not expiry_stale_by and e_related_by == []
                                ename = (
                                    f"{exp.subject_display or 'user'}'s {attr}: EXPIRED. last known "
                                    f"{exp.expired_value} as of {exp.valid_at}; current {attr} UNKNOWN.")
                                candidate_inputs.append({
                                    "uuid": euuid, "name": ename, "content": ename,
                                    "scope": str(NodeScope.PERSISTENT), "memory_type": "SCALAR_STATE",
                                    "similarity": 1.0, "last_accessed_days_ago": 0.0, "edge_count": 0,
                                    "freshness": str(FreshnessState.ACTIVE), "has_conflict": False,
                                    "conflict_status": None,
                                    "source": CandidateSource.SCALAR_AUTHORITY,
                                    "contributing_sources": frozenset({CandidateSource.SCALAR_AUTHORITY}),
                                    "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                                    "bm25_rank": None, "cosine_rank": None, "content_rank": None,
                                    "content_cosine": None, "is_superseded_view": False,
                                    "view_kind": "scalar_state",
                                    "is_scalar_authority": e_leads,
                                })
                                metadata_by_uuid[euuid] = {
                                    "name": ename, "content": ename,
                                    "namespace": stamped_namespace(namespace),
                                    "view_kind": "scalar_state", "view_current": True,
                                    "scalar_expiry": True, "expired_value": exp.expired_value,
                                    "valid_at": exp.valid_at, "has_foundation": e_founded,
                                }
                                contributor_payload = await _assertion_contributor_payload(
                                    list(exp.contributor_ids),
                                    {i: "EXPIRY_INPUT" for i in exp.contributor_ids},
                                )
                                authority_layer.append(ScalarAuthorityVerdict(
                                    kind="expired",
                                    status="leads" if e_leads else "advisory",
                                    subject_uuid=subj, attribute=attr, scope=scp,
                                    value_kind=vk, unit=un, value=exp.expired_value,
                                    valid_at=exp.valid_at, view_uuid=None,
                                    has_foundation=e_founded,
                                    contributors=_authority_contributors(contributor_payload),
                                    contributors_total=int(contributor_payload.get("total", 0)),
                                    contributors_truncated=(
                                        contributor_payload.get("next_offset") is not None),
                                    next_offset=contributor_payload.get("next_offset"),
                                    newer_approximate=_listed_approximate(
                                        expiry_stale_by, _approx_by_id),
                                ))
                                _authority_audit.audit(
                                    "authority_annotation", "leads" if e_leads else "advisory",
                                    namespace=stamped_namespace(namespace), subject_uuid=subj,
                                    slot=[attr, scp, vk, un],
                                    details={"kind": "expiry", "expired_value": str(exp.expired_value),
                                             "valid_at": exp.valid_at, "user_foundation": e_founded,
                                             "stale_by": list(expiry_stale_by),
                                             "related_stale_by": e_related_by})
                                auth_added += 1
                    continue
                if not _projection_is_recall_eligible(view):
                    continue
                if view.get("scalar_basis") == "counted" and not service.counting_enabled:
                    continue
                vuuid = str(view.get("uuid") or "").strip()
                if not vuuid:
                    continue
                # The client renders only N counted verdicts; a verdict past N would drop its
                # slot's occurrence evidence and show nothing, so skip it and keep the evidence.
                if (
                    _counted_authority_only
                    and view.get("scalar_basis") == "counted"
                    and counted_verdict_limit is not None
                    and _counted_verdicts_emitted >= counted_verdict_limit
                ):
                    candidate_inputs[:] = [
                        c for c in candidate_inputs if str(c.get("uuid") or "") != vuuid]
                    logger.debug(
                        "counted verdict past client limit=%d; slot kept as evidence view=%r",
                        counted_verdict_limit, vuuid)
                    continue
                view_already_ranked = vuuid in existing_uuids
                if not view_already_ranked:
                    existing_uuids.add(vuuid)
                vname = str(view.get("name") or f"{attr}: {view.get('value')}")
                tier = await asyncio.to_thread(_effective_tier, subj, (attr, scp, vk, un))
                # G14 slice 3 (10.G basis gate): the View leads on a SOURCE FOUNDATION, from EITHER
                # a trusted non-perception write path (effective tier not `agent`) OR -- the bridge
                # payoff -- the head's CURRENT_ANCHOR tracing to a declarant='user' :TurnEvidence
                # admission (FOUNDS edge). So an `agent`-tier extraction of an ADMITTED user statement
                # now leads in a Turn-capturing box, while `agent` extraction with no user admission
                # (Episodic fixtures) stays advisory. Additive: never weakens the 4b tier basis.
                tier_foundation = bool(tier) and tier in FOUNDATION_TIERS
                user_foundation = False
                if not tier_foundation:
                    try:
                        user_foundation = await asyncio.to_thread(
                            service.graph_adapter.scalar_view_has_user_foundation,
                            view_uuid=vuuid, namespace=stamped_namespace(namespace))
                    except Exception:
                        logger.exception(
                            "foundation-gate FOUNDS read failed view=%r; advisory", vuuid)
                has_foundation = tier_foundation or user_foundation
                view_counted = view.get("scalar_basis") == "counted"
                # Wording flag: a counted View is a lower bound and never leads (F10).
                count_wording = view_counted and bool(
                    getattr(service, "counting_wording_enabled", True))
                # A history question ("did I have before") is not answered by the current value, so
                # the current View is shown but never leads it (#170).
                view_leads = (
                    has_foundation and not count_wording
                    and _intent != QueryIntent.PREVIOUS_VALUE
                )
                # Freshness gate: a newer same-slot occurrence (unfolded) keeps the View advisory.
                # Not for counted Views: those are built from occurrences.
                view_stale_by: tuple[str, ...] = ()
                if view_leads and not view_counted and tuning.scalar_view_freshness_gate:
                    view_stale_by = newer_unfolded_evidence(
                        (subj, attr, scp, vk, un), view.get("valid_at"), _obs_times)
                    view_leads = not view_stale_by
                # Stale-lead check: a newer count in a related slot keeps the View advisory too.
                view_related_by: list[str] | None = []
                if view_leads:
                    view_related_by = await _newer_related(subj, attr, vk, view.get("valid_at"))
                    view_leads = view_related_by == []
                authority_candidate = {
                    "uuid": vuuid, "name": vname, "content": vname,
                    "scope": str(NodeScope.PERSISTENT), "memory_type": "SCALAR_STATE",
                    "similarity": 1.0, "last_accessed_days_ago": 0.0, "edge_count": 0,
                    "freshness": str(FreshnessState.ACTIVE), "has_conflict": False,
                    "conflict_status": None, "source": CandidateSource.SCALAR_AUTHORITY,
                    "contributing_sources": frozenset({CandidateSource.SCALAR_AUTHORITY}),
                    "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                    "bm25_rank": None, "cosine_rank": None, "content_rank": None,
                    "content_cosine": None, "is_superseded_view": False,
                    "view_kind": "scalar_state",
                    # Phase 4b: lead ONLY on a foundation; else injected but advisory.
                    "is_scalar_authority": view_leads,
                }
                if view_counted and _counted_authority_only:
                    # Unit R: the counted View is stated by its verdict only, never ranked.
                    if view_already_ranked:
                        candidate_inputs[:] = [
                            c for c in candidate_inputs if str(c.get("uuid") or "") != vuuid]
                elif view_already_ranked:
                    # A View can win ordinary vector search before the deterministic slot lookup.
                    # Do not let UUID dedup skip its authority annotation (the wake_time e2e case):
                    # upgrade that same candidate in place and still emit the structured verdict.
                    for existing in candidate_inputs:
                        if str(existing.get("uuid") or "") == vuuid:
                            existing.update(authority_candidate)
                            break
                else:
                    candidate_inputs.append(authority_candidate)
                metadata_by_uuid[vuuid] = {
                    "name": vname, "content": vname, "namespace": view.get("namespace"),
                    "view_kind": "scalar_state", "view_current": True,
                    "ss_value": view.get("value"), "valid_at": view.get("valid_at"),
                    "effective_tier": tier, "has_foundation": has_foundation,
                    "tier_foundation": tier_foundation, "user_foundation": user_foundation,
                }
                contributor_payload = await _view_contributor_payload(vuuid)
                _verdict_contributors = _authority_contributors(contributor_payload)
                _verdict_total = int(contributor_payload.get("total", 0))
                _verdict_truncated = (contributor_payload.get("next_offset") is not None)
                _verdict_next_offset = contributor_payload.get("next_offset")
                authority_layer.append(ScalarAuthorityVerdict(
                    kind="current", status="leads" if view_leads else "advisory",
                    subject_uuid=subj, attribute=attr, scope=scp, value_kind=vk, unit=un,
                    value=view.get("value"), valid_at=view.get("valid_at"), view_uuid=vuuid,
                    has_foundation=has_foundation,
                    contributors=_verdict_contributors,
                    contributors_total=_verdict_total,
                    contributors_truncated=_verdict_truncated,
                    next_offset=_verdict_next_offset,
                    basis=view.get("scalar_basis") or None,
                    lower_bound=count_wording,
                    count_uncertain=view.get("count_uncertain"),
                    count_actions=view.get("count_actions"),
                    count_items=view.get("count_items"),
                    newer_approximate=_listed_approximate(view_stale_by, _approx_by_id),
                ))
                if _counted_authority_only and view.get("scalar_basis") == "counted":
                    _counted_verdicts_emitted += 1
                _authority_audit.audit(
                    "authority_annotation", "leads" if view_leads else "advisory",
                    namespace=stamped_namespace(namespace), subject_uuid=subj,
                    slot=[attr, scp, vk, un],
                    details={"kind": "current", "value": str(view.get("value")),
                             "effective_tier": tier, "tier_foundation": tier_foundation,
                             "user_foundation": user_foundation,
                             "stale_by": list(view_stale_by),
                             "related_stale_by": view_related_by})
                auth_added += 1
            logger.debug("scalar-authority injection query=%r added=%d", query[:60], auth_added)
            # Lane summary: how many observations surfaced and how many authority annotations fired,
            # under which intent -- the top-line the MEASURE run reads to confirm the lane ran.
            if service.scalar_view_authority_enabled:
                _authority_audit.audit(
                    "observation_lane", "surfaced", namespace=stamped_namespace(namespace),
                    details={"observations_added": obs_added,
                             "authority_annotations": auth_added,
                             "intent": _intent.value, "query": query[:120]})
        except Exception as exc:
            _lane_snapshot.restore(candidate_inputs, metadata_by_uuid, authority_layer)
            if not _obs_stage_done:
                _obs_slots_for_history = set()
                _obs_slot_best_cosine.clear()
                _occurrence_obs_ids.clear()
            if _circuit_open_cause(exc) is not None:
                # #642: expected while the embed breaker refuses; recall already carries its note.
                logger.info("observation injection skipped: embedding unavailable (%s)", exc)
            else:
                logger.exception(
                    "observation injection failed query=%r; leaving recall unchanged", query[:60]
                )
                observation_lane_note = (
                    "Scalar authority lane failed; current-value verdicts were omitted."
                    if _obs_stage_done else
                    "Scalar observation lane failed; observation and authority results were omitted.")
                if service.scalar_view_authority_enabled:
                    _authority_audit.audit(
                        "observation_lane", "rolled_back", namespace=stamped_namespace(namespace),
                        details={"error": exc.__class__.__name__, "query": query[:120],
                                 "stage": "authority" if _obs_stage_done else "observation"})
        _t_phases["observation_lane"] = int((perf_counter() - _t) * 1000)

    # --- Scalar history advisory lane (flag-gated) ---
    # When scalar_history_enabled, surface scalar_history Views as advisory context for
    # slots discovered by the observation lane above. This is the Slice 3 recall contract:
    # - activate for history/change/comparison questions;
    # - activate as bounded support when a current-state query has no anchored scalar state;
    # - remain below an authoritative scalar_state head when both exist;
    # - label delta-only slots "advisory history — not an absolute current total";
    # - include contributor IDs for provenance inspection.
    # Must NOT: pass the current-anchor foundation check, enter the scalar authority layer,
    # suppress raw memories, convert latest delta to absolute, add delta entries,
    # use recorded/ingest time as the displayed event time.
    # Failures never break recall. Flag-OFF -> the generic exclusion above already prevents
    # scalar_history Views from leaking through vector/entity retrieval.
    #
    if service.scalar_history_enabled and _obs_slots_for_history:
        _t = perf_counter()
        # #923: atomic like the observation lane; a failure on any slot drops every addition.
        _history_snapshot = _LaneSnapshot.take(candidate_inputs, metadata_by_uuid, authority_layer)
        try:
            from menhir.domain.scalar_view_authority import QueryIntent
            from menhir.domain.scalar_view_suppression import authority_query_intent
            _sh_intent = authority_query_intent(query)
            _sh_wants_history = (
                _query_wants_history(query)
                or _sh_intent in (QueryIntent.COMPARISON, QueryIntent.PREVIOUS_VALUE)
            )
            _sh_existing = {str(c["uuid"]) for c in candidate_inputs}
            _sh_added = 0
            _sh_min_sim = float(tuning.scalar_verdict_min_similarity or 0.0)
            for (subj, attr, scp, vk, un) in _relevance_ordered_slots(
                    _obs_slots_for_history, _obs_slot_best_cosine):
                if not subj or not attr or not vk:
                    continue
                # Same relevance gate as the authority loop: a history verdict is a verdict too.
                if _sh_min_sim > 0 and _obs_slot_best_cosine.get(
                        (subj, attr, scp, vk, un), float("-inf")) < _sh_min_sim:
                    continue
                # Read gate: history/comparison → unless the slot's View is counted; current-state
                # → only when no scalar_state View exists (bounded support for unanchored slots).
                _state_view = await asyncio.to_thread(
                    service.graph_adapter.fetch_current_scalar_view_for_slot,
                    subject_uuid=subj, attribute=attr, scope=scp,
                    value_kind=vk, unit=un,
                    namespace=stamped_namespace(namespace),
                )
                if (
                    _state_view
                    and _projection_is_recall_eligible(_state_view)
                    and not (
                        _state_view.get("scalar_basis") == "counted"
                        and not service.counting_enabled
                    )
                    # A counted slot is stated by its counted verdict; its history would repeat it.
                    and (not _sh_wants_history or _state_view.get("scalar_basis") == "counted")
                ):
                    continue  # scalar_state leads; history stays off
                hv = await asyncio.to_thread(
                    service.graph_adapter.fetch_scalar_history,
                    subject_uuid=subj, attribute=attr, scope=scp,
                    value_kind=vk, unit=un,
                    namespace=stamped_namespace(namespace),
                )
                if not hv or not _projection_is_recall_eligible(hv):
                    continue
                if not service.counting_enabled and _scalar_history_has_occurrences(hv):
                    continue  # built with counting on; stale until the flag sweep rebuilds it
                if not _scalar_history_records_change(hv):
                    continue  # one restated value is not history (#243)
                huuid = str(hv.get("uuid") or "").strip()
                if not huuid or huuid in _sh_existing:
                    continue
                _sh_existing.add(huuid)
                hcontent = _render_scalar_history_content(hv)
                hname = (
                    f"advisory history: {attr} ({scp})"
                    if scp else f"advisory history: {attr}"
                )
                candidate_inputs.append({
                    "uuid": huuid, "name": hname, "content": hcontent,
                    "scope": str(NodeScope.PERSISTENT),
                    "memory_type": "SCALAR_HISTORY",
                    # The slot's best observation cosine, so an off-topic slot ranks (or floors)
                    # as weakly as its match; a fixed prior outranked relevant facts (#243).
                    "similarity": _obs_slot_best_cosine.get(
                        (subj, attr, scp, vk, un), 0.0),
                    "last_accessed_days_ago": _scalar_history_evidence_days_ago(hv),
                    "edge_count": 0,
                    "freshness": str(FreshnessState.ACTIVE),
                    "has_conflict": False, "conflict_status": None,
                    "source": CandidateSource.OBSERVATION,
                    "contributing_sources": frozenset({CandidateSource.OBSERVATION}),
                    "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                    "bm25_rank": None, "cosine_rank": None, "content_rank": None,
                    "content_cosine": None, "is_superseded_view": False,
                    "view_kind": "scalar_history",
                    "is_scalar_authority": False,  # NEVER authority
                })
                metadata_by_uuid[huuid] = {
                    "name": hname, "content": hcontent,
                    "namespace": stamped_namespace(namespace),
                    "view_kind": "scalar_history", "view_current": True,
                    "entry_count": int(hv.get("entry_count") or 0),
                    "payload_entry_count": int(
                        hv.get("payload_entry_count")
                        if hv.get("payload_entry_count") is not None
                        else len(hv.get("entries") or [])
                    ),
                    "omitted_entry_count": int(hv.get("omitted_entry_count") or 0),
                }
                authority_layer.append(ScalarAuthorityVerdict(
                    kind="history", status="advisory",
                    subject_uuid=subj, attribute=attr, scope=scp,
                    value_kind=vk, unit=un,
                    value=None, valid_at=hv.get("last_valid_at"),
                    view_uuid=huuid, has_foundation=False,
                    contributors=tuple(
                        ScalarAuthorityContributor(
                            assertion_id=str(e.get("assertion_id") or ""),
                            relation="HISTORY_ENTRY",
                            operation=str(e.get("operation") or ""),
                            value=e.get("value"),
                            stated_span=str(e.get("stated_span") or ""),
                            valid_at=str(e.get("valid_at") or ""),
                            evidence_tier=str(e.get("evidence_tier") or ""),
                            episode_uuid=str(e.get("episode_uuid") or ""),
                        )
                        for e in (hv.get("entries") or [])
                    ),
                    contributors_total=int(hv.get("entry_count") or 0),
                    contributors_truncated=bool(int(hv.get("omitted_entry_count") or 0) > 0),
                    next_offset=(
                        int(hv.get("payload_entry_count") or len(hv.get("entries") or []))
                        if int(hv.get("omitted_entry_count") or 0) > 0 else None
                    ),
                ))
                _sh_added += 1
            logger.debug(
                "scalar-history advisory lane query=%r added=%d", query[:60], _sh_added)
        except Exception as exc:
            _history_snapshot.restore(candidate_inputs, metadata_by_uuid, authority_layer)
            logger.exception(
                "scalar-history advisory lane failed query=%r; leaving recall unchanged",
                query[:60],
            )
            if _circuit_open_cause(exc) is None:  # #642: the breaker note already says it
                history_lane_note = "Scalar history lane failed; history verdicts were omitted."
        _t_phases["scalar_history_lane"] = int((perf_counter() - _t) * 1000)

    # --- Counted authority only (unit R, flag-gated): a counted slot's occurrences leave recall ---
    if _counted_authority_only and authority_layer:
        try:
            candidate_inputs = _drop_counted_occurrence_observations(
                candidate_inputs, metadata_by_uuid, authority_layer, _occurrence_obs_ids)
        except Exception:
            logger.exception(
                "counted-occurrence drop failed query=%r; leaving recall unchanged", query[:60])

    # --- Step 7: current-state View authority suppression (follows the scalar lane) ---
    # When enabled (default on whenever the scalar state lane is enabled; #568), a current
    # scalar_state View may suppress an older PROVENANCE-LINKED graph fact for an explicit
    # current-state query, only if all six authority gates pass. Failures never break recall
    # (logged, recall proceeds unchanged).
    if service.scalar_view_authority_enabled and candidate_inputs:
        _t = perf_counter()
        try:
            # No namespace suppresses against the default silo, where its verdicts came from (#1183).
            suppressed = service._plan_view_authority_suppression(
                query, stamped_namespace(namespace), candidate_inputs)
            if suppressed:
                candidate_inputs = [
                    c for c in candidate_inputs if str(c["uuid"]) not in suppressed
                ]
        except Exception:
            logger.exception(
                "View-authority suppression failed query=%r; leaving recall unchanged", query[:60]
            )
        _t_phases["view_authority"] = int((perf_counter() - _t) * 1000)

    # --- Adjacency ---
    _t = perf_counter()
    eligible_uuids = [str(c["uuid"]) for c in candidate_inputs]
    adjacency_notes: list[str] = []
    adjacency_map, edge_index = (
        await service._compute_adjacency(
            eligible_uuids, context_node_ids, namespace, degradation_notes=adjacency_notes)
        if eligible_uuids else ({}, {})
    )
    _t_phases["adjacency"] = int((perf_counter() - _t) * 1000)

    candidates: list[CandidateData] = []
    for c in candidate_inputs:
        try:
            candidates.append(CandidateData(
                uuid=str(c["uuid"]),
                name=str(c["name"]),
                content=c["content"],
                scope=str(c["scope"]),
                memory_type=str(c["memory_type"]),
                similarity=float(c["similarity"]),
                last_accessed_days_ago=float(c["last_accessed_days_ago"]),
                edge_count=int(c["edge_count"]),
                adjacency_score=adjacency_map.get(str(c["uuid"]), 0.0),
                freshness=str(c["freshness"]),
                has_conflict=bool(c.get("has_conflict")),
                conflict_status=c.get("conflict_status") or None,
                source=c.get("source") or CandidateSource.VECTOR,  # type: ignore[arg-type]
                is_superseded_view=bool(c.get("is_superseded_view")),
                view_kind=c.get("view_kind") or None,
                status=c.get("status"),
                artifact_status=c.get("artifact_status"),
                superseded_by=c.get("superseded_by"),
                needs_review=c.get("needs_review") is True,
                review_reason=c.get("review_reason"),
                review_flagged_at=c.get("review_flagged_at"),
                verifier_evidence=c.get("verifier_evidence") or (),
                retrieval_score=float(c["similarity"]),
                retrieval_score_kind=c.get("retrieval_score_kind")
                or RetrievalScoreKind.GRAPHITI_RRF,  # type: ignore[arg-type]
                bm25_rank=c.get("bm25_rank"),  # type: ignore[arg-type]
                cosine_rank=c.get("cosine_rank"),  # type: ignore[arg-type]
                contributing_sources=c.get("contributing_sources") or frozenset(),  # type: ignore[arg-type]
                content_rank=c.get("content_rank"),  # type: ignore[arg-type]
                content_cosine=c.get("content_cosine"),  # type: ignore[arg-type]
                is_scalar_authority=bool(c.get("is_scalar_authority")),
            ))
        except Exception as exc:
            logger.error(
                "Recall skipped invalid candidate uuid=%r: %s: %s",
                c.get("uuid"),
                exc.__class__.__name__,
                exc,
                exc_info=True,
            )

    # --- Source-memory lane (additive; default OFF) ---
    # AMA-Bench supersession A/B: the namespace's most similar episode memories (across sessions) by embedding
    # similarity, each with its time, NEXT TO the ranked results (never fused) fixed 41
    # answers and broke 19 (sign test p=0.006); "latest X" stale answers fell 9 -> 3.
    # Runs on EVERY return path (including the no-candidate fallbacks) so the section
    # is available even when semantic search found nothing. `results` and
    # `candidates_evaluated` are identical with the lane on or off; a lane failure
    # degrades to a note append, never to a failed recall.
    source_memories, source_memory_note, source_memory_ms = await source_memory_task
    if source_memory_ms:
        _t_phases["source_memories"] = source_memory_ms
    # Read after every lane ran so refusals during this recall are reflected.
    breaker_note = embed_breaker_note(service.graphiti_client)
    shared_note = " | ".join(n for n in (
        limit_note, breaker_note, source_memory_note, observation_lane_note, history_lane_note,
        *adjacency_notes,
    ) if n) or None

    if not candidates:
        if visible_pending_rows:
            pending_note = (
                "Recall search backend failed; pending results may be incomplete."
                if search_error
                else None
            )
            if shared_note:
                pending_note = (
                    f"{pending_note} | {shared_note}"
                    if pending_note
                    else shared_note
                )
            pending_results = service._pending_fallback_results(
                visible_pending_rows, preset, limit, include_session=include_session, session_id=session_id,
            )
            warden_status.unchecked_pending = len(pending_results)
            return RecallResult(
                warden_status=warden_status if include_warden_status else None,
                warden_notice=warden_status.notice(),
                query=query,
                preset=preset.value,
                results=pending_results,
                candidates_evaluated=0,
                nodes_touched=0,
                note=pending_note,
                search_error=search_error,
                authority_layer=tuple(authority_layer) or None,
                source_memories=source_memories,
                query_hint=_count_unavailable_note(service, query, namespace, authority_layer),
            )
        empty_note = (
            "Recall search backend failed; this is not a confirmed zero-match result."
            if search_error
            else None
        )
        if shared_note:
            empty_note = (
                f"{empty_note} | {shared_note}"
                if empty_note
                else shared_note
            )
        return RecallResult(
            warden_status=warden_status if include_warden_status else None,
            warden_notice=warden_status.notice(),
            query=query,
            preset=preset.value,
            results=[],
            candidates_evaluated=0,
            nodes_touched=0,
            note=empty_note,
            search_error=search_error,
            authority_layer=tuple(authority_layer) or None,
            source_memories=source_memories,
            query_hint=_count_unavailable_note(service, query, namespace, authority_layer),
        )

    # --- Frontier provenance: derive evidence_kinds + project for the oracle/warden path ---
    # Only when a frontier portion will read it (active gate/ranking, oracle_combined, or shadow),
    # so the old path issues no extra query. Merged into metadata_by_uuid so both
    # _apply_frontier and the shadow see it.
    will_rerank = (
        tuning.ranking_strategy != RANKER_ORACLE_ONLY
        and tuning.enable_cross_encoder_rerank
        and bool(candidates)
        and bool(getattr(service, "rerank_model_dir", ""))
    )
    frontier_active = (
        tuning.enable_oracle_ranking
        or tuning.enable_warden_gate
        or (tuning.ranking_strategy == RANKER_ORACLE_COMBINED and will_rerank)
        or (trace and tuning.enable_assertion_shadow)
    )
    # Oracle ranking is not a Warden: with no guard configured, running the frontier must not
    # change the Warden receipt (state, counts, gaps). Only configured guards get a receipt.
    guard_status = warden_status if warden_status.configured_guards else None
    if frontier_active and candidate_inputs:
        _t = perf_counter()
        await service._attach_frontier_metadata(eligible_uuids, metadata_by_uuid, warden_status=guard_status)
        _t_phases["frontier_metadata"] = int((perf_counter() - _t) * 1000)
        # Propagate :WorkArtifact-projected lifecycle fields (#579) onto CandidateData so
        # ScoredMemory -> memory_lifecycle_note sees them in recall_memories / context / REST.
        candidates = [
            replace(
                c,
                artifact_status=c.artifact_status or (metadata_by_uuid.get(c.uuid) or {}).get("artifact_status"),
                superseded_by=c.superseded_by or (metadata_by_uuid.get(c.uuid) or {}).get("superseded_by"),
            )
            for c in candidates
        ]

    _fc_norm = (
        await service._normalize_file_context_path(file_context, file_context_project) if file_context else ""
    )
    query_files: tuple[str, ...] = (_fc_norm,) if _fc_norm else ()

    # --- Cross-encoder rerank oracle (default on): replaces the RRF floor when it runs ---
    # Called once here: whether it succeeded decides the floor bypass and the result cap below,
    # and oracle_combined hands the same results to the combiner (no second inference).
    rerank: dict[str, float] | None = None
    rerank_results: dict[str, OracleResult] | None = None
    rerank_note: str | None = None
    # No model dir configured: the rerank is inert (default on, opt-in by configuring a model).
    if will_rerank:
        _t = perf_counter()
        rerank_oracle = CrossEncoderRerankOracle(
            model_dir=getattr(service, "rerank_model_dir", ""),
            device=getattr(service, "rerank_device", "auto"),
            top_n=tuning.rerank_top_n,
        )
        rerank_results, rerank_note = await rerank_oracle.score_batch(
            QueryContext(text=query),
            [
                rerank_candidate(
                    c.uuid, getattr(c, "name", None),
                    (metadata_by_uuid.get(c.uuid) or {}).get("summary"), getattr(c, "content", None),
                )
                for c in _lane_injected_first(candidates, tuning.rerank_top_n)
            ],
        )
        if rerank_results is not None:
            rerank = logits_of(rerank_results)
        _t_phases["rerank"] = int((perf_counter() - _t) * 1000)
    # The strategy that actually ordered this recall: without rerank logits every strategy
    # runs as oracle_only (floor + residual blend), as it did before strategies existed.
    effective_strategy = tuning.ranking_strategy if rerank is not None else RANKER_ORACLE_ONLY

    # --- Phase 2: score + rank ---
    _t = perf_counter()
    scoring_trace = ScoringTrace() if trace else None
    if rerank is not None:
        # The reranked head skips the rank floor and takes cross-encoder order; candidates past
        # rerank_top_n keep the floor and follow the head.
        tail_kept = {
            m.uuid for m in service.scoring_service.score_candidates(
                [c for c in candidates if c.uuid not in rerank], preset,
                min_similarity=MIN_SIMILARITY_THRESHOLD,
            )
        }
        scored = order_by_rerank(
            [
                m for m in service.scoring_service.score_candidates(
                    candidates, preset, min_similarity=float("-inf"), trace=scoring_trace
                )
                if m.uuid in rerank or m.uuid in tail_kept
            ],
            rerank,
        )
    else:
        scored = service.scoring_service.score_candidates(
            candidates, preset, min_similarity=MIN_SIMILARITY_THRESHOLD, trace=scoring_trace
        )
    _t_phases["scoring"] = int((perf_counter() - _t) * 1000)

    # --- Frontier portions (active): reorder by combiner / gate by wardens ---
    # Applied to the survivors BEFORE the limit slice so it shapes which make the cut.
    # Oracle ranking is on by default (#172); with every portion off this block is skipped.
    frontier_note: str | None = None
    combined = effective_strategy == RANKER_ORACLE_COMBINED
    ranking_explain: dict[str, Any] | None = {} if trace else None
    if scored and (tuning.enable_oracle_ranking or tuning.enable_warden_gate or combined):
        _t = perf_counter()
        # reranker_only: the reranked order is final; wardens gate it, the oracle blend does not
        # reorder it. oracle_combined: the combiner orders it (no residual blend); wardens gate.
        frontier_tuning = replace(tuning, enable_oracle_ranking=False) if rerank is not None else tuning
        frontier_kwargs: dict[str, Any] = {}
        if combined:
            frontier_kwargs["rerank_results"] = rerank_results
        if ranking_explain is not None:
            frontier_kwargs["explain"] = ranking_explain
        scored, frontier_note = await service._apply_frontier(
            query, namespace, scored, metadata_by_uuid, frontier_tuning,
            query_project=file_context_project, query_files=query_files,
            warden_status=guard_status, **frontier_kwargs,
        )
        _t_phases["frontier"] = int((perf_counter() - _t) * 1000)

    # Retain the default context budget for reranked calls with no explicit result limit.
    result_limit = min(limit, tuning.rerank_max_results) if rerank is not None and not limit_is_explicit else limit
    pending_fallback = service._pending_fallback_results(
        visible_pending_rows, preset, min(limit, result_limit + 1), include_session=include_session,
        session_id=session_id,
    )
    capped = result_limit < limit and len(pending_fallback) + len(scored) > result_limit
    pending_fallback = pending_fallback[:result_limit]
    scored_room = max(0, result_limit - len(pending_fallback))
    if rerank is not None:
        # #922: the cross-encoder must not cut a leading authority candidate; it displaces the
        # lowest-ranked other result. Leads are capped so search results keep at least half.
        # Advisory and history Views compete on rank.
        kept = _cut_keeping(scored, scored_room, _protected_leads(scored, scored_room))
        top_results = pending_fallback + kept
        # A verdict whose ranked candidate the cut removed is dropped, not reported as returned.
        # Consumers (context_builder, the packet query, API/MCP payloads) treat every verdict as
        # present evidence, so a marker would need each of them to learn it. Verdicts with no
        # ranked candidate (counted Views, unit R) are unaffected.
        ranked_uuids = {m.uuid for m in scored}
        cut_uuids = ranked_uuids - {m.uuid for m in kept}
        if cut_uuids:
            authority_layer[:] = [
                v for v in authority_layer
                if _verdict_candidate_uuid(v, ranked_uuids) not in cut_uuids
            ]
    else:
        top_results = pending_fallback + scored[:scored_room]
    warden_status.unchecked_pending = len(pending_fallback)

    # Signal when all candidates were below the similarity floor
    note = None
    if not scored and not pending_fallback and len(candidates) > 0:
        note = "No memories matched with sufficient relevance."
    elif not scored and pending_fallback and len(candidates) > 0:
        note = "Only pending (unprocessed) memories found; no enriched memories matched."
    if frontier_note:
        note = f"{note} | {frontier_note}" if note else frontier_note
    if rerank_note:
        note = f"{note} | {rerank_note}" if note else rerank_note
    if capped:
        cap_note = f"Reranking capped the default result limit at {result_limit}. Pass limit explicitly to request more."
        note = f"{note} | {cap_note}" if note else cap_note
    if search_error:
        warning = "Recall search backend failed; fallback results may be incomplete."
        note = f"{note} | {warning}" if note else warning
    if facet_active_warning:
        note = f"{note} | {facet_active_warning}" if note else facet_active_warning
    if shared_note:
        note = f"{note} | {shared_note}" if note else shared_note

    # --- Temporal facts enrichment (POST-RANK) ---
    _t = perf_counter()
    try:
        # Collect uuids of final results, excluding EPISODIC_PENDING
        result_uuids_for_facts = [
            r.uuid for r in top_results if r.memory_type != "EPISODIC_PENDING"
        ]
        if result_uuids_for_facts:
            fact_rows = await asyncio.to_thread(
                service.graph_adapter.fetch_temporal_facts, result_uuids_for_facts,
                namespace=namespace,
            )
            if not include_invalidated:
                fact_rows = _filter_to_current_beliefs(fact_rows)
            facts_by_uuid = _build_temporal_facts(
                fact_rows,
                ended=tuning.enable_anchored_time_expiry,
                said_time=tuning.enable_fact_said_time,
            )
            enriched_results = []
            for sm in top_results:
                if sm.memory_type == "EPISODIC_PENDING":
                    enriched_results.append(sm)
                else:
                    facts = facts_by_uuid.get(sm.uuid, ())
                    enriched_results.append(replace(sm, temporal_facts=facts))
            top_results = enriched_results
            if namespace is not None and _inferred_self_on(service):
                top_results = label_and_collapse_self_tiers(
                    top_results,
                    anchored_uuid=self_uuid_for_namespace(namespace),
                    inferred_uuid=inferred_self_uuid_for_namespace(namespace),
                )
    except Exception:  # degraded mode: log and continue with empty temporal_facts
        logger.exception("Temporal facts enrichment failed; continuing with empty facts")
    _t_phases["temporal_enrichment"] = int((perf_counter() - _t) * 1000)

    # --- Provenance (POST-RANK, label-only) ---
    # One batched, namespace-filtered query says who recorded each Entity / fact edge / pending
    # episode. Best-effort: failure leaves provenance=None (no label) and never breaks recall.
    _t = perf_counter()
    try:
        provenance_uuids = [
            r.uuid for r in top_results
            if r.memory_type not in _NO_PROVENANCE_TYPES and r.view_kind is None
        ]
        if provenance_uuids:
            provenance_rows = await asyncio.to_thread(
                partial(
                    service.graph_adapter.fetch_result_provenance,
                    provenance_uuids, namespace=namespace,
                )
            )
            provenance_by_uuid = {
                row["uuid"]: derive_recall_provenance(row).to_dict()
                for row in provenance_rows
            }
            top_results = [
                replace(sm, provenance=provenance_by_uuid[sm.uuid])
                if sm.uuid in provenance_by_uuid else sm
                for sm in top_results
            ]
    except _PROGRAMMING_ERRORS:
        raise
    except Exception:  # recall must not break: leave provenance unset
        logger.exception("Result provenance enrichment failed; continuing without labels")
    _t_phases["provenance"] = int((perf_counter() - _t) * 1000)

    # --- Stale-anchor labeling (POST-RANK, label-only) ---
    # Enrich each result with stale metadata when the anchor file was changed
    # after the memory was anchored. Best-effort: failure leaves items unlabeled
    # (stale_anchor_info=None) and never breaks recall.
    _t = perf_counter()
    try:
        stale_rows = await asyncio.to_thread(
            service.graph_adapter.stale_anchored_memories,
            project=file_context_project,
            limit=_STALE_ANCHOR_ROW_CAP,
            namespace=namespace,
            # #923: rows for the returned memories, not the 200 most recently dirtied anchors.
            memory_uuids=[sm.uuid for sm in top_results],
        )
        stale_by_uuid: dict[str, dict[str, Any]] = {
            str(r["memory_uuid"]): r
            for r in stale_rows
            if r.get("memory_uuid")
        }
        labeled: list[ScoredMemory] = []
        for sm in top_results:
            row = stale_by_uuid.get(sm.uuid)
            if row is not None:
                info: dict[str, Any] = {
                    "stale_anchor": True,
                    "stale_reason": "file_changed_after_anchor",
                    "dirty_at": row.get("dirty_at"),
                    "anchored_at": row.get("anchored_at"),
                    "path": row.get("path"),
                }
            else:
                info = {"stale_anchor": False}
            labeled.append(replace(sm, stale_anchor_info=info))
        top_results = labeled
    except Exception:
        logger.exception(
            "Stale-anchor labeling failed; continuing without stale labels"
        )
    _t_phases["stale_labeling"] = int((perf_counter() - _t) * 1000)

    # --- Stale-anchor verification enrichment (POST-LABEL) ---
    # For stale items, fetch the latest post-dirty verification receipt
    # and attach it to stale_anchor_info. Best-effort: failure or absence
    # leaves stale output unchanged and never breaks recall.
    _t = perf_counter()
    try:
        stale_anchor_specs: list[dict[str, Any]] = []
        for sm in top_results:
            info = sm.stale_anchor_info
            if info is not None and info.get("stale_anchor") is True:
                stale_anchor_specs.append({
                    "memory_uuid": sm.uuid,
                    "path": str(info.get("path") or ""),
                    "dirty_at": str(info.get("dirty_at") or ""),
                })
        if stale_anchor_specs:
            verifications = await asyncio.to_thread(
                service.graph_adapter.latest_stale_anchor_verifications,
                stale_anchors=stale_anchor_specs,
            )
            if verifications:
                enriched: list[ScoredMemory] = []
                for sm in top_results:
                    info = sm.stale_anchor_info
                    if info is not None and info.get("stale_anchor") is True:
                        key = (sm.uuid, str(info.get("path") or ""))
                        ver = verifications.get(key)
                        if ver is not None:
                            info = dict(info)
                            info["stale_verification"] = {
                                "outcome": ver.get("outcome"),
                                "verified_at": ver.get("verified_at"),
                                "verified_by": ver.get("verified_by"),
                                "basis": ver.get("basis"),
                            }
                            enriched.append(replace(sm, stale_anchor_info=info))
                        else:
                            enriched.append(sm)
                    else:
                        enriched.append(sm)
                top_results = enriched
    except Exception:
        logger.exception(
            "Stale-anchor verification enrichment failed; continuing without verifications"
        )
    _t_phases["verification_enrichment"] = int((perf_counter() - _t) * 1000)

    # --- Post-recall updates ---
    _t = perf_counter()
    nodes_touched = 0
    if update_access:
        try:
            nodes_touched = await service._post_recall_updates(
                top_results, metadata_by_uuid, edge_index
            )
        except Exception:
            logger.exception(
                "Post-recall access updates failed for %d results; returning results unchanged",
                len(top_results),
            )
    _t_phases["post_updates"] = int((perf_counter() - _t) * 1000)

    _t_phases["total"] = int((perf_counter() - _t_total) * 1000)
    logger.info(
        "recall latency breakdown query=%r preset=%s candidates=%d results=%d phases=%s",
        query[:60],
        preset.value,
        len(candidates),
        len(top_results),
        _t_phases,
    )

    retrieval_trace = None
    if scoring_trace is not None:
        # Shadow oracle/warden pass (observe-only): runs only when a trace is
        # requested and the flag is on, never changes `top_results`, and must never
        # break recall — any failure is logged and recorded, not propagated.
        assertion_shadow = None
        if tuning.enable_assertion_shadow and candidate_inputs:
            _t = perf_counter()
            try:
                assertion_shadow = await service._run_assertion_shadow(
                    query, namespace, candidate_inputs, metadata_by_uuid,
                    query_project=file_context_project,
                    query_files=query_files,
                    tuning=tuning,
                )
                record_mcp_event(
                    kind="background",
                    operation="assertion_shadow",
                    payload={"query": query[:60], "candidates": len(candidate_inputs)},
                    result={
                        "admitted": assertion_shadow.admitted,
                        "flagged": assertion_shadow.flagged,
                        "refused": assertion_shadow.refused,
                        "intent": assertion_shadow.intent,
                    },
                    duration_ms=int((perf_counter() - _t) * 1000),
                    success=True,
                )
            except Exception:  # observe-only: never break recall
                logger.exception("Assertion shadow pass failed query=%r", query[:60])
                record_mcp_event(
                    kind="background",
                    operation="assertion_shadow",
                    payload={"query": query[:60], "candidates": len(candidate_inputs)},
                    result={"error": "assertion_shadow_failed"},
                    duration_ms=int((perf_counter() - _t) * 1000),
                    success=False,
                )
        # FACET candidate-generation shadow (observe-only, default-off): what would
        # CandidateSource.FACET contribute over this pool? Never changes top_results;
        # any failure is logged + recorded, not propagated.
        facet_shadow = None
        if tuning.enable_facet_shadow and candidate_inputs:
            _t = perf_counter()
            try:
                facet_shadow = await service._run_facet_pass(
                    query, namespace,
                    [str(c["uuid"]) for c in candidate_inputs],
                    query_project=file_context_project,
                )
                record_mcp_event(
                    kind="background",
                    operation="facet_shadow",
                    payload={"query": query[:60], "pool": facet_shadow.pool},
                    result={"candidates": facet_shadow.candidates},
                    duration_ms=int((perf_counter() - _t) * 1000),
                    success=True,
                )
            except Exception:  # observe-only: never break recall
                logger.exception("Facet shadow pass failed query=%r", query[:60])
                record_mcp_event(
                    kind="background",
                    operation="facet_shadow",
                    payload={"query": query[:60], "candidates": len(candidate_inputs)},
                    result={"error": "facet_shadow_failed"},
                    duration_ms=int((perf_counter() - _t) * 1000),
                    success=False,
                )
        # D0 view-reachability (trace-only, deterministic): where did the first
        # current View land in the shipped results? A View is query-sufficient
        # state, so its rank IS the delivered retrieval entropy for its query
        # class — no labels, no LLM. view_kind/view_current come from the
        # metadata already fetched; a superseded version never counts.
        from menhir.services.view_entropy import estimate_footprint_tokens

        view_reachability = None
        _walk_tokens = 0
        for _rank, _sm in enumerate(top_results, start=1):
            _walk_tokens += estimate_footprint_tokens(_sm.content or _sm.name)
            _meta = metadata_by_uuid.get(_sm.uuid) or {}
            if _meta.get("view_kind") and _meta.get("view_current") is not False:
                view_reachability = ViewReachability(
                    uuid=_sm.uuid,
                    view_kind=str(_meta["view_kind"]),
                    rank=_rank,
                    tokens_to_view=_walk_tokens,
                )
                # Emit telemetry for view-reachability outcomes (best-effort)
                try:
                    record_mcp_event(
                        kind="background",
                        operation="view_reachability",
                        payload={
                            "query": query[:60],
                            "namespace": namespace,
                            "view_kind": str(_meta["view_kind"]),
                            "rank": _rank,
                            "tokens_to_view": _walk_tokens,
                            "result_count": len(top_results),
                        },
                        success=True,
                    )
                except Exception:  # telemetry: never break retrieval
                    logger.exception("view_reachability event recording failed")
                break
        # Emit view_absent event when no current View surfaced
        if view_reachability is None:
            try:
                record_mcp_event(
                    kind="background",
                    operation="view_reachability",
                    payload={
                        "query": query[:60],
                        "namespace": namespace,
                        "result_count": len(top_results),
                    },
                    result={"view_absent": True},
                    success=True,
                )
            except Exception:  # telemetry: never break retrieval
                logger.exception("view_absent event recording failed")
        retrieval_trace = RetrievalTrace(
            query=query,
            preset=preset.value,
            total_ms=_t_phases["total"],
            phases=dict(_t_phases),
            candidates=list(scoring_trace.candidates),
            assertion_shadow=assertion_shadow,
            view_reachability=view_reachability,
            facet_shadow=facet_shadow,
            facet_active=facet_active_trace,
            rank_shadow_warning=rank_shadow_warning,
            ranking=build_ranking_rows(
                top_results, effective_strategy, rerank or {}, ranking_explain or {},
                tuning.oracle_role_weights,
            ),
        )

    _hints = [
        count_anchor_hint(query) if getattr(service, "anchored_count_hint", True) else None,
        _count_unavailable_note(service, query, namespace, authority_layer),
    ]
    return RecallResult(
        warden_status=warden_status if include_warden_status else None,
        warden_notice=warden_status.notice(),
        query=query,
        preset=preset.value,
        results=top_results,
        candidates_evaluated=len(candidates),
        nodes_touched=nodes_touched,
        note=note,
        search_error=search_error,
        trace=retrieval_trace,
        authority_layer=tuple(authority_layer) or None,
        source_memories=source_memories,
        query_hint=" ".join(h for h in _hints if h) or None,
    )
