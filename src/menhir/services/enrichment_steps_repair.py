"""Edge fact repair and structural anchoring steps.

Part of menhir.services.enrichment_steps; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.graphiti_helpers import (
    SYNTHETIC_FACT_PREFIX,
    strip_synthetic_prefix,
)
from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.infrastructure.publish_fence import FenceLost
from menhir.infrastructure.send_guard import guarded_by
from menhir.services.enrichment_steps_context import (
    logger,
    EnrichmentContext,
)
from menhir.services.enrichment_steps_finalize import _publish_fence_guard

#: A hung repair LLM call must not hold a published episode; only the model call is bounded, the
#: graph write after it is never cancelled. Tests monkeypatch this module global.
_POST_PUBLISH_CALL_TIMEOUT_S = 60.0


# ---------------------------------------------------------------------------
# Edge fact repair — best-effort LLM rewrite of synthetic facts
# ---------------------------------------------------------------------------

async def _write_edge_facts(ctx: EnrichmentContext, updates: list[dict[str, str]]) -> None:
    """Write ``updates`` under the worker's claim. Raises ``FenceLost``; callers must not catch it."""
    fence = (
        {} if ctx.claim_fence is None else {"claim": ctx.claim_fence, "gate": ctx.gate_fence}
    )
    await asyncio.to_thread(ctx.graph_adapter.update_edge_facts, updates, **fence)


async def _model_repaired_facts(
    ctx: EnrichmentContext, episode_content: str, stubs: list[dict[str, str]],
) -> list[str | None]:
    """The model's fact per stub, all None when the call failed.

    Raises ``FenceLost`` when the claim is lost before a send: the edges then keep no
    ``fact_source``, so the next attempt repairs them. Callers must not catch it.
    """
    try:
        with guarded_by(_publish_fence_guard(ctx), FenceLost):
            return await await_with_backoff_aware_timeout(
                ctx.llm.repair_edge_facts(episode_content, stubs),
                timeout_s=_POST_PUBLISH_CALL_TIMEOUT_S,
            )
    except FenceLost:
        raise
    except TimeoutError:
        logger.warning(
            "Edge fact repair LLM call timed out (best-effort) episode_id=%s", ctx.episode_uuid
        )
    except Exception as failure:  # noqa: BLE001 - best effort, log type only
        logger.debug("Edge fact repair LLM call failed error=%s", type(failure).__name__)
    return [None] * len(stubs)


