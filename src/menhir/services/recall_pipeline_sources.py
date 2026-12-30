"""Source-memory lane for ranked recall.

Part of menhir.services.recall_pipeline; re-exported by that facade.
"""

from __future__ import annotations

from menhir.domain.query_privacy import withheld_exc_info
from menhir.domain.temporal import iso8601_sort_key
from menhir.services.recall_pipeline_core import logger
from menhir.services.recall_pipeline_notes import _embedding_model_kwargs

import asyncio
from dataclasses import replace
from time import perf_counter
from typing import Any

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.domain.recall import (
    SourceMemory,
)
from menhir.domain.retrieval_tuning import (
    RetrievalTuningConfig,
)
from menhir.infrastructure.graphiti_client import _circuit_open_cause

from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,  # noqa: F401  (re-export pinned by test_cf60_scoring_constants_owned_by_domain)
    )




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
    """Run the additive source-memory lane; expected backend failures degrade.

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
                except GraphOperationNotImplemented as exc:
                    logger.warning("Source-memory session-window expansion skipped: %s", exc)
                    neighbors = []
                except Exception as exc:
                    logger.warning(
                        "Source-memory session-window expansion skipped: %s", type(exc).__name__)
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
                text = text[: max_chars - 1] + "…" if max_chars else ""
            section.append(SourceMemory(
                uuid=uuid,
                content=text,
                reference_time=row.get("reference_time") or None,
                cosine=float(row.get("cosine") or 0.0),
                source=row.get("source") or None,
                is_session_neighbor=bool(row.get("_is_neighbor")),
            ))
        # Rank by relevance before the chronological display sort, so consumers that must
        # cut the section (build_context's budget) keep the best matches. The sort is stable,
        # so equal cosines keep the lane's order (search order, or spread's pick order).
        by_relevance = sorted(range(len(section)), key=lambda i: -section[i].cosine)
        for rank, i in enumerate(by_relevance, start=1):
            section[i] = replace(section[i], rank=rank)
        # #1161: break equal reference_time on content, so a random uuid only orders true duplicates.
        section.sort(key=lambda sm: (iso8601_sort_key(sm.reference_time), sm.content, sm.uuid))
        return tuple(section), None, int((perf_counter() - started) * 1000)
    except Exception as exc:
        if _circuit_open_cause(exc) is not None:
            # Expected while the embed breaker refuses, and recall already carries its note.
            logger.info(
                "Source-memory lane skipped: embedding unavailable (%s)", _circuit_open_cause(exc))
            return None, "Source-memory lane unavailable (embedding unavailable)", int((perf_counter() - started) * 1000)
        logger.error(
            "Source-memory lane unavailable: %s",
            exc.__class__.__name__,
            exc_info=withheld_exc_info(exc),
        )
        return None, "Source-memory lane unavailable", int((perf_counter() - started) * 1000)
