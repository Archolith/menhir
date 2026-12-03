# #726 Phase 1: size, research/wheel split and repeated-mechanism count

Date: 2026-12-03. Pinned to main `495c9360`. Issue: Archolith/menhir#726, Phase 1. This is the
measurement that #727 A0 asks of #726: "physical/source/research/wheel LOC and repeated-semantic-mechanism
count". Phase 2 is the reachability classification, the clone scan and tested deletion and relocation
candidates (#727 A8, P2). It is not done here.

**Reproduce:** run `python .agent/reports/menhir-726-phase1-measure.py out.json` from the repo root of a
clean checkout at the pinned SHA, then `uv build --wheel` for the wheel numbers.

## 1. Size

**Line kinds.** "Physical" counts every line. "Nonblank" drops empty lines. "Code" counts lines
holding a code token, excluding comments and docstrings.

| Tree | Files | Physical | Nonblank | Code |
|---|---:|---:|---:|---:|
| `src/` | 619 | 184,768 | 162,410 | 131,578 |
| `tests/` | 1,186 | 312,626 | 250,265 | 224,412 |
| `scripts/` | 135 | 29,362 | 25,057 | 21,588 |
| other | 15 | 3,172 | 2,760 | 2,556 |

`src/menhir` by subpackage (physical lines):

| Subpackage | Physical lines |
|---|---:|
| infrastructure | 66,799 |
| services | 43,031 |
| domain | 20,395 |
| mcp | 13,580 |
| api | 9,798 |
| explorer | 9,171 |
| core | 7,516 |
| cli | 6,106 |
| snapshot | 4,609 |
| config | 2,510 |
| top-level modules | 1,252 |

Since the 2026-11-20 triage (`e997b3c`), `src/` grew from 581 files to 619.

## 2. The wheel

`uv build --wheel` gives `archolith_menhir-0.3.22`, which contains:
- **619 `.py` files, 184,768 physical lines.** That is exactly `src/`: no file is in one and not the other.
- 28 non-Python files: the Explorer templates and static assets, and the package data.

**So the wheel ships everything in `src/`, including all the research and lab code.** Today, "moved out
of the wheel" means moved out of `src/menhir`, because nothing is excluded at build time.

## 3. Research and lab modules

These are the files named `*_lab*`, `extraction_lab*` and `research_scalar*`: 24 files, 7,556
physical lines. "Live" means reachable from a production entry point in the import graph (see
section 5).

| Group | Files | Physical lines |
|---|---:|---:|
| Live | 6 | 2,243 |
| Used only by scripts or tests | 18 | 5,313 |

**Live modules:**
- `explorer/extraction_lab.py`, `extraction_lab_models.py`, `extraction_lab_prompts.py` and `extraction_lab_scoring.py` (1,101 lines), through the `explorer/app.py` routes.
- `explorer/recall_lab.py` (917 lines).
- `infrastructure/telemetry/event_store_lab_runs.py` (225 lines). This is telemetry storage for lab runs, not an experiment.

**Script- and test-only modules (5,313 lines):**
- 12 `explorer/extraction_lab_*` and `shadow_*_lab` modules.
- The 6 `services/research_scalar_*` modules.
- This matches the triage's 5,317, within 4 lines.
- These are the relocation candidates for #72. Relocating them changes the wheel size, not the repository size.

## 4. Repeated mechanisms

Each row is one concern implemented more than once. The counts cover separate implementations, not
call sites. Sources: the #576 M0 audit
(`.agent/reports/menhir-576-m0-projection-paths-audit-2026-12-02.md`), #239, and checks at this SHA.

| Concern | Count | Implementations |
|---|---:|---|
| Lease, heartbeat and claim ownership | **11** | the 8 in #239, all still present (`graph_operations.renew_owner_heartbeat` now lives in `graph_operations_ownership.py`); plus `ingest_apply_runs` (SQLite run lease and heartbeat), `evidence_publication_intents_cypher` (Neo4j claim lease) and `ViewProjectionRepair` claims (CAS, owner, token, 300 s lease). The projection lifecycle uses a generation CAS with no time lease; it is not counted. |
| View write paths (one per producer) | **5** | the generic lifecycle commit (extensions only); `ScalarStateService` rebuild plus repair receipts (scalar_state and scalar_history); `verifier_sync` → `record_counter`; ingest intake → `record_admission_audit`; the timeline fold (`event_fold` / `windowed_fold`), which is **unreachable** (section 5) |
| Durable repair or replay queues | **5** | `ViewProjectionRepair`, `ScalarProjectionRepair`, `DerivedRederiveRepair`, the saga journal (`graph_operations`), typed-assertion repair stamps |
| Repair passes with their own trigger and bounds | **5** | View repair, typed-assertion repair, source-embedding repair, artifact reconcile, saga reconcile. Only saga reconcile has a routing table. |
| Hand-maintained erasure inventories | **3** | `graph_text_inventory`, telemetry `erasure_inventory`, `erasure_fence_registry.COPIERS` |
| Provenance shapes | **4** | an `episode_uuids` list plus MENTIONS; typed assertion edges; the RELATES_TO `episodes` list; SUPPORTED_BY / ANCHORED_TO |
| Projection contracts | **2** | `ViewKind` (5 built-in) and `ProjectionDefinition` (1 built-in, unwired) |

The mechanism count is the main input to #576 M1-M3 and #239. Line counts alone do not show where
consolidation pays off.

## 5. Import-graph reachability (a first pass, input to Phase 2)

**Method.** An AST import graph over all 619 `src/menhir` modules. It includes:
- function-local imports;
- the parent-package `__init__` modules a submodule pulls in;
- `"menhir.x.y"` and `"menhir.x.y:attr"` string literals;
- package-relative lazy strings such as `".maintenance_scheduler"` in `services/__init__.py`.

The roots are `menhir.main` (the only console script) and every module that can run under
`python -m`: `cli.__main__`, `mcp.server`, `mcp.served_metadata` and `snapshot.extract_worker`.

**Result.** 561 modules are reachable and **58 are not, totalling 12,750 physical and 9,245 code
lines**. The graph errs toward reachable: any string naming a module counts as an edge. So a module
listed as unreached has no static or string route from a root. The only route left is something the
pass cannot see, such as an external caller or a dynamic name built at runtime. This is not yet the
Phase 2 classification; it has no checks of external callers or public API.

The unreached set agrees with findings made independently:

| Unreached modules | Agrees with |
|---|---|
| `services/erasure_veto.py` | #1165 |
| `infrastructure/scalar_projection_materializer.py`, `services/scalar_projection_reconciliation.py` | M0 audit |
| `services/artifact_service.py` | #867 |
| `infrastructure/quantstate_repository.py` | #726 hygiene comment |
| 18 lab and research modules | section 3 |

**Newly found: the timeline fold has no production caller.**
- `services/event_fold.py` (`fold_events_to_timeline`, the only caller of `record_timeline`) is imported only by `services/windowed_fold.py`, and nothing in `src/` imports that one.
- Nothing in `src/` creates `EVENT_HISTORY_ENTRY` edges. Erasure (`memory_queries.py:2659-2716`, `:3249-3262`) and `turn_evidence_repository.py:1043-1056` only read them.
- So timeline Views are written only by tests and the #1160 baselines. The erasure "timeline is reconstructible from typed events" branch can never fire on data Menhir itself writes.
- This corrects the M0 audit, which listed `event_fold.py:55` as the timeline producer without noting that nothing reaches it.

**Other unreached clusters:**

| Cluster | Physical lines | Notes |
|---|---:|---|
| `snapshot/` | 1,539 | `view_root`, `promotion`, `canonical_view`, `snapshot_structure`, `shadow_scan`, and `domain/repo_snapshot`; #540 tracks the rebuild |
| scalar-dependency-evidence | 674 | `domain/scalar_dependency_evidence*` |
| structural scalar composer | 865 | `services/structural_scalar_composer*` |
| fold algebra | 280 | `domain/fold_algebra.py` |
| other single modules | — | `domain/admission.py` (484), `services/subject_export.py` (493), `services/typed_scalar_proposer_reviewer.py` (338), `services/legacy_unmerge_coordinator.py` (295; the triage found script references, so do not label it dead) |

`erasure_fence_registry.py` (292 lines) is unreached by design: it is a lint inventory read by tests.
The full list is in the script's JSON output.

## 6. What Phase 2 still owes (#727 A8)

- **Classify the 58 unreached modules.** Use the categories script-only, test-only, supported
  external API, dynamic/unknown, or unreachable-with-evidence. For each, check external callers and
  the public API, and give a reference trace.
- **Clone scan.** Run a normalized AST or token clone scan (jscpd is not installed; pyscn found 86
  cross-file groups on 2026-11-24, 7 of them filed in #936). Report production clones separately from
  mirrored tests.
- **Reconcile** with #72, #660, #566, #656 and #239.
- **Two totals:** safe deletions, and relocation out of the wheel. Test each candidate on a branch
  with full CI before quoting it.

## Not measured

- **Function-level reachability.** Only modules were checked: a reachable module can still contain
  dead functions.
- **Test duplication.**
- **The `MemoryGraphAdapter` façade method count.** The triage gives 294 methods on 2026-11-20; it was
  not recomputed.
