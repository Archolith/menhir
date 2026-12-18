# ADR 0021 — One Logical Default Silo, One Stored Spelling

- **Status:** ACCEPTED (owner's December 15 storage plan, restated as settled 2026-12-18).
  Staged: storage is not cut over yet; every runtime path still reads both spellings.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** [ADR 0005](0005-core-enforced-namespace-isolation.md),
  [ADR 0017](0017-namespaces-organize-not-isolate.md), `src/menhir/domain/namespace.py`,
  [#1400](https://github.com/Archolith/menhir/pull/1400),
  [#1401](https://github.com/Archolith/menhir/pull/1401),
  [#1412](https://github.com/Archolith/menhir/pull/1412),
  [#1416](https://github.com/Archolith/menhir/pull/1416),
  [#1420](https://github.com/Archolith/menhir/pull/1420)

## Context

Menhir's default silo predates namespaces. Graphiti writes its default partition as `group_id ""`,
and that is where all pre-namespace data lives. When namespaces arrived, Menhir named that silo
`default` and started stamping `namespace = "default"` onto new nodes (#170), while
`namespace_to_group_id` still writes `group_id ""`. Older nodes have no `namespace` at all, an
explicit empty namespace is stamped as `""`, and a few scalar Views and watermarks carry
`group_id "default"`. A read-only production census on 2026-12-15 found both spellings live, with
duplicate consolidation cursors for the one silo.

So one silo is stored under several spellings, and every reader, cursor, fence and scheduler has to
agree that they are the same thing. Where they did not, data in the default silo was silently
missed (the A3 namespace fallback, #77) or processed twice under two cursors. The storage plan
that settles this lives at `.agent/plans/menhir-default-namespace-canonicalization.md` in the
workspace, not in this repository; the code cites it by that path.

## Decision drivers

- One silo should have one name and, eventually, one stored form.
- Existing clients must keep working: what they send today has to keep meaning what it means.
- No stored row may become unreachable or be replayed during the move.
- Identity derived from the namespace (TurnEvidence keys, cursors, lock keys) must not change
  under data that already exists.

## Decision

1. **The logical name stays `default`.** Every stored spelling of the default silo (`namespace`
   `"default"`, `""` or absent; `group_id` `""` or `"default"`) denotes the same silo.
   `normalize_namespace`, `effective_memory_namespace` and `silo_key_cypher` decode them to
   `default`; `silo_key_cypher` is also the erasure fence's lock key.
2. **Storage moves to one spelling: an explicitly stored empty string.** The logical name does
   not change. This is a storage decision only.
3. **Reads match both spellings until the move is finished.** `namespace_spellings` and
   `recall_group_ids` read `""` and `"default"` as one silo until writer cutover, legacy data
   reconciliation and read narrowing are all complete. `stamped_namespace` keeps writing
   `"default"` until the writer cutover stage; changing it early would run that stage out of order.
4. **Identity is fixed before storage changes.** TurnEvidence keys hash the raw namespace
   argument, separately from the stored stamp and the logical fence. That contract is pinned by
   byte-exact vectors (#1412), and historical seed candidates for the default silo are `""` and
   `"default"` (#1416). Timeline cursors keep their existing bytes (`timeline_cursor_scope_key`),
   and TurnEvidence keeps one watermark per stored spelling (`turn_evidence_cursor_keys`, #170).
5. **Scheduling counts one silo, not one spelling.** `plan_counting_targets` emits at most one
   logical target per silo under the existing `default` lock key, grouping the stored spellings
   before the batch cap (#1420). It is dormant until wired.
6. **Public input does not change with storage.** Omitted, null and empty namespace keep their
   current meaning on each existing route and tool, and literal `default` stays the explicit,
   portable spelling for clients. The storage change does not require changing what clients mean
   by empty input (#1401).

## Considered alternatives

- **Store the literal `"default"` everywhere instead of `""`.** Not chosen. Graphiti's own default
  partition is `""`, nearly all existing default-silo nodes and every default-silo relationship
  already use it, and the code records `""` as "where all pre-existing menhir data already lives".
  The plan's full comparison is outside this repository.
- **Narrow reads to one spelling now.** Rejected until legacy rows are reconciled: rows still
  stored under the other spelling would drop out of recall, timeline and consolidation.
- **Reinterpret an explicitly empty namespace as `default` on existing public routes.** Not
  adopted. MCP schemas can fill an omitted argument with its `""` default, which makes "left it
  out" and "chose empty" the same request; flipping that in place could change what existing
  clients get back (#1401). See the open decision below.
- **Rename the logical silo.** Not considered necessary: clients already send `default`, and the
  problem is the stored spellings, not the name.

## Consequences

- Until cutover, every query that selects the default silo carries a two-spelling filter, and each
  piece of per-spelling state (cursors, watermarks, flag state, scalar View keys) needs its own
  reconciliation step before reads narrow. `.agent/workflows/consolidation_discovery_checks.md`
  lists the checks that are still separate.
- Several helpers exist only for the move and have no runtime callers yet (`plan_counting_targets`,
  `turn_evidence_historical_namespace_seeds`). They describe the target; they do not change
  behaviour on their own.
- Omission policy is not decided here and stays as it is: an omitted namespace searches every
  namespace for general recall, while the scalar lane still reads the default silo (#1183).
- `delete_namespace('default')` stays refused (#476, 2026-11-11); default-silo data is removed
  by id.

## Open owner decisions

1. **Public blank input.** The plan had a rule to accept an explicitly supplied empty or
   whitespace namespace as `default`. #1401 recommends deferring it, keeping legacy wire behaviour,
   and, if blank input is ever needed, adding an opt-in read contract or a separate scope field
   instead of reinterpreting the existing optional string. This needs the owner's ruling.
2. **Rollout of the remaining stages.** Writer cutover, legacy reconciliation and read narrowing
   each need their own approval and verification on both backends; only the counting preparation
   (#1420) is approved so far.

## Evidence in the repository

- `src/menhir/domain/namespace.py`: `DEFAULT_NAMESPACE`, `normalize_namespace`,
  `namespace_spellings`, `recall_group_ids`, `stamped_namespace`, `namespace_to_group_id`,
  `timeline_cursor_scope_key`, `turn_evidence_cursor_keys`, `silo_key_cypher`,
  `turn_evidence_historical_namespace_seeds`.
- `src/menhir/domain/counting_targets.py` and `tests/domain/test_counting_targets.py` (#1420).
- `.agent/workflows/consolidation_discovery_checks.md` ("Decided (#1420)").
- `.agent/workflows/turn_evidence_identity_checks.md`, `tests/test_turn_evidence_historical_identity.py`
  and `tests/domain/test_turn_evidence_historical_namespace_seeds.py` (#1412, #1416).
- `.agent/reference/default-silo-client-compatibility.md` and
  `tests/test_namespace_client_compatibility.py` (#1400, #1401).

## Non-goals

- Not a tenancy or access decision; see ADR 0017.
- Not a change to omission policy or to the scalar lane's default read.
- Not a migration, rollout or production change; each remaining stage is its own work.
- Not an erase path for the default silo.