async def _repair_synthetic_edge_facts(
    ctx: EnrichmentContext,
    extracted_edges: list[Any],
    episode_content: str,
) -> None:
    """Best-effort LLM repair of edges with synthetic facts.

    Identifies edges whose ``fact`` starts with the synthetic prefix,
    calls the LLM to produce a proper fact, and writes the result back
    to Neo4j with provenance tracking.
    """
    if not extracted_edges:
        return

    synthetic_edges: list[tuple[int, Any]] = []
    for i, edge in enumerate(extracted_edges):
        fact = getattr(edge, "fact", "") or ""
        if fact.startswith(SYNTHETIC_FACT_PREFIX):
            synthetic_edges.append((i, edge))

    if not synthetic_edges:
        # All facts are original — stamp provenance for all edges
        updates = []
        for e in extracted_edges:
            uuid = getattr(e, "uuid", None)
            fact = getattr(e, "fact", None)
            if uuid and fact:
                updates.append({"uuid": uuid, "fact": fact, "fact_source": "original"})
        if updates:
            await _write_edge_facts(ctx, updates)
        return

    repaired: list[str | None]
    if ctx.llm is None:
        # No model to repair with: still write the fallback, or the raw prefix stays persisted.
        repaired = [None] * len(synthetic_edges)
    else:
        # Build stubs for LLM repair
        stubs: list[dict[str, str]] = []
        for _, edge in synthetic_edges:
            name = str(getattr(edge, "name", None) or "")
            stubs.append({
                "source": name.split(" -> ")[0] if " -> " in name else str(getattr(edge, "source_node_uuid", "")),
                "target": name.split(" -> ")[-1] if " -> " in name else str(getattr(edge, "target_node_uuid", "")),
                "relation": name or "related_to",
            })

        repaired = await _model_repaired_facts(ctx, episode_content, stubs)

    # Build bulk update list
    updates: list[dict[str, str]] = []
    synthetic_idx_set = {i for i, _ in synthetic_edges}
    for idx, edge in enumerate(extracted_edges):
        uuid = getattr(edge, "uuid", None)
        fact = getattr(edge, "fact", None)
        if uuid and fact and idx not in synthetic_idx_set:
            updates.append({"uuid": uuid, "fact": fact, "fact_source": "original"})

    for j, (_, edge) in enumerate(synthetic_edges):
        uuid = getattr(edge, "uuid", None)
        if not uuid:
            continue
        repaired_fact = repaired[j] if j < len(repaired) else None
        # CF-78: between the model returning a string and that string becoming a stored edge fact
        # there used to be exactly one check -- `if repaired_fact:`. The input to that model is
        # untrusted episode content, and the output is persisted into a graph recall renders
        # verbatim into an operator's agent context (CF-39). Truthiness is not validation.
        #
        # `fact_source` is what decides how hard to look. That field was written at five sites and
        # read at none, which made it a provenance marker that recorded a distinction nothing
        # honoured; branching on it here is the first consumer. An `original` fact came from the
        # extractor and keeps its existing treatment. An `llm_repaired` one is model prose about
        # attacker-influenced text and is held to the stricter bar.
        if repaired_fact and _is_admissible_repaired_fact(repaired_fact):
            # Stored stripped: admissibility was judged on the stripped text.
            updates.append({"uuid": uuid, "fact": repaired_fact.strip(), "fact_source": "llm_repaired"})
        else:
            updates.append({
                "uuid": uuid,
                "fact": strip_synthetic_prefix(getattr(edge, "fact", "") or ""),
                "fact_source": "synthetic_fallback",
            })

    if updates:
        await _write_edge_facts(ctx, updates)

    # #878: count what was written, so a rejected model answer counts as a fallback.
    repaired_count = sum(1 for u in updates if u["fact_source"] == "llm_repaired")
    fallback_count = sum(1 for u in updates if u["fact_source"] == "synthetic_fallback")
    logger.info(
        "Edge fact repair episode_id=%s: %d synthetic, %d repaired, %d fallback",
        ctx.episode_uuid,
        len(synthetic_edges),
        repaired_count,
        fallback_count,
    )


# ---------------------------------------------------------------------------
# Structural anchoring (best-effort, non-fatal)
# ---------------------------------------------------------------------------

#: An edge fact is a short declarative sentence about two entities. These are the bounds a real
#: one stays inside; anything outside them is not a fact this pipeline produced.
_MAX_REPAIRED_FACT_CHARS = 500
#: C0 controls except tab, DEL and the C1 range (which holds NEL), and the Unicode line and
#: paragraph separators: every character that can end a line or act as structure when rendered.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f  ]")


def _is_admissible_repaired_fact(candidate: object) -> bool:
    """Whether a model-repaired edge fact may be persisted (CF-78).

    Deliberately a SHAPE check, not a semantic one. The register's ideal -- verify the fact is
    supported by the source span -- is a grounding test, and CF-17 is the standing record of how
    badly a naive grounding test goes: token overlap admitted every single-word contradiction of
    its source, and the substring replacement admitted quotation, attribution and conditionals as
    assertions. Shipping a second one of those here, to guard a lower-severity path, would be
    repeating a mistake this codebase has already made twice and written down.

    So: bound what can be said, and leave what it means to the pipeline that already judges it.

    - a length bound, because an edge fact is a sentence and anything at 500+ characters is a
      payload wearing a sentence's clothes;
    - no control characters or line breaks, which are what let stored text stop being one field
      and start looking like structure when it is rendered into a later prompt or an agent's
      context (CF-39 is that delivery site, and it is confirmed);
    - non-empty after stripping, which the old truthiness check nearly covered and did not, since
      a whitespace-only string is truthy.

    What this does NOT do is check that the fact is true, or that the model was not steered into
    writing it. A short, clean, well-formed lie passes. That is the honest boundary of a shape
    check and the reason `fact_source` still marks these as `llm_repaired`.
    """
    if not isinstance(candidate, str):
        return False
    text = candidate.strip()
    if not text or len(text) > _MAX_REPAIRED_FACT_CHARS:
        return False
    if "\n" in candidate or "\r" in candidate:
        return False
    return not _CONTROL_CHARS_RE.search(candidate)


