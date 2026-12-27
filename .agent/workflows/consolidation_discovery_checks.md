---
description: Read-only parity checks for the TurnEvidence discovery and consolidation scope boundary
---

# Consolidation discovery and scope

Run `python -m pytest -q tests/test_consolidation_discovery_read_contract.py`.
The test calls the Neo4j and Falkor repository read entry points with a
query recorder, not with a database. It checks emitted clauses, bindings
and result shaping with synthetic rows. The recorder returns pre-shaped rows:
it cannot show which rows real engines would select, actual count totals,
page traversal, worker execution or lease behavior.

## Keep the three keys separate

- **Discovery:** Counter, scalar and counting dirty reads group known default
  spellings under one logical `default` grouping key before the result
  limit. For historical TurnEvidence, this projection also includes a
  missing namespace stamp and does not consult `group_id`. That exception
  is not a rule for resolving ownership on arbitrary nodes. The old counter
  `ConsolidationWatermark` joins the logical name; it is not a scalar or
  counting cursor. This check does not verify watermark uniqueness in a
  store. The scalar/counting dirty scans instead use the raw
  namespace for each watermark lookup and group the result afterward. One
  exception: FalkorDB's counting reads look an empty namespace up under
  `::nul::null` and leave out a name that begins or ends with a space, tab
  or line break, because its server stops when such a key is stored (#1787).
  See Neo4j [counter reads](../../src/menhir/infrastructure/turn_evidence_repository_record.py),
  [scalar/counting query templates](../../src/menhir/infrastructure/turn_evidence_repository_core.py)
  and the [Falkor equivalents](../../src/menhir/infrastructure/falkor_backend/turn_evidence.py).
- **Scoped input:** `namespace_spellings`, `tenant_scope_params` and
  `tenant_scope_cypher` in
  [domain/namespace.py](../../src/menhir/domain/namespace.py) provide the shared
  row-membership guard. The shared helper accepts an unfiltered binding for
  optional readers; these scoped TurnEvidence loaders bind a concrete namespace.
  Membership
  uses the stamp first and falls back to the group: the default scope binds
  both strings and covers the historical TurnEvidence rows with both scope
  fields missing. Scalar/counting batches choose the cursor partition from
  each row's raw stamp, not the passed `keys` list or the logical discovery
  name. Falkor substitutes `::nul::null` for Neo4j's NUL sentinel on these
  historical rows. Counting also checks the same partition's scalar cursor
  and version. Both cursor queries order by `(recorded_at, turn_id)`.
- **Erasure and lease:** The scoped counter input loader adds the shared
  marker and idle-fence predicates in
  [erasure_fence_cypher.py](../../src/menhir/infrastructure/erasure_fence_cypher.py).
  The dirty scans and the scalar/counting batch templates do not apply
  those fragments; this receipt does not verify later publish-time fences.
  The counter loader still returns the newest eligible receive time before
  applying its result limit, not a cursor page. This is separate from the
  counting lease: claim/renew/release take one logical name from the
  caller and bind it exactly as passed on
  `CountingConsolidationWatermark`, not as aliases or cursor keys. On
  FalkorDB an empty name is bound as `default`, and a name that begins or
  ends with a space gets no claim. Renew
  also checks the owner, incarnation and epoch. A dirty result is not
  authorization to write. These checks do not acquire claims or run a sweep.

## Still open before a switch

Both repositories already emit compatible normal dirty queries. This
is evidence about discovery and scoped read bindings, not approval to
change scheduling, cursor storage or lease identity.
Do not widen the pending-decision, flag-sweep or repair selectors independently:
their results feed live work. The pending-decision selectors use a database
limit on distinct raw stamps. [Neo4j](../../src/menhir/infrastructure/count_decision_repository.py)
then normalizes and deduplicates in Python; [Falkor](../../src/menhir/infrastructure/falkor_backend/publication_and_counting.py)
preserves non-null spellings and drops null. Neo4j evaluates the cooldown in
the query; Falkor binds a host-computed cutoff. The named-result probe does
not test what these differences would schedule. The
[counting runner](../../src/menhir/services/counting_consolidation_run.py)
deduplicates override and discovery strings exactly, not by logical scope.
The claim APIs do not canonicalize them either.
[Flag-sweep target discovery](../../src/menhir/infrastructure/turn_evidence_repository_occurrences.py)
can also create missing `CountingFlagState` rows; it is not read-only.
The counted-View subject sweep uses an exact View `group_id` separately from
its scoped assertion arm.

**Decided (#1420):** The shared scheduling boundary is `plan_counting_targets` in
[domain/counting_targets.py](../../src/menhir/domain/counting_targets.py). It emits at most
one logical target per silo under the existing `default` lock key and keeps an omitted
override distinct from an explicit empty list. It is not wired into the counting runner yet.
Before altering scheduled membership, verify it across discovery sources and both
backends. Reconcile parallel cursor or
flag state and the independent counter watermark before changing storage or
lease identity. Validate paging and owned results on disposable Neo4j and
Falkor before rollout. Startup pins, pending episodes, timeline, entity merge
consolidation and the drained cursor/fence migration are separate checks.
