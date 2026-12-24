# ADR 0025 — A Typed View Overrides a Graph Fact Only Through Six Narrow Gates

- **Status:** ACCEPTED retrospectively (2026-12-18). Records the owner's six-gate contract for
  View authority in recall and the foundation rule for when a View may lead. Always on while the
  scalar-state lane is on (#168 freeze). **Amended 2026-12-24:** recall no longer hides an older
  fact; see the amendment below.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `src/menhir/domain/scalar_view_authority.py`,
  `src/menhir/domain/scalar_view_suppression.py`, `.agent/memory-governance.md`,
  [ADR 0003](0003-event-fold-view-projection-boundary.md),
  [ADR 0009](0009-source-bound-admission-authority.md),
  [ADR 0024](0024-oracles-observe-wardens-guard-mutators-write.md)

## Context

Typed scalar Views (ADR 0003) fold assertions into a current value for one slot, such as "the
car I own now". Ordinary graph facts about the same slot may be older and still present. A View
is the first place where a derived value can change what recall returns, by hiding an older fact
or by being presented as the current answer. A wrong override is worse than none: it hides the
right answer behind a confident wrong one.

ADR 0009 governs what a claim may be admitted as when it is written. This ADR governs the read
side: what a View may do to recall once it exists. They meet at the evidence tier but do not
overlap.

## Decision drivers

- A View must never hide the fact that answers a history question ("what did I used to own?").
- Suppression must be provable, not inferred from text similarity.
- A probabilistic extractor must not authorize itself (`memory-governance.md`).
- When any condition is uncertain, recall must behave exactly as it does without Views.

## Decision

1. **Six gates, all required, or the View is advisory.** `decide_view_authority` passes only
   when: the query asks for the current value; the query, View and fact resolve to the same
   subject; View and fact address the same slot; the View's evidence tier is grounded; the View
   is the sole current View for the slot; and the fact holds a different value and is strictly
   older. Any failure returns ADVISORY and recall is unchanged.
2. **Current-state intent needs an explicit cue.** A bare query with no temporal cue is
   ambiguous and never suppresses.
3. **Suppression is provenance-linked only** (owner decision). A candidate may be hidden only
   when it is the source episode of the superseded predecessor of the current View's slot. No
   fuzzy text or slot matching.
4. **Leading needs a source foundation.** A View is always shown when relevant, but it is marked
   the current authority only when its effective tier is a foundation tier (`FOUNDATION_TIERS`,
   every tier except `agent`) or its current anchor traces to an admitted `declarant=user`
   `:TurnEvidence`. Agent-only extraction with no admitted user statement stays advisory.
5. **Some Views never lead.** Counted Views (a lower bound), any View on a previous-value
   question, a View with newer unfolded evidence for its slot (freshness gate), and a View with
   a newer count in a related slot.
6. **Pure and read-only.** The decision is a pure function; recall never writes because of it
   (ADR 0024).

## Amendment 2026-12-24: replaced memories are shown, not hidden

Owner decision (#1672), which reverses the default kept in #568. `HIDE_REPLACED_MEMORIES` in
`scalar_view_suppression.py` is off, so decisions 1 to 3 no longer change what recall returns. A
memory whose value was replaced stays in the results, to be labelled with the newer value and its
date. Decisions 4 to 6, on when a View may lead, are unchanged.

Two findings led to it. The lookup behind suppression had never matched a value learned from a
user's message (#1252). Once it did, suppression also dropped memories on questions about something
else, while the old value still reached the answer through the source messages. The step stays in the
code, unused, until a reader test of the labels decides whether to delete it. The lookup, the
question classifier and the subject check stay in use.

### The label (2026-12-24)

Recall now labels a returned text that states a value which has changed since, with the later value
and both dates (`services/value_change_labels.py`). The label uses the same stored values but asks
for less than hiding did, because it removes nothing:

- It says what was stated when. It never says that a memory is false or outdated, so it stays true
  beside a sentence the lookup linked by mistake.
- The shared source message is still required, and `ADMITTED_ON` now counts as one. That link only
  shows that an agent's memory cites the turn, so the text itself must state the old value, name the
  same thing, and not be plainly about someone else. When unsure, the text stays unlabelled.
- The question decides only which three changes are labelled. It gets no current-state check, because
  the label serves "now", "before" and comparison questions alike. An `as_of` question gets no label.
- A counted View (a lower bound) replaces nothing and labels nothing.

## Considered alternatives

### Let the newest View always replace older facts

Rejected by the gate contract: it would answer history questions with the current value and
hide facts from unrelated slots.

### Match suppressible facts by text or slot similarity

Rejected by owner decision: only a provenance edge proves a fact is the View's predecessor.

### Let agent-extracted Views lead

Rejected: `agent` is the probabilistic perception tier, which may not self-authorize.

## Consequences

- Today typed perception stamps every assertion `agent`, so Views lead only where a user
  statement was admitted through the TurnEvidence bridge; elsewhere they are advisory.
- Every suppression decision is audited so a replay can tell which gate held.
- New View kinds must state how they meet each gate before they can change recall.

## Open owner decisions

- **Two tier lists disagree** (moot while suppression is off). Gate 4 uses `GROUNDED_TIERS`, which includes `agent`; the lead
  rule uses `FOUNDATION_TIERS`, which excludes it. So an agent-only View can pass gate 4 and
  suppress an older fact, but cannot lead. Whether suppression should also require a
  foundation, or whether this asymmetry is intended, needs an owner ruling.

## Evidence in the repository

- `src/menhir/domain/scalar_view_authority.py` (`decide_view_authority`, `GROUNDED_TIERS`,
  `FOUNDATION_TIERS`)
- `src/menhir/domain/scalar_view_suppression.py`
- `src/menhir/services/recall_support_frontier.py` (provenance-linked suppression)
- `src/menhir/services/recall_pipeline_run.py` (foundation gate and lead rules)
- `src/menhir/domain/typed_assertion.py` (`EVIDENCE_TIERS`)
- `src/menhir/config/settings_model.py` (authority always on with the scalar lane)

## Non-goals

This ADR does not change write-side admission (ADR 0009), define how Views are folded
(ADR 0003), or decide the open tier question above.
