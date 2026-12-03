# #576 M0 audit: projection, lifecycle, worker, repair, provenance and erasure paths

Date: 2026-12-02. Base: main `221622b8`. Issue: Archolith/menhir#576, M0 ("Document existing
projection, lifecycle, worker, repair, provenance, and erasure paths"). The other half of M0,
regression tests, is done in #1160 (`tests/view_baselines/`).

Method: three read-only code traces, one per area, with the load-bearing claims re-checked against
the code by hand (each is marked **checked**). Paths are under `src/menhir/`; line numbers are at
`221622b8` and will drift. "Inferred" marks anything not traced end to end.

## Summary

- There are **two projection notions that are not unified**. A `ViewKind` is the storage and read
  contract for each of the five built-in kinds. A `ProjectionDefinition` is the lifecycle contract;
  only one built-in exists (`typed_scalar.current_state`), and its lifecycle materializer is not
  wired in production. Live scalar Views are written by `ScalarStateService` rebuilds and the repair
  queue instead.
- The **projection lifecycle is generic and complete**: versioned definitions, per-target
  generations, compare-and-set commit, held (retained) and quarantined work, an upgrade resolver and
  an operator CLI. **Only extension projections use it.**
- **Repair is hard-wired**. There is no repair-handler registry. View repair dispatches on kind
  names, runs only inside the scalar consolidation pass, and cannot rebuild counter, timeline or
  admission_audit.
- **Provenance has a different shape per kind**: a uuid list, MENTIONS edges, typed edges or
  SUPPORTED_BY. There is no `EvidenceRef`.
- **Erasure is a complete, journaled saga**, but its dependent-View discovery and its text
  inventories are hard-coded Cypher and Python tables. A third-party projection is retired by
  erasure only if it looks like a built-in View, and it can never be rebuilt by that path.

## 1. Projections

**ViewKind** (`infrastructure/view_models.py:122`). It defines the key discriminator, the
signature, the write and read fields, LWW, keyword indexing and audience stamps.

