"""recall_history drill-down lane.

Part of menhir.services.recall_pipeline; re-exported by that facade.
"""

from __future__ import annotations

from menhir.services.recall_pipeline_notes import _embedding_model_kwargs, embed_refusal_note

import asyncio
from typing import Any

from menhir.domain.models import FreshnessState, NodeScope
from menhir.domain.namespace import (
    DEFAULT_NAMESPACE,
    effective_memory_namespace,
    optional_recall_namespace,
)
from menhir.domain.temporal import iso8601_sort_key
from menhir.domain.recall_secret_guard import scrub_read_result
from menhir.domain.recall import (
    RecallHistoryResult,
    ScalarAuthorityVerdict,
    SourceMemory,
)

from menhir.domain.temporal import search_valid_at_allows

from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,  # noqa: F401  (re-export pinned by test_cf60_scoring_constants_owned_by_domain)
    )


from menhir.services.recall_policies import (
    _scalar_history_has_occurrences,
)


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
    if meta.get("rederive_pending") or meta.get("activation_pending"):
        return False
    if not search_valid_at_allows(meta.get("valid_at")):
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
    # Defense-in-depth: a stamped namespace takes precedence over the legacy group.
    # An explicit scope must not infer ownership for an unverified row.
    candidate_namespace = effective_memory_namespace(meta.get("namespace"), meta.get("group_id"))
    if namespace is not None:
        if candidate_namespace != optional_recall_namespace(namespace):
            return False
    elif (
        meta.get("view_kind") in ("scalar_state", "scalar_history")
        and (getattr(service, "scalar_view_authority_enabled", False)
             or getattr(service, "scalar_history_enabled", False))
        and (candidate_namespace or DEFAULT_NAMESPACE) != DEFAULT_NAMESPACE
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
    namespace = optional_recall_namespace(namespace)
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
        return await asyncio.to_thread(
            scrub_read_result, RecallHistoryResult(query=stripped, memories=(), note=note)
        )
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
    memories.sort(key=lambda sm: (iso8601_sort_key(sm.reference_time), sm.content, sm.uuid))  # #1161
    return await asyncio.to_thread(scrub_read_result, RecallHistoryResult(
        query=stripped,
        memories=tuple(memories),
        note=_RECALL_HISTORY_EMPTY_NOTE if not memories else None,
    ))
