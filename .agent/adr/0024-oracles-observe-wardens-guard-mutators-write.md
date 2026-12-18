# ADR 0024 — Oracles Observe, Wardens Guard, Only Mutators Write

- **Status:** ACCEPTED retrospectively (2026-12-18). Records the role split stated in
  `domain/warden.py` and followed by the recall assertion pipeline. The warden gate,
  contradiction interrupt and oracle ranking are always on (retired flags, #168 and #172).
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `src/menhir/domain/warden.py`, `src/menhir/domain/oracles.py`,
  `src/menhir/services/assertion_pipeline.py`,
  [ADR 0009](0009-source-bound-admission-authority.md),
  [ADR 0025](0025-view-authority-six-gates.md)

## Context

Recall decides more than ranking. A retrieved memory can be current, historical, in conflict,
out of scope, or part of an unproductive loop, and each of those calls for a different
treatment before it reaches the agent's current-truth context. If the code that scores a
candidate can also hide it, or the code that hides it can also change the graph, a ranking
change can quietly become a data change.

The code names three roles for this. Only two have types; the third is a boundary.

## Decision drivers

- Scoring, gating and writing should be testable alone, and a reader should be able to tell
  from a component's role whether it can change stored memory.
- When several guards disagree, the safest verdict must win, and every verdict must stay
  visible for explanation.
- Each guard should own one axis, so a signal is not applied twice.

## Decision

1. **An Oracle observes.** It returns a score or signal over a candidate and is read-only. The
   read-only rule is structural: candidate metadata is wrapped in a read-only mapping
   (`domain/oracles.py`). Oracles compose through a combiner that ranks.
2. **A Warden guards.** It returns one of ADMIT, FLAG, ATTENUATE or REFUSE for whether a
   candidate may enter the agent's current-truth context. It does not score and does not write.
   Current wardens: `ExhaustionWarden`, `ScopeWarden`, `OracleAdmissionWarden`,
   `ContradictionWarden`, plus the `temporal_assertion_verdict` rule.
3. **The strictest verdict wins.** `WardenChain` picks REFUSE over ATTENUATE over FLAG over
   ADMIT, multiplies ATTENUATE factors, and keeps every contributing verdict for
   explainability.
4. **Wardens own disjoint axes.** Each reads the one shared snapshot for its own axis (scope,
   currentness and conflict, contradiction, exhaustion) so no signal is double-applied
   (`services/assertion_pipeline.py`).
5. **Only a Mutator writes.** "Mutator" names the persistence boundary, not a class: no Oracle
   or Warden may change stored memory. A refusal hides a candidate from this recall; it never
   retires, invalidates or deletes it.

## Considered alternatives

### Let ranking also filter (one scoring function with thresholds)

Not chosen. A threshold buried in a score cannot say why a memory was kept out, and cannot
apply "most restrictive wins" across independent concerns.

### Let a guard repair what it finds (for example, end a contradicted fact)

Not chosen. Recall would then write on read, and a recall-time judgement would become a
durable change. Writes go through the write path and its own admission rules (ADR 0009).

## Consequences

- A new recall concern is added as a Warden on its own axis, not as a score tweak.
- A Warden verdict is per recall; the same memory can be admitted for one query and flagged
  for another.
- Because Mutator is only a role name, nothing in the type system stops an Oracle or Warden
  module from importing a writer. The boundary is kept by review and by the read-only
  candidate wrapper, not by a type.

## Evidence in the repository

- `src/menhir/domain/warden.py` (module docstring, `WardenDecision`, `WardenChain`)
- `src/menhir/domain/oracles.py`
- `src/menhir/services/assertion_pipeline.py`
- `src/menhir/config/feature_flags.py` (`RETIRED`: `frontier_warden_gate`,
  `frontier_contradiction_interrupt`, `frontier_oracle_ranking`)

## Non-goals

This ADR does not define write-side admission (ADR 0009), decide when a typed View may
override a fact (ADR 0025), or require a concrete Mutator type.