| Kind | Discriminator | Signature | Audience | Producer |
|---|---|---|---|---|
| counter | counter name | value | RECALL | `record_counter` ← `services/verifier_sync.py:213` |
| timeline | constant | hash of entries | OPERATOR | `record_timeline` ← `services/event_fold.py:55`, **unreachable from any entry point** (correction from #726 Phase 1: `event_fold` is imported only by the unreached `windowed_fold`, and nothing creates `EVENT_HISTORY_ENTRY`) |
| admission_audit | constant | `verdict_id` | OPERATOR | `record_admission_audit` ← `services/ingest_intake.py:436` |
| scalar_state | `ss_`+sha1(slot) | `value\|valid_at` | RECALL | `ScalarStateService.rebuild_scalar_state` |
| scalar_history | `sh_`+sha1(slot) | caller `history_signature` | RECALL | `rebuild_scalar_history` |

- **Registration.**
  - The built-ins are `ViewWriteRepositoryMixin.KINDS` (`infrastructure/view_write_repository.py:70`).
  - `resolve_view_kinds` (`infrastructure/view_kind_registry.py:9-22`) **replaces** the built-ins
    when `kinds` is passed; it does not merge (**checked**).
  - `RuntimeExtensions` (`extensions.py:51-96`) adds extension kinds on top of the built-ins. It
    rejects duplicates and requires `view_kind.name == definition.output_view_kind`.
- **ProjectionDefinition** (`domain/projection.py:114`). It holds an id, a version, the input
  assertion types, the output ViewKind, resolvers and a pure fold.
  - The only built-in is `SCALAR_STATE_PROJECTION` (`services/scalar_projection_definition.py:106`).
  - counter, timeline, admission_audit and scalar_history have none.
  - `ProjectionExtension` (`extensions.py:29`) pairs a definition, a ViewKind and a materializer.
- **Write path.** All writes go through `ViewWriteRepositoryMixin.record` → `_write_version`
  (`view_write_repository.py:233-640`). Each write takes one of these paths:
  - **Same signature:** provenance is refreshed in place.
  - **Older LWW write:** returns `stale_skipped`.
  - **Different signature:** one statement locks the namespace fence, compare-and-sets the current
    node, checks evidence (finalized, not quarantined, same fence generation), supersedes the old
    node (`view_current=false`, `superseded_by`, `expired_at`) and creates the new one with
    SUPERSEDES and MENTIONS edges.
  - **scalar_state only:** the unique property `ss_view_key_current` is handed over, and a
    constraint race converges as `deduped`.
- **Built-in scalar lifecycle is unwired.**
  - `ScalarStateProjectionMaterializer` and `ScalarProjectionReconciler` have no reference in
    `src/` outside their own modules (**checked**).
  - `services/scalar_projection_reconciliation.py` says the legacy rebuild "remains available"; in
    practice it is the only live path.
- **Reads.**
  - `_fetch_current` (`scalar_view_repository.py`) returns the current View with a
    `recall_eligible` flag.
  - `list_views` (`view_query_repository.py`) applies recall visibility by default.
  - Recall visibility (`domain/recall_visibility.py:79-109`) requires a FACT with RECALL audience
    that is current and not retired, whose `episode_uuids` exactly equal its live incoming MENTIONS.
  - `get_scalar_view_items` → `services/scalar_view_items.py`.

## 2. Projection lifecycle

These are Neo4j sidecar nodes (`infrastructure/projection_lifecycle_repository_schema.py`):
`ProjectionDefinitionState`, `ProjectionWorkState` (keyed by hash(definition id, target)),
`ProjectionDerivationReceipt` and `ProjectionPreparationReport`.

**States.** These are Cypher predicates; the code has no state enum.

| State | Meaning |
|---|---|
| dirty | `generation > applied_generation` |
| certified | `applied == generation` |
| held (retained) | `review_*` set |
| quarantined | `quarantine_generation == generation` |

**Transitions.**
- `dirty_targets` takes a target to **dirty**, and `retire_targets` does the same with
  `target_present=false`.
- `commit` (`..._reads.py:517-670`) runs one transaction:
  - it checks the definition version, the token identity, the generation and presence, that the
    row is not quarantined and not already applied;
  - it runs the materializer;
  - it writes the receipt and certification under the same generation guard.

  On success the row is **certified**. A mismatch rolls back the View write too.
- `publish_definition` with a higher version requeues certified work. Pending work at the old
  version becomes **held** (#725 D5).
- Held work is resolved by `RetainedWorkResolver` (`services/projection_upgrade.py:151-286`,
  actions `migrate` and `retire`) or by the operator (`services/projection_operator.py`,
  `cli/projection_ops.py`).
- A corrupt token read makes the row **quarantined**. A new write is the only way out.

**Other properties.**
- Stale-writer protection is the generation compare-and-set plus the row lock. There is no time
  lease.
- `assess_freshness` returns one of `fresh`, `stale` or `unavailable`, each with reasons.

**Wiring.**
- `RuntimeExtensions.projection_workers()` covers **extensions only**.
- `core/runtime.py:386-420` publishes the definitions and builds a resolver and a
  `ProjectionReconciler` per extension.
- The scheduler gives each one a lane (see 3).
- The lifecycle has **no dependency invalidation** between projections: a definition names input
  assertion types, not input projections.

## 3. Workers and the maintenance scheduler

**Ingest worker** (`services/ingest_worker.py`; defaults in `ingest_service.py:80-84`):
- **Gate:** it claims only while this process holds the scheduler lease.
- **Claim:** a compare-and-set claim (`infrastructure/episode_lifecycle.py:1467-1656`) moves an
  episode PENDING or FAILED → ENRICHING.
- **Lease:** the heartbeat lease runs up to a 10800 s backstop.
- **Failure handling:**
  - a budget cap or open circuit requeues without burning an attempt;
  - a fence veto requeues;
  - anything else is classified into FAILED or a transient requeue.
- **Lease recovery** (`ingest_queue.py:241-307`) runs every 30 s and at startup.
- **No projection or View work runs inline at ingest.** Scalar Views are rebuilt by the
  consolidation job and by repair.

**Maintenance scheduler** (`services/maintenance_scheduler.py:221-295`). There are **19 core jobs**
(**checked**; an earlier note said 14):
- recovery: `recover_stale_leases`, `retry_failed_enrichments`, `observe_queue_health`;
- conflicts (need `lifecycle_service`): `auto_resolve_conflicts`, `confirm_conflicts`,
  `review_unresolved_conflicts`;
- `refresh_structure_graphs`, `sync_experience_counters`, `sync_verifiers` (off by default);
- `repair_source_embeddings`;
- `consolidate_personal_memory` (off by default; this is where scalar/counting consolidation and
  View repair run);
- `consolidate_lifecycle`, `decay_lifecycle`;
- `prune_telemetry_revisions`, `prune_telemetry_tables`;
- erasure: `erasure_twin_compensation`, `erasure_fence_orphans`, `derived_rederive`;
- `sidecar_compaction`.

Wiring in `core/runtime.py:477-530` overrides some of the dataclass defaults.

**Leasing.**
- **Store:** a SQLite lease (`services/scheduler_lease.py`).
- **Takeover:** a forced takeover defers jobs until the displaced owner's lease would have expired
  (CF-241).
- **Cancellation:** each job runs under a monotonic deadline and is cancelled if ownership cannot
  be proven.

**Extension points.**
- Job dispatch is a hard-coded if/elif (`_run_due_jobs`, `:720-820`). There is no add-job API.
- Extensions get only **projection lanes**: `_ProjectionLane` (`:1207`), with its own lease
  `maintenance_scheduler:projection:{id}:v{version}`.
  - `reconcile_projection:{id}` runs every 30 s, batch 100.
  - `resolve_retained_projection:{id}` runs every 5 s while held work exists.
  - The interval and batch are module constants, not settings.

## 4. Repair

There is no repair-handler registry; every path is hard-wired.

| Path | Detects | Fixes | Trigger | Bound |
|---|---|---|---|---|
| View repair (`services/view_projection_repair.py`, `infrastructure/view_projection_repair.py`) | `ViewProjectionRepair` receipts from erasure and `ingest-apply` | scalar_state/history rebuild; timeline, admission_audit and unknown kinds `terminal_not_rebuildable`; counter `failed` | consolidation pass, **only when scalar state is on** (`scheduler_tasks.py:724-731`, **checked**); `ingest-apply` | 25 per pass, 300 s lease, CAS claims |
| Typed-assertion repair (`typed_assertion_repair_repository.py` + `scalar_state_service.repair_orphaned_assertions`) | orphaned and advisory assertions | rebind via merge lineage, fail closed | inside `consolidate_personal_memory` | limit 200; examined rows stamped |
| Source embeddings (`services/source_embedding_repair.py`) | READY/FAILED episodes with no embedding | embed | `repair_source_embeddings`, 300 s | 200 calls, 5 consecutive failures |
| Artifact reconcile (`services/artifact_reconciliation_service.py`) | disk/git vs graph drift | safe actions, digest-checked | startup (audit by default), `cli/artifacts.py` | plan digest |
| Saga reconcile (`saga_reconcile_*`) | PREPARED journal rows | per-`operation_kind` handler table (`saga_reconcile_dispatcher_routing.py:72-110`), the nearest thing to a registry | startup barrier (observe by default), `saga_ops` CLI | needs a held `ReconciliationGate` |

**Lifecycle services** (`services/lifecycle_*.py`): decay, consolidation and conflicts. They do not
touch Views. Decay's `should_delete` is hard-coded `False` (`lifecycle_decay.py:69-80`, hotfix
2026-07-03), so GONE is unreachable (**checked**).

## 5. Provenance

How each derived item points back to its evidence:

| Item | Evidence link |
|---|---|
| Entities and facts | `(:Episodic)-[:MENTIONS]->(:Entity)`; RELATES_TO `episodes` uuid list |
| FACT Views | `episode_uuids` and `supporting_event_count` on the node, plus `(Episodic\|TurnEvidence)-[:MENTIONS]->(view)` drawn by `_link_episodes` (`view_write_repository.py:771-805`). `_resolve_evidence_anchors` (`:140-231`) rewrites an Episodic contributor to its `ADMITTED_ON` TurnEvidence. |
| Scalar and timeline Views | typed edges to assertions: `CURRENT_ANCHOR`, `CONTRIBUTED_TO`, `SUPERSEDED_ANCHOR`, `HISTORY_ENTRY`, `EVENT_HISTORY_ENTRY` (`scalar_view_repository.py`) |
| Typed assertions | polymorphic `episode_uuid` (Episodic uuid or TurnEvidence `turn_id`) |
| Other | `SUPPORTED_BY` → `:Evidence`, `ANCHORED_TO` paths |

**Reads.**
- `get_provenance` → `fetch_node_receipts` (`memory_queries.py:1522-1570`) works on Entities only,
  and **follows only `:Episodic` MENTIONS** (**checked**). TurnEvidence MENTIONS edges, which
  `_link_episodes` writes, are not returned.
- The scalar contributor read (`scalar_view_repository.py:280-329`).
- `get_episode_trace` is queue and telemetry state, not provenance.

**Gaps.**
- There is no `EvidenceRef`.
- `domain/projection.py:59-73` carries `contributor_ids` and `counterevidence_ids` as plain string
  tuples.

## 6. Erasure

`ErasureCoordinator.erase_memory` / `erase_namespace` (`services/erasure_coordinator.py`) is a
journaled cross-store saga (ADR 0006). It runs these steps:
1. **Scope check.**
2. **Expand the targets.** Twins, admitted turns, and evidence projections with their twins.
3. **Prepare.** A `graph_operations` journal row plus `erasure_subjects` rows.
4. **Seal the fence.**
5. **Delete from the graph** (cascade below).
6. **Release the fence.**
7. **Record late subjects.**
8. **Purge the sidecar.** Drain, purge, residual count, WAL checkpoint.
9. **Verify and commit.**

Crash replay rebuilds the purge set from `erasure_subjects`, `ErasureMarker` nodes and
`DerivedRederiveRepair` keys. A late Graphiti twin is compensated
(`services/erasure_compensation.py`, the `erasure_twin_compensation` job).

**Fence.** `EvidenceNamespaceFence` (`infrastructure/erasure_fence.py`) holds `erasure_epoch`,
`erasing_ops` and `generation`, plus a permanent `:ErasureMarker` per closure uuid. The gates are
G-q, G-create, G-copy, G-fenced and G-publish (`services/erasure_fence_registry.py:12-23`).
- The registry is a lint-checked inventory of text writers, not a plugin API.
- `ViewWriteRepositoryMixin._write_version`, `_refresh_fact_provenance` and
  `TypedAssertionWriteMixin.record_assertion` are listed **UNFENCED** (**checked**).

**Views after erasure** (cascade in `memory_queries.py:2606-2840`).
- **Discovery.** Dependent Views are found by `episode_uuids`, `turn_evidence_uuid`, a MENTIONS
  edge or `EVENT_HISTORY_ENTRY`.
- **Retirement.** They are scrubbed and retired (`retired_reason='contributing_evidence_erased'`),
  and a `ViewProjectionRepair` receipt is written for each.
- **Rebuildability.** Only `scalar_state`/`scalar_history` (typed scalar assertions) and `timeline`
  with typed events can be marked reconstructible. Everything else is created
  `terminal_not_rebuildable` (**checked**).
- **Assertions.** Typed assertions are deleted, and a `ScalarProjectionRepair` is merged per
  subject.
- **Watermarks.** Consolidation watermarks for the affected namespaces are dropped.

**Inventories.** `infrastructure/graph_text_inventory.py` and
`infrastructure/telemetry/erasure_inventory.py` are lint-backed tables. Any new derived text
property or sidecar column has to be added to them by hand.

**Other erasure pieces.**
- **Veto.** `services/erasure_veto.py` (`ErasureVeto`) is **not used in production**; it appears
  only in a comment outside its module (**checked**). Sidecar reads use `suppressed_node_uuids`.
- **`EPISODE_NOT_ERASED`** (`infrastructure/cypher.py:360`) gates queue claim, retry and listing.
  It is not a View visibility gate.
- **Evidence projections.** `create_evidence_projection` (`episode_lifecycle.py:1000-1135`) builds
  non-recallable `:Episodic` copies of user turns. Erasure's seal follows turn → projection → twin.
- **`ingest_apply_projections.py` is unrelated to evidence projections.** It is the operator
  scalar-View rebuild (ADR 0011). It requires `--offline-snapshot` because the scalar View writer
  is unfenced.
- **Retire.** `retire_memory` (`memory_queries.py:1788`) is a soft hide that does not invalidate
  Views.

## 7. What #576 M1-M3 can reuse and what is new

| Need | Today |
|---|---|
| M1 `DerivedProjectionDefinition` | `ProjectionDefinition` and `ProjectionExtension` exist; reuse them. They lack input-projection dependencies. |
| M1 typed `EvidenceRef` | New. Provenance is per-kind; uuids are polymorphic; the resolver is private to the View writer. |
| M1 `DerivedProjectionCandidate` | New. `ProjectionMaterialization` is the closest shape. |
| M2 versioning, generations, work tokens, stale-writer protection | Exists and is generic (section 2). |
| M2 dependency invalidation, cycle detection | New. |
| M3 opt-in bounded background lane | Exists for extensions (`_ProjectionLane`). Interval and batch are constants; there is no per-lane enable or budget setting. |
| M3 immutable revisions, atomic current pointer | Supersede-in-place View versions in one statement. scalar_state has a unique current marker; other kinds rely on compare-and-set. |
| M3 repair-handler registry | New. View repair is an if-chain, run only from scalar consolidation. Saga routing (`build_handlers`) is the pattern to copy. |
| Erasure for third-party projections | New. Dependent discovery, rebuildability, text inventories and fence gates are all hard-coded; extension View writers would also be unfenced. |

## Corrections and stale text found

- The **"14 jobs" note is wrong**: there are 19 core jobs plus 1-2 per extension lane.
- **`infrastructure/view_projection_repair.py:3-6` is stale.** It says the repository is not
  registered in the always-on runtime, but `scheduler_tasks.py:724` runs it from consolidation
  (when scalar state is on).
- **`get_provenance` drops TurnEvidence-sourced MENTIONS** (section 5). This is a real gap for
  turn-anchored Views, not just a documentation issue.
- **`ErasureVeto` is dead code** in production.
- **Built-in scalar lifecycle.** `ScalarProjectionReconciler` / `ScalarStateProjectionMaterializer`
  are unwired. Either wire them (that is #727 A3/A4 territory) or mark them experimental.
