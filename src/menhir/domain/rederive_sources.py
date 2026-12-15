"""Completeness of the evidence a derived re-derive repair may rewrite from.

Erasure repair must never delete a fact edge or blank an entity summary on partial evidence:
if a cited episode is missing (no remaining source, or NULL/empty content) the evidence is
unavailable, and if the source set was truncated or any source was cut to the per-source limit
the evidence is partial. Both cases fail closed -- the item stays flagged and hidden -- because
a rewrite or deletion computed from incomplete evidence could resurrect erased text or drop a
fact that surviving sources no longer support.

This module is the ONE place completeness is decided: :func:`evidence_gap` returns ``None`` when
the evidence is complete, otherwise a gap reason the scheduler records and acts on.
"""

from __future__ import annotations

from collections.abc import Sequence

#: Per-source character cut applied to every source rendered in the re-derive prompt
#: (``llm.rederive_from_sources`` already caps each source at this via ``_tagged_prompt_data``
#: ``limit=2000``).
REDERIVE_SOURCE_CHARS = 2000

#: Bound on the total source text sent to the re-derive prompt: 20 sources x 2000 chars -- the
#: total-char bound the loader applied before it switched to counting sources
#: (MAX_REDERIVE_SOURCES=200).
REDERIVE_TOTAL_CHARS = 40_000


def evidence_gap(cited: Sequence[str], sources: Sequence[str], truncated: bool) -> str | None:
    """Decide whether the remaining sources completely cover the cited episodes.

    Returns ``None`` when the evidence is complete, ``'sources_unavailable'`` when a cited
    episode has no remaining source (missing episode, or NULL/empty content -- including when
    there are no sources at all while something was cited), or ``'partial_sources'`` when the
    source set was truncated or any source exceeds the per-source cut or the total source text
    exceeds the total bound.

    Unavailable is checked first: a missing cited episode always wins over truncation. When
    nothing is cited there is nothing to be partial about, so the evidence is complete.
    """
    if not cited:
        return None
    cited_count = len(set(cited))
    if len(sources) < cited_count:
        # A cited episode has no remaining source: missing episode, or NULL/empty content.
        return "sources_unavailable"
    if (
        truncated
        or any(len(source) > REDERIVE_SOURCE_CHARS for source in sources)
        or sum(len(source) for source in sources) > REDERIVE_TOTAL_CHARS
    ):
        return "partial_sources"
    return None