def _anchor_to_structural_entities(
    ctx: EnrichmentContext,
    extracted_node_uuids: list[str],
    episode_body: str,
) -> dict[str, int]:
    """Best-effort structural anchoring with narrative/diff provenance.

    Creates ANCHORED_TO edges from extracted semantic entities to structural
    file entities referenced in the episode body. Narrative-mentioned files
    get weight 1.0; diff-only files get weight 0.3.
    """
    from menhir.infrastructure.structural_anchoring import (
        MAX_ANCHOR_EDGES_PER_EPISODE,
        extract_diff_file_paths,
        extract_file_paths,
        resolve_file_reference,
        split_narrative_and_diff,
    )

    counts: dict[str, int] = {"narrative": 0, "diff": 0}

    if not extracted_node_uuids:
        return counts

    try:
        narrative, diff = split_narrative_and_diff(episode_body)

        sources = (
            ("narrative", extract_file_paths(narrative), 1.0),
            ("diff", extract_diff_file_paths(diff), 0.3),
        )
        if not any(paths for _, paths, _ in sources):
            return counts
        projects = ctx.graph_adapter.list_structure_projects()
        # Only live projects: entities left behind by a deleted project must not make a file ambiguous.
        live = sorted({str(entry["name"]) for entry in projects if entry.get("name")})
        resolved = [
            (source, weight, [ref for ref in (resolve_file_reference(p, projects) for p in paths) if ref])
            for source, paths, weight in sources
        ]
        # Episodes carry no project, so absolute paths under an indexed root are the only evidence
        # of one; relative and bare references in the same episode are resolved within those projects.
        mentioned = sorted({project for _, _, refs in resolved for project, _ in refs if project})
        default_scope = tuple(mentioned or live)

        remaining = MAX_ANCHOR_EDGES_PER_EPISODE
        seen: set[tuple[tuple[str, ...], str]] = set()
        for source, weight, refs in resolved:
            by_scope: dict[tuple[str, ...], list[str]] = {}
            for project, relative in refs:
                scope = (project,) if project else default_scope
                if not scope or (scope, relative) in seen:
                    continue
                seen.add((scope, relative))
                by_scope.setdefault(scope, []).append(relative)

            for scope, relative_paths in by_scope.items():
                if remaining <= 0:
                    break
                linked = ctx.graph_adapter.anchor_semantic_to_structural(
                    extracted_node_uuids,
                    relative_paths,
                    anchor_source=f"{source}_path",
                    weight=weight,
                    project_filter=list(scope),
                    max_edges=remaining,
                )
                remaining -= linked
                counts[source] += linked
        if remaining <= 0:
            logger.info("Structural anchor budget exhausted for episode=%s", ctx.episode_uuid)

        total = counts["narrative"] + counts["diff"]
        if total > 0:
            logger.info(
                "Structural anchoring created %d edges (narrative=%d, diff=%d) episode=%s",
                total, counts["narrative"], counts["diff"], ctx.episode_uuid,
            )
    except GraphOperationNotImplemented:
        raise
    except Exception as failure:  # noqa: BLE001 - best effort, log type only
        logger.debug("Structural anchoring failed (non-fatal) episode=%s error=%s", ctx.episode_uuid, type(failure).__name__)

    return counts
