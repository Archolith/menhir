# ADR 0019 — Shared Facts Are Re-Derived After an Erase, and Hidden Until Then

- **Status:** ACCEPTED retrospectively (2026-12-18). Shipped under #423 and the erasure rebuild;
  always on. Amended 2026-12-21.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** [ADR 0006](0006-recoverable-sagas-for-cross-store-mutations.md),
  [ADR 0012](0012-store-first-extract-later.md), [ADR 0018](0018-erasure-fences-every-writer.md),
  `docs/your-data.md`, [#423](https://github.com/Archolith/menhir/issues/423)

## Context

Extraction merges what several memories say about the same entity into one node and one set of
fact edges. Erasing one memory therefore can't simply delete everything it touched: an entity or
fact that other memories also support would vanish for them. Leaving it as it is would keep text
the erased memory contributed, inside a summary or fact written by a model.

ADR 0012 keeps derived state rebuildable from the stored episodes, which makes a third option
possible: rebuild the shared item from the sources that remain.

## Decision drivers

- Erased text must stop appearing in recall at once, not after a background job catches up.
- Other memories' support must survive an erase of one memory.
- When the system can't tell what the erased memory contributed, it must say so, not guess.

## Decision

1. **Classify by provenance.** An entity or fact edge supported only by the erased memory is
   deleted. One that other memories also support is kept: the erased episode is removed from its
   sources, its summary or fact text is blanked, and it is flagged `rederive_pending`. Content
   that conflict resolution absorbed from the erased memory is cut out of the survivor.
2. **Hidden until rewritten.** Recall withholds a flagged fact entirely
   (`FACT_NOT_REDERIVE_PENDING`), and consolidation skips flagged neighbours, until the repair job
   has rewritten or deleted it.
3. **Re-derive from what remains.** The scheduled `derived_rederive` job rewrites each flagged item
   from its remaining source episodes, deletes a fact edge that no longer has support, clears the
   flag and re-embeds. It never logs item, source or erased text.
4. **Fail closed when the model is unavailable.** With no LLM, a provider fault or a usage stop,
   items stay flagged and hidden; no attempt is spent on an outage.
5. **Unknown provenance is reported, not guessed.** Older derived items with no recorded source
   episodes are left as they are, and the erase replies `erased_incomplete` with the reason
   `unknown_provenance`.
6. **Views built from an erased memory are retired**, not rewritten.

## Considered alternatives

### Delete every entity and fact the erased memory touched

Rejected. It destroys facts that other memories still support.

### Leave shared items unchanged

Rejected. Model-written summaries and facts can carry the erased memory's text.

### Show blanked items until the rewrite lands

Rejected. A recall in that window would return incomplete or misleading facts; withholding them is
the safer read.

## Consequences

- After an erase, some shared facts are missing from recall until the repair job runs.
- Re-derivation spends model calls, bounded per run.
- Known gap: nothing yet verifies that a model-written paraphrase of the erased memory does not
  survive in another memory's derived text.
- Known gap: derived items with unknown provenance keep their text.

## Evidence in the repository

- `src/menhir/services/derived_rederive.py`
- `src/menhir/infrastructure/memory_queries_erasure.py`
- `src/menhir/infrastructure/memory_queries_provenance.py`
- `src/menhir/infrastructure/cypher.py` (`FACT_NOT_REDERIVE_PENDING`)
- `src/menhir/services/erasure_coordinator.py` (`unknown_provenance`)
- `tests/test_derived_rederive_unit.py`, `tests/test_derived_rederive_state_machine.py`,
  `tests/test_erasure_rederive_online.py`, `tests/test_rederive_partial_evidence.py`,
  `tests/test_rederive_fence_online.py`

## Amendment 2026-12-21: retired Views lose their text

[ADR 0028](0028-one-write-admission-for-erased-sources.md) changes decision 6. An erase will also
blank the text of every View version built from the erased memory. The node stays, and a current View
is rebuilt from the remaining evidence where that is possible. Until that ships
([#901](https://github.com/Archolith/menhir/issues/901)), decision 6 describes the code: such Views
are retired and keep their text.

## Amendment 2026-12-23: decision 6 is superseded

[ADR 0028](0028-one-write-admission-for-erased-sources.md) (step 4) replaces decision 6. An erase
keeps the View node but blanks its text, values and subject names in every version, including
text that came from other memories, and current-value and value-history Views can be rebuilt from
what is left.

## Non-goals

This ADR does not cover the in-flight write race (ADR 0018) or sidecar content (ADR 0020).
