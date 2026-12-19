# ADR 0015 — Non-Human Sources Do Not End Human Facts

- **Status:** ACCEPTED retrospectively (2026-12-18). Shipped under #168 and always on.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `.agent/adr/0009-source-bound-admission-authority.md`,
  `.agent/plans/menhir-168-phase0-baseline-contract.md`, `.agent/default-off-features.md`

## Context

Graphiti ends ("invalidates") a stored fact edge when a newer extracted edge contradicts or
replaces it. Upstream, it does not ask who said either fact. An agent's inference or a tool's
output could therefore expire something the user stated, and the user's fact would drop out of
current recall with no trace of why.

ADR 0009 caps how much authority a claim gets when it is admitted. It does not say what a claim
may end once it is in the graph. Menhir's Graphiti fork exposes an `EdgeInvalidationHook` seam
for that decision.

## Decision drivers

- A fact the user stated must not be ended by information the user did not approve.
- A user must still be able to correct their own facts.
- A failed lookup must not be the thing that ends a human fact.

## Decision

1. **The cause's source decides.** A cause edge whose source is not human-approved
   (`GATE_APPROVED_HUMAN_SOURCES`: `user`, `manual`) never ends a stored edge whose first writer is
   human-approved. A human cause may end a human fact, even when an agent episode triggered the
   re-check. Every other pair keeps upstream behaviour.
2. **The first writer is durable.** The target's source is read from the graph, not the in-memory
   copy, and is preserved through Graphiti's duplicate save, so a paraphrase cannot reset it.
3. **Fail closed.** Any error answers KEEP.
4. **Order of statements counts.** A cause said before its target never ends it, even when its
   event date is later.
5. **Kept pairs are recorded** as `EdgeInvalidationConflict` with `kept_by`, scoped to the edge's
   namespace, so both facts stay live and the contradiction is reviewable.
6. **Required at startup.** Menhir refuses a Graphiti without the seam.

## Considered alternatives

### Upstream behaviour (newest contradiction wins)

Rejected. It lets any source end a user's fact.

### Admission-time authority only (ADR 0009)

Not enough on its own. Admission caps the new claim; it does not protect a stored one.

## Consequences

- A user's fact can stay current beside a contradicting agent fact; resolving that is conflict
  review's job, not invalidation's.
- Menhir depends on the fork's seam (`archolith-graphiti-core`).
- Known gap: the fork's OWN_END branch expires an edge with an inverted or empty window without
  asking the hook.

## Evidence in the repository

- `src/menhir/infrastructure/graphiti_edge_invalidation.py`
- `src/menhir/domain/self_identity.py` (`GATE_APPROVED_HUMAN_SOURCES`)
- `tests/test_edge_invalidation_guard.py`, `tests/test_edge_invalidation_guard_online.py`,
  `tests/test_edge_invalidation_statement_order.py`,
  `tests/test_edge_invalidation_scope_conflicts.py`

## Non-goals

This ADR does not decide how a kept contradiction is resolved, or change admission authority.
