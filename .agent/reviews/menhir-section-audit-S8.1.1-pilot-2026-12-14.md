# Section audit S8.1.1 (Verifier sync, opt-in) - pilot review

Lane: review-lane (Sonnet first pass, unverified)

Finding-ID prefix assigned for this review: `093f1326-6e97-46c8-9b97-17193fecd1ad`.
Note: `section_audit snapshot` generated its own `review_uuid` (`60568510-c3d3-4848-b8e3-96e927598e9a`) in
`record-template.json`; a human must reconcile which UUID the record keeps.

## 1. Scope & pin

- Unit S8.1.1, audits A01 Reachability, A09 Wiring, A11 Tests. Reviewed SHA `c8b67efe` (src identical to main `9972c918`).
- Worktree `.agent/worktrees/menhir-section-audits-p3`, branch `feat/section-audits-p3-pilots`. No file under `src/`, `tests/` or the registry was edited.
- Registry scope (`python -m scripts.section_audit scope S8.1.1`): owns 1 file, watches 10 files, 2 tests, invariants I1-I4, callers_to_inspect = `core/runtime_scheduler.py`, `services/scheduler_tasks_counters.py`.
- Scope enumeration: 11 source files (owns+watches) = 4938 lines, 2 test files = 428 lines, total 13 files / 5366 lines
  (299+356+557+466+262+844+1054+461+421+127+91 = 4938; 191+237 = 428).
- Scratchpad directory (all offline fixtures): `C:/Users/thron/AppData/Local/Temp/claude/s/869715782693/scratchpad/s811/`
  Files, each under that directory: `repro_runtime_wiring.py`, `repro_sync_job.py`, `repro_settings.py`, `mutant_plugin.py`, `run_mutants.py`,
  `run_reorder.py`, `test_s811_flag_fail_after_record.py`, `run_flagfail.py`, `mutants.out`, `record-template.json`.

## 2. Method reached (what was actually read)

Coverage table (row count 13 = enumerated 13):

| File | Lines | Depth |
|---|---|---|
| src/menhir/services/verifier_sync.py (owned) | 299 | read-deep, whole file |
| src/menhir/core/runtime_scheduler.py | 262 | read-deep, whole file |
| src/menhir/services/scheduler_tasks_counters.py | 91 | read-deep, whole file |
| src/menhir/infrastructure/verifier_repository.py | 461 | read-deep, whole file |
| src/menhir/infrastructure/falkor_backend/lifecycle_and_repairs.py | 844 | read-deep lines 255-505 (FalkorVerifierRepository); rest NOT READ (other repositories) |
| src/menhir/services/maintenance_scheduler.py | 421 | read-light: lines 163-178 (fields), 255-330 (`__post_init__` job table); remainder NOT READ |
| src/menhir/services/scheduler_tasks.py | 127 | read-light: lines 50-95; pure re-export facade |
| src/menhir/infrastructure/graph_repository_contracts.py | 1054 | read-light: lines 100-150 (VerifierRepositoryContract), grep for the rest |
| src/menhir/config/feature_flags.py | 356 | read-light: lines 36-50 (the flag row) |
| src/menhir/config/settings_model.py | 557 | grep: lines 180-181 only |
| src/menhir/config/settings_model_env.py | 466 | grep: lines 128-131 only; behaviour proven by `repro_settings.py` |
| tests/test_verifier_sync.py | 237 | read-deep |
| tests/test_cf121_verifier_flag_not_lost.py | 191 | read-deep |

Files read that are neither owned nor watched (see Registry feedback): `core/runtime_init.py` (195-215), `core/backend_runtime_admin_ops.py` (262-280),
`services/maintenance_scheduler_runloop.py` (60-160, 313-360), `services/maintenance_scheduler_jobs.py` (40-90),
`infrastructure/neo4j_backend/factories.py`, `falkor_backend/factories.py`, `infrastructure/graph_backend.py` (100-115, 883-892),
`infrastructure/memory_queries_candidate.py` (170-215), `infrastructure/memory_graph_adapter_views.py`, `domain/recall.py` (130-180),
`services/context_builder.py` (540-565), `services/recall_pipeline_run.py` (440-450), `mcp/formatters_memory.py` (244-262),
`api/routes_handlers.py` (213-245), `api/routes_mutations.py` (144-157), `infrastructure/schema.py` (248-251), `infrastructure/view_embedder.py` (docstring),
tests `test_verifier_currentness.py`, `test_warden_verifier_interactions.py`, `infrastructure/test_verifier_parity_offline.py`,
`infrastructure/test_repository_backend_parity.py` (verifier test only), `test_settings_event_history_runtime.py` (startup harness).
Docs: `.agent/plans/backlog/graph-verifiers.md`, `docs/post-install.md:116`, `.env.example:260`, `.agent/default-off-features.md:29,59-66,160`, `.agent/archive/handoffs/HANDOFF-2026-07-07.md:17-23`.

Offline tests run (all `-p no:cacheprovider`, PYTHONPATH worktree):
- `tests/test_verifier_sync.py tests/test_cf121_verifier_flag_not_lost.py tests/infrastructure/test_verifier_parity_offline.py`: 47 passed.
- `tests/test_verifier_currentness.py tests/test_warden_verifier_interactions.py -k "not real_graph and not legacy_default_silo"`: 80 passed, 4 deselected (the 4 need live Neo4j).
- `tests/infrastructure/test_graph_repository_contracts.py -k verif`: 3 passed.

## 3. Evidence chains per counterexample

Entry in production: `core/runtime_init.py:195-211` returns early for `candidate_readonly` and `settings.benchmark_mode`, and calls
`_start_scheduler(built)` only `if capabilities.enrichment_ready` (also `core/backend_runtime_admin_ops.py:275`, refused in benchmark mode).
"Enabled" is therefore CONDITIONAL on: not benchmark mode, not candidate-readonly, enrichment ready.

Shared chain: `MENHIR_VERIFIER_SYNC_ENABLED` (`config/feature_flags.py:43`, default False) -> `settings_model_env.py:128` `parse_bool_env` -> `MemorySettings.verifier_sync_enabled` (`settings_model.py:180`)
-> `core/runtime_scheduler.py:64` `getattr(settings, "verifier_sync_enabled", False)` -> guard `:67` -> `backend.verifiers()` `:70` -> `VerifierContext` `:71` -> `seed_default_verifiers` `:73`
-> `MaintenanceScheduler(verifier_sync_enabled=..., verifier_sync_interval_s=..., verifier_repo=..., verifier_context=...)` `:152-155`
-> `MaintenanceScheduler.__post_init__` `services/maintenance_scheduler.py:278-279` registers `_jobs["sync_verifiers"]`
-> `maintenance_scheduler_runloop.py:122-123` dispatch -> `maintenance_scheduler_jobs.py:63-69 _make_sync_verifiers` -> `scheduler_tasks_counters.py:65-91 sync_verifiers_job` (`asyncio.to_thread`)
-> `services/verifier_sync.py:131 sync_verifiers`.

Settings parse repro (`repro_settings.py`): `{}` -> False/300.0; `true` -> True; `TRUE`+interval 42 -> True/42.0; `yes` -> True; `tru` -> False.

Runtime repro (`repro_runtime_wiring.py`: real `_start_scheduler`, real `MaintenanceScheduler.__post_init__`; only `start/stop/status_snapshot`, embedder and breaker leaf calls stubbed):

| Arm | `backend.verifiers()` calls | seeded upserts | `scheduler.verifier_repo` | `sync_verifiers` job | outcome |
|---|---|---|---|---|---|
| A disabled, backend present | 0 | 0 | None | no | ok |
| B enabled, backend present | 1 | 3 (= `len(DEFAULT_VERIFIER_SEEDS)`) | repo | yes | ok |
| C enabled, no backend (`graph_adapter` has neither `.backend` nor `.neo4j`) | n/a | n/a | None | no | ok, no log line |
| D enabled, `backend.verifiers()` raises `GraphOperationNotImplemented` | 1 | 0 | n/a | no | `_start_scheduler` RAISES (line 70 is outside the try) |
| E enabled, `upsert_verifier` raises | 1 | 0 | repo | yes | ok, `logger.exception` "Verifier seeding failed" |

Dispatch + result repro (`repro_sync_job.py`: real `MaintenanceScheduler._run_due_jobs` -> `sync_verifiers_job` -> `sync_verifiers`, in-memory repository and counter graph with supersession):

```
pass1 (first observation)         -> {'verifiers': 4, 'refreshed': 3, 'changed': 3, 'beliefs_flagged': 0} success= True
pass2 (unchanged)                 -> {'verifiers': 4, 'refreshed': 3, 'changed': 0, 'beliefs_flagged': 0} success= True
pass3 (counter flag true->false)  -> {'verifiers': 4, 'refreshed': 3, 'changed': 1, 'beliefs_flagged': 0} success= True
pass4 (unchanged, stored 0.0)     -> {'verifiers': 4, 'refreshed': 3, 'changed': 0, 'beliefs_flagged': 0} success= True
probe stamps: ... ('vbad', 'skipped_unknown_kind')
```
The fourth verifier (unknown kind) is a skipped probe, yet the job is recorded `success=True` (see F04). `beliefs_flagged` is 0 because the repro graph has no `REFERENCES` edge (see F01).

Counterexample verdicts:
- DISABLED: no `backend.verifiers()`, no seeding, scheduler gets `verifier_repo=None`, no job (arm A; I1).
- ENABLED WITH backend: seeds 3 bindings, registers the job, job dispatches and runs through the real run loop (arm B + sync_job repro).
- ENABLED WITHOUT backend: no seeding, no repo, no job, silent (arm C; I2). In the shipped runtime this needs `runtime_graph_backend(built)` to return None (`graph_backend.py:883-892`); both shipped adapters carry a backend, so it is a defensive branch (intentional limitation).

Is there a consumer for scheduled results?
- Register: a counter View in silo `agent-status` (hard-wired at `runtime_scheduler.py:73`). Readable through `GET /api/views?namespace=agent-status` (`api/routes_mutations.py:144-157` -> `routes_handlers.py:213`) and `list_counters`/`counter_history`; it also gets a `name_embedding` (`verifier_sync.py:184-189`). LIVE for explicit readers.
- Flags/evidence: LIVE downstream (`infrastructure/memory_queries_candidate.py:21,193` -> `services/recall_pipeline_run.py:445-448,1392-1395` -> `services/scoring_service.py:190-193` -> `services/context_builder.py:551-559`; `mcp/formatters_memory.py:250-257`; `api/routes_recall.py:89-95`; no gating setting). Their input edge `(belief)-[:REFERENCES]->(register)` has no producer in the supported surface (F01).
- Job result: `record_mcp_event(kind="background", operation="scheduler_sync_verifiers", payload=result)` (`maintenance_scheduler_runloop.py:328-334`), counts only.

## 4. Invariants I1-I4

| ID | Code chain (path#symbol) | Existing test that fails if it breaks | Result |
|---|---|---|---|
| I1 disabled -> no seeding, no job | `core/runtime_scheduler.py#_start_scheduler` L64,L67 guard -> no `backend.verifiers()`/`seed_default_verifiers`; `services/maintenance_scheduler.py#MaintenanceScheduler.__post_init__` L278 | Scheduler half: `tests/test_verifier_sync.py::test_scheduler_registers_verifier_job_only_when_enabled_and_repo_present` (mutant S1 caught). Runtime half (no seeding): NONE (R2, R3 survive) | HOLDS (arm A); runtime half untested (F02) |
| I2 enabled, no backend/repo -> no job | `core/runtime_scheduler.py#_start_scheduler` L67 `backend is not None`; `maintenance_scheduler.py#__post_init__` L278 `verifier_repo is not None` | Scheduler half: same test (S2 caught). Runtime half: NONE (R1 survives) | HOLDS (arm C); runtime half untested (F02) |
| I3 failed stamp/record does not lose flag | `services/verifier_sync.py#sync_verifiers` L207-211 flag BEFORE L213-220 `record_counter`, L222 `ensure_verified_edge`, L226 `stamp_verifier` | `tests/test_cf121_verifier_flag_not_lost.py::test_ensure_verified_edge_failure_does_not_lose_the_flag`, `::test_stamp_verifier_failure_does_not_lose_the_flag`, `::test_a_failed_record_leaves_the_change_still_detectable_next_sync`, `::test_the_flag_precedes_the_record_in_call_order` | HOLDS. The reorder mutant M10 is caught ONLY by `test_the_flag_precedes_the_record_in_call_order`; the behavioural tests pass under it (A11) |
| I4 unchanged value -> no flag | `services/verifier_sync.py#sync_verifiers` L182 `changed = not (prev and prev.get("value") is not None and float(prev["value"]) == res.value)`; flag only `if changed` L208 | `tests/test_verifier_sync.py::test_sync_unchanged_value_refreshes_without_flagging`, `tests/test_cf121_verifier_flag_not_lost.py::test_an_unchanged_value_still_flags_nothing` (both use stored `1.0` only) | HOLDS for 1.0 (M2 caught). Stored `0.0` and silo mismatch are NOT pinned by the unit's listed tests (M3, M4 survive the narrow suite) |

## 5. A01 classification table

| Capability | Class | Evidence |
|---|---|---|
| `verifier_sync_enabled` / `MENHIR_VERIFIER_SYNC_ENABLED` | OPT_IN | default False `feature_flags.py:43`, `settings_model.py:180`; env parsed `settings_model_env.py:128`; documented opt-in `docs/post-install.md:116`, `.env.example:260`, `.agent/default-off-features.md:29,59`; repro_settings |
| `seed_default_verifiers` | OPT_IN (+ CONDITIONAL) | sole production caller `runtime_scheduler.py:73`, inside the enable+backend guard; scheduler itself CONDITIONAL on `runtime_init.py:199-211` |
| `sync_verifiers` + job `sync_verifiers` / `sync_verifiers_job` | OPT_IN (+ CONDITIONAL) | sole caller `scheduler_tasks_counters.py:76-82`; registered `maintenance_scheduler.py:278`, dispatched `maintenance_scheduler_runloop.py:122`; run end to end in repro_sync_job; no CLI/MCP/REST entry (searched `scripts`, `client`, `integrations`, `src/menhir/mcp`, `src/menhir/api`) |
| `DEFAULT_EXECUTORS["env_key"]` | OPT_IN | only executor kind; unknown kinds skipped (`verifier_sync.py:154-159`) |
| register write (`record_counter`, `VERIFIED_BY`, `stamp_verifier`/`stamp_probe`) | OPT_IN with LIVE readers | `GET /api/views`, `list_counters`; evidence rows via `candidate_verifier_evidence_cypher` |
| `link_reference` (Neo4j `verifier_repository.py:372`, Falkor `lifecycle_and_repairs.py:417`, contract `graph_repository_contracts.py:128`) | UNWIRED (intended-integration evidence: contract method, both backends, design Fan-in `graph-verifiers.md:185`) | zero callers in `src/`, no `getattr`/string-name dispatch, no MCP/REST/CLI/script entry, graphiti_core has no `REFERENCES`; callers only in tests (`test_falkor_tier2.py:144`, `test_repository_backend_parity.py:224`, `test_verifier_parity_offline.py:358`, `test_verifier_currentness.py:277-352`). The Fan-in section of `.agent/plans/backlog/graph-verifiers.md:185` defines the edge. Not ORPHANED: external raw-Cypher writers cannot be ruled out |
| `flag_referencing_beliefs` | CONDITIONAL on externally written edges | called every changed pass `verifier_sync.py:209`; matches only `(v)<-[:VERIFIED_BY]-(reg)<-[:REFERENCES]-(b)` (`verifier_repository.py:450`; Falkor `lifecycle_and_repairs.py:493-494`) |
| `candidate_verifier_evidence_cypher` | CONDITIONAL on externally written edges | `verifier_repository.py:229`, used at `memory_queries_candidate.py:193` |
| recall/context/REST/MCP consumers of `needs_review`, `verifier_evidence` | LIVE | no gating setting; `test_verifier_currentness.py`, `test_warden_verifier_interactions.py` pass offline |
| `GraphBackend.verifiers()` default | CONDITIONAL | raises `GraphOperationNotImplemented`; `Neo4jBackend` and `FalkorBackend` override; arm D shows startup abort for a hypothetical third backend |

Classes not used: SHADOW, TEST_ONLY (other than `link_reference` callers), BENCH_ONLY (the scheduler is disabled in benchmark mode, `runtime_init.py:199`), SUPERSEDED, ORPHANED, RETIRED (none found). UNKNOWN: whether any external client writes `REFERENCES` by raw Cypher (the 2026-07-07 handoff, `.agent/archive/handoffs/HANDOFF-2026-07-07.md:21`, says sync ran live with 3 seeded verifiers and does not say how beliefs were linked).

## 6. A09 Wiring (setting -> constructed object -> observable change)

Backend-neutral links proven offline: setting parse (repro_settings), `_start_scheduler` construction (arms A-E), job registration (S1/S2 + arms), dispatch and execution (repro_sync_job), seeding (arm B: 3 upserts). Interval threading (`runtime_scheduler.py:153` -> `maintenance_scheduler.py:279`) is untested (R5 survives).

Neo4j: `backend.verifiers()` = `VerifierRepository(self._store)` (`neo4j_backend/factories.py:62-66`); observable changes are verifier nodes (MERGE), register counter, `VERIFIED_BY`, `last_*` stamps. Executed offline against stubs only; live graph tests (`test_verifier_currentness.py::test_real_graph_*`, `test_review_edges_accept_legacy_default_silo`, `test_repository_backend_parity.py`) are NOT RUN.

Falkor: `FalkorVerifierRepository(self._store)` (`falkor_backend/factories.py:66-72`), same shared `MemoryGraphAdapter.record_counter/fetch_counter`. Falkor execution NOT RUN (`redislite`, `falkordb` not installed in the venv). Divergences found by static reading:
1. `_adopt_verifier` (`lifecycle_and_repairs.py:352-415`) rechecks identity (single match), stored key/params, competing peer and edge safety inside the single relabelling write. The Neo4j adopt branch (`verifier_repository.py:328-354`) is a plain `MATCH (v {uuid: $adopt_uuid}) SET ...` with none of those rechecks, and the Neo4j canonical branch (`:326-327`) lacks Falkor's duplicate-UUID check (`lifecycle_and_repairs.py:326-331`). Unresolved: reachable only with legacy unstamped nodes or concurrent seeding (ESCALATE-1).
2. `flag_referencing_beliefs`: Falkor matches `REFERENCES|REFERENCES_REGISTER` (`lifecycle_and_repairs.py:494`); Neo4j matches `REFERENCES` only (`verifier_repository.py:450`); the evidence reader accepts both on both engines (`verifier_repository.py:239`). Likely intentional (legacy Falkor spelling); a Neo4j graph carrying `REFERENCES_REGISTER` gets evidence but never a flag.
3. Timestamps: Neo4j stores `datetime($at)`, Falkor stores the raw ISO string; reader uses `toString(...)`, so evidence text may differ per engine. Unresolved; display only.
4. `candidate_verifier_evidence_cypher` uses a pattern comprehension and bracket property access; whether FalkorDB executes it is not proven offline (`falkor_backend/memory_reads.py:102` shares `fetch_candidate_metadata`). Offline Falkor tests check query text through a stub.
5. Seeding runs on the event-loop thread (`runtime_scheduler.py:73`, blocking store calls in an async function) while neighbours use `asyncio.to_thread`; startup-only.

## 7. A11 Tests (plausible defect: caught or missed)

Method: in-memory source mutations through `mutant_plugin.py` (patches `SourceFileLoader.get_code`; repo untouched). "narrow" = the unit's two listed test files; "wide" = narrow + `test_verifier_currentness`, `test_warden_verifier_interactions`, `test_verifier_parity_offline`, `test_settings_event_history_runtime`, `test_scheduler_lease_wiring` (live-graph tests deselected). Raw output: `mutants.out` in the scratchpad directory. 19 mutant rows below: 17 applied and judged (M10 run separately via `run_reorder.py`), M6 no-op control, D3 inconclusive.

| Mutant (plausible defect) | Invariant | narrow | wide |
|---|---|---|---|
| M1 never flag | I3/I4 | CAUGHT (`test_verifier_sync.py::test_sync_changed_value_records_links_stamps_and_flags`) | CAUGHT |
| M2 flag on every pass | I4 | CAUGHT (`test_sync_unchanged_value_refreshes_without_flagging`) | CAUGHT |
| M3 stored `0.0` treated as "no previous" (false-valued flag re-flags every pass) | I4 | SURVIVED | CAUGHT only by `test_verifier_currentness.py::test_sync_drift_survives_restart_and_reaches_recall_context[false]` (not a listed test) |
| M4 `fetch_counter` reads the call-default silo, `record_counter` writes the binding silo | I4 | SURVIVED (fakes ignore `namespace`) | CAUGHT only by `test_verifier_currentness.py::test_last_success_survives_later_probe_failure_and_restart[unavailable]` |
| M7 ignore a failed `VERIFIED_BY` link | - | CAUGHT | CAUGHT |
| M8 drop the `pending` probe stamp | - | SURVIVED | CAUGHT (currentness) |
| M9 drop the `source_unavailable` stamp | - | SURVIVED | CAUGHT (currentness) |
| M10 restore pre-CF-121 order (record, then flag) | I3 | CAUGHT only by `test_cf121...::test_the_flag_precedes_the_record_in_call_order`; the 3 behavioural CF-121 tests, `test_verifier_sync.py`, currentness and warden all PASS under the mutant | same |
| R1 drop `backend is not None` guard (`runtime_scheduler.py:67`) | I2 | SURVIVED | SURVIVED |
| R2 seed even when the flag is off | I1 | SURVIVED | SURVIVED |
| R3 runtime always passes `verifier_sync_enabled=False` (feature can never run) | wiring | SURVIVED | SURVIVED |
| R4 `verifier_repo` not handed to the scheduler | wiring | SURVIVED | SURVIVED |
| R5 `verifier_sync_interval_s` not threaded | wiring | SURVIVED | SURVIVED |
| R6 seeding call removed | wiring | SURVIVED | SURVIVED |
| S1 scheduler ignores the enable flag | I1 | CAUGHT | CAUGHT |
| S2 scheduler registers job without repo | I2 | CAUGHT | CAUGHT |
| D1 run-loop dispatch name typo (`"sync_verifierz"`): job registered, never executes | wiring | SURVIVED | SURVIVED (`applied=1` confirmed) |
| D3 `_make_sync_verifiers` drops `embed=` | wiring | INCONCLUSIVE: module not loaded by the subset (`applied=0`); no claim | INCONCLUSIVE |
| M6 no-op control | - | SURVIVED (expected) | SURVIVED (expected) |

Supplementary scratch test (`test_s811_flag_fail_after_record.py`): the flag write raises after the new value is durable. Real code: PASS. Pre-CF-121 order: FAIL ("flag lost: change no longer detectable"). The behavioural form of I3 for a failing FLAG write is therefore not in the repo; only the structural order assertion protects it.

Other A11 observations:
- `test_scheduler_registers_verifier_job_only_when_enabled_and_repo_present` (`tests/test_verifier_sync.py:198`) builds `MaintenanceScheduler` directly; the layer the invariants name (`_start_scheduler`) is untested for the flag-on path. `tests/test_settings_event_history_runtime.py:80-127` has the right fake-scheduler harness but pins `verifier_sync_enabled=False` only (`:108,:159,:207,:246`).
- `grep -rn '"sync_verifiers"\|sync_verifiers_job\|_make_sync_verifiers' tests` finds only `test_verifier_sync.py:208-214` (job-table membership); nothing runs the job through `_run_due_jobs`.
- Fakes in `tests/test_verifier_sync.py:84-118` and `tests/test_cf121_verifier_flag_not_lost.py:25-72` ignore the `namespace` argument of `fetch_counter`/`record_counter` and return `None` from `ensure_verified_edge`.
- Falkor parity tests that execute (`test_repository_backend_parity.py`) skip without `redislite`: NOT RUN.

## 8. Findings (classified)

Reachability note (A01): the operator-facing text promises the effect. `.agent/default-off-features.md:59-60` says an enabled verifier that detects drift flags linked beliefs "through ranked recall, compact MCP, REST and context"; `docs/post-install.md:116` and `.env.example:260` say only that sync is opt-in. The design doc `.agent/plans/backlog/graph-verifiers.md:185` (Fan-in) defines `(belief)-[:REFERENCES]->(register)` and the repository contract declares `link_reference` (`graph_repository_contracts.py:128`), but no supported entry point calls it. This matches the UNWIRED profile. The sentence at `graph-verifiers.md:166` ("External/manual graph writers are outside this repository census") sits in the paragraph about the non-transactional write sequence and concurrent writers; it is NOT a statement that links are meant to be created externally, and it is not used as design intent here. The owner may still decide that external linking is the intended model, in which case F01 downgrades to a documented limitation (see its acceptance check).

CONFIRMED
- F01 (A01, A09; Medium/P2, owner may downgrade) No supported producer of `(belief)-[:REFERENCES]->(register)` exists: `link_reference` (`src/menhir/infrastructure/verifier_repository.py:372`, `src/menhir/infrastructure/falkor_backend/lifecycle_and_repairs.py:417`) has no caller in `src/`, so `flag_referencing_beliefs` (`verifier_repository.py:442-461`) and `candidate_verifier_evidence_cypher` (`verifier_repository.py:229`) can never find a belief to flag or annotate through the shipped product, while `.agent/default-off-features.md:59-60` promises the review flag through recall, MCP, REST and context. Verified by repro (`beliefs_flagged: 0`) and a zero-caller search; the consumer code itself is LIVE.
- F02 (A11, A09; Low-Medium/P3) Runtime layer of I1/I2 and the job dispatch are unpinned: mutants R1-R6 and D1 survive. D1 and R3 silently turn the feature off while every listed test stays green.
- F03 (A11; Low/P3) I4 for a false-valued register and for fetch/record silo agreement is not pinned by the unit's listed tests (M3, M4 survive narrow); I3 for a failing flag write is protected only by a structural order assertion (M10).
- F04 (A15, outside the assigned audits; queue to owner; Low/P3) `src/menhir/services/scheduler_tasks_counters.py:83-91` returns counts only and never sets `JOB_FAILED_KEY`, so an all-skipped/unavailable/errored pass is recorded `success=True`; `verifier_sync.py:178-181` (fetch failure), `:169-172` (`source_unavailable`) and `:154-159` (`skipped_unknown_kind`) write no log line (the executor failure at `:165` does).

SUSPECTED (not verified bugs)
- S1 Exceptions from `stamp_probe`, `flag_referencing_beliefs`, `record_counter`, `ensure_verified_edge`, `stamp_verifier` propagate out of the loop and abort the verifiers after the failing one (`verifier_sync.py:161-231`); `list_verifiers` has no ORDER BY, so one persistently failing binding could starve others. This conflicts with the comment at `verifier_sync.py:164` for write-side failures. `tests/test_cf121_verifier_flag_not_lost.py` asserts `pytest.raises(RuntimeError)`, and `tests/test_verifier_sync.py::test_sync_one_broken_executor_does_not_abort_the_rest` covers executor errors only, so propagation of write errors is codified: owner's call. Low.
- S2 `if hasattr(graph_adapter, "fetch_counter")` (`verifier_sync.py:175`) makes `prev=None` for an adapter without it, so every pass flags (I4 break). Latent: the protocol and `MemoryGraphAdapter` provide it. Low.
- S3 `backend.verifiers()` (`runtime_scheduler.py:70`) is outside the try that guards seeding; a backend that does not override it aborts `_start_scheduler` (arm D). Latent: both shipped backends override. Low.
- S4 Falkor/Neo4j divergences in section 6 (items 1, 3, 4).
- S5 Enabled without a backend, or enabled while the scheduler does not start (benchmark/readonly/not enrichment-ready), is silent for this feature. Low (A15).

INTENTIONAL LIMITATION
- Seed silo hard-wired to `agent-status` (`runtime_scheduler.py:73`, `scheduler_tasks_counters.py:70`) with same-silo fences on flag/link/edge (#173): user-silo beliefs cannot be flagged by the seeded verifiers. Documented in `graph-verifiers.md` "Scope verifier identity".
- `REFERENCES|REFERENCES_REGISTER` asymmetry (legacy Falkor spelling).
- Only the `env_key` executor exists; the sync display is the raw config value (`services/erasure_fence_registry.py:225-227` classifies it exempt from erasure).
- Public `MaintenanceScheduler(verifier_sync_enabled=True, verifier_repo=<repo>, verifier_context=None)` registers a job that would fail per verifier; the runtime always passes a context.
- Toggling the flag needs a restart (`_start_scheduler` returns early for an existing scheduler, `runtime_scheduler.py:24-28`).

REJECTED
- "Disabled by default proves the feature is dead code": rejected. Settings parse, construct, register and dispatch correctly when enabled (arm B, repro_sync_job).
- "Enabled with no backend crashes startup": rejected for the shipped runtime (arm C passes; the guard exists but is untested).
- "Flag-before-record can leave beliefs flagged though the register did not change": true but the documented fail-safe direction (`verifier_sync.py:204-206`), not a defect.

ESCALATE (concurrency / persistence ordering; not fully traced, no severity assigned)
- ESCALATE-1 `upsert_verifier` is a phase-1 read (`select_verifier_candidate`) then `MERGE (v:Entity {is_verifier:true, verifier_key, namespace})` (`verifier_repository.py:296-352`). No uniqueness constraint was found (`grep -rn "CONSTRAINT" src` filtered for verifier gives none; only `entity_is_verifier_idx`, `infrastructure/schema.py:251`). Seeding runs before lease acquisition (`runtime_scheduler.py:73` vs `scheduler.start()` `:176`), so two processes may seed concurrently; the next seed would raise "ambiguous canonical verifier bindings" (swallowed at `:74-75`) and sync would process both nodes. Not reproduced (needs a live graph).
- ESCALATE-2 Register supersession creates a new register uuid per value change; flag-before-record depends on older registers keeping `VERIFIED_BY` edges to reach linked beliefs. Offline fakes model this but a live graph was not run (`test_real_graph_verifier_namespace_and_review_projection` NOT RUN).

## 9. Issue drafts (do not file)

### 093f1326-6e97-46c8-9b97-17193fecd1ad/F01
- Primary unit S8.1.1. Related: `services/recall_pipeline_run.py` is watched by S3.5.1 (scalar authority, not a verifier unit); the rest of the consumer chain (`memory_queries_candidate.py`, `context_builder.py`, `scoring_service.py`, `mcp/formatters_memory.py`, `api/routes_recall.py`) has no verifier-owning unit in the registry (only S1.3.5, S3.5.1, S8.1.1 exist). A codes: A01, A09. Reviewed SHA `c8b67efe`.
- Trigger: operator sets `MENHIR_VERIFIER_SYNC_ENABLED=true` expecting stale prose to be flagged after a config drift.
- Observed: the sync maintains `menhir-config.*` registers, but `flag_referencing_beliefs` (`src/menhir/infrastructure/verifier_repository.py:442-461`, `src/menhir/infrastructure/falkor_backend/lifecycle_and_repairs.py:488-505`) and `candidate_verifier_evidence_cypher` (`verifier_repository.py:229`) traverse only `(belief)-[:REFERENCES]->(register)`, and `link_reference` (`verifier_repository.py:372`, `lifecycle_and_repairs.py:417`) has no caller in `src/`. `beliefs_flagged` is always 0 unless an external writer adds the edge. `.agent/default-off-features.md:59-60` says "linked same-namespace non-derived Entity beliefs retain a review flag" without saying who creates the link; `docs/post-install.md:116` and `.env.example:260` say nothing about it.
- Expected: either a supported way to link a belief to a register, or documentation that states links are external and names the `agent-status` silo.
- Impact: Medium. An operator can enable sync, see the documented review flag never appear, and have no way to make it appear through a supported path. User-silo beliefs are also excluded by the same-silo fence because the seeded verifiers live in `agent-status`.
- Evidence: `grep -rn "link_reference" src` (definitions and contract only); repro_sync_job `beliefs_flagged: 0`; design doc `.agent/plans/backlog/graph-verifiers.md:185` (Fan-in); promise at `.agent/default-off-features.md:59-60`.
- Acceptance check (either): (a) a supported linking entry point exists and a test enables sync through `_start_scheduler`, changes the env value, runs `_run_due_jobs`, and asserts the linked belief gets `needs_review` and surfaces in a recall/context call; or (b) the owner records an explicit decision that links are external, in `docs/post-install.md` and `.agent/default-off-features.md`, naming the `agent-status` silo, and F01 is closed as a documented limitation.

### 093f1326-6e97-46c8-9b97-17193fecd1ad/F02
- Primary S8.1.1; related: none in the registry (`maintenance_scheduler_runloop.py` and `runtime_init.py` have no owning unit, listed only in `.agent/audit/baseline.json`). A codes: A11, A09. SHA `c8b67efe`.
- Trigger: a refactor changes `src/menhir/core/runtime_scheduler.py:64-75,152-155` or `src/menhir/services/maintenance_scheduler_runloop.py:122`.
- Observed: seven mutants survive all listed and neighbouring offline tests: R1 (backend guard dropped), R2 (seed while disabled), R3 (job never enabled), R4 (repo not passed), R5 (interval not threaded), R6 (seeding removed), D1 (`"sync_verifierz"` dispatch typo: registered, never runs).
- Expected: tests that drive `_start_scheduler` with the flag on/off/no-backend and run `sync_verifiers` through `_run_due_jobs`.
- Impact: the opt-in feature can be silently disabled or enabled by a refactor with a green suite; I1/I2 are only half-pinned.
- Evidence: `mutants.out` (scratchpad directory above); fake-scheduler harness already exists at `tests/test_settings_event_history_runtime.py:80-127`.
- Acceptance check: with the new tests, each of R1-R6 and D1 makes at least one test fail.

### 093f1326-6e97-46c8-9b97-17193fecd1ad/F03
- Primary S8.1.1; related: none. A code: A11. SHA `c8b67efe`.
- Trigger: a change to the `changed` computation (`src/menhir/services/verifier_sync.py:182`), to the `fetch_counter` namespace argument (`:177`), or to the flag/record order (`:207-220`).
- Observed: `tests/test_verifier_sync.py` and `tests/test_cf121_verifier_flag_not_lost.py` never test an unchanged stored `0.0`, and their fakes ignore `namespace`; mutants M3 and M4 survive them and are caught only by `tests/test_verifier_currentness.py`, which the unit does not list. The pre-CF-121 order (M10) is caught by one structural test only; a failing flag write after a durable record is untested (scratch test shows the lost flag).
- Expected: the unit's own tests pin I4 for `0.0` and silo agreement, and I3 behaviourally for a failing flag write.
- Impact: Low; coverage exists in an unlisted file or is structural only.
- Evidence: `mutants.out`, `test_s811_flag_fail_after_record.py` (scratchpad directory above).
- Acceptance check: the scratch test (adopted into `tests/test_cf121_verifier_flag_not_lost.py`) passes on current code and fails under M10; new owned tests fail under M3 and M4.

### 093f1326-6e97-46c8-9b97-17193fecd1ad/F04 (A15, outside assigned audits; queue to unit owner)
- Primary S8.1.1; related: none. A code: A15 (observability), outside this review's audits. SHA `c8b67efe`.
- Trigger: sync runs while every verifier is skipped (unknown kind), unavailable, or fails its stored-register read.
- Observed: `src/menhir/services/scheduler_tasks_counters.py:83-91` returns counts only and never sets `JOB_FAILED_KEY`; with 1 of 4 verifiers unknown-kind the pass is `success=True` (repro_sync_job). `src/menhir/services/verifier_sync.py:178-181`, `:169-172`, `:154-159` log nothing.
- Expected: per-status counts in the summary and a failure marker or log line when no verifier refreshed.
- Impact: Low; an operator cannot tell failure from legitimate absence in the background-event stream.
- Acceptance check: a job run in which every verifier errors is recorded `success=False` or logs a warning with status counts.

## 10. Registry feedback (did `scope S8.1.1` point at the right code?)

Partly. Owned file, entry points, tests and the two callers are right and `scope` reached the settings/scheduler/repository chain quickly. Only three units exist (S1.3.5, S3.5.1, S8.1.1); every other file is in `.agent/audit/baseline.json` without an owner. Gaps for a fresh reviewer:
- Needed but neither owned nor watched: `services/maintenance_scheduler_runloop.py` (dispatch `:122`), `services/maintenance_scheduler_jobs.py` (`_make_sync_verifiers`, embed wiring), `core/runtime_init.py` (the gate that decides whether the scheduler starts), `infrastructure/neo4j_backend/factories.py` and `falkor_backend/factories.py` (`verifiers()`), `infrastructure/graph_backend.py`, and the consumer side: `infrastructure/memory_queries_candidate.py`, `domain/recall.py`, `services/recall_pipeline_run.py` (watched only by S3.5.1), `services/scoring_service.py`, `services/context_builder.py`, `mcp/formatters_memory.py`, `api/routes_recall.py`, `api/routes_handlers.py`, `api/routes_mutations.py` (`/api/views`).
- Needed tests not listed: `tests/test_verifier_currentness.py`, `tests/test_warden_verifier_interactions.py`, `tests/infrastructure/test_verifier_parity_offline.py`, `tests/infrastructure/test_repository_backend_parity.py`, `tests/test_settings_event_history_runtime.py` (harness for `_start_scheduler`).
- Docs needed but not referenced by the unit: `.agent/plans/backlog/graph-verifiers.md`, `.agent/default-off-features.md`, `docs/post-install.md`.
- Watched but irrelevant or thin: `services/scheduler_tasks.py` (re-export facade), `config/settings_model.py` and `settings_model_env.py` (two lines each), `config/feature_flags.py` (one row), `graph_repository_contracts.py` (one protocol of 1054 lines), `falkor_backend/lifecycle_and_repairs.py` (only `FalkorVerifierRepository`, about 250 of 844 lines). The assignment text names `core/runtime.py`; the real code is `core/runtime_scheduler.py` (watched, correct).
- Invariant wording: I1 and I2 each bundle two layers (runtime guard and scheduler guard); only the scheduler layer has a test. No invariant covers the consumer edge (F01) or ordering relative to lease acquisition.
- `callers_to_inspect` listed the right two files and missed the run-loop dispatch.
- The snapshot's generated `review_uuid` differs from the assigned finding prefix.

## 11. Tests run / NOT RUN

Run (offline): `test_verifier_sync` + `test_cf121` + `test_verifier_parity_offline` (47 passed); `test_verifier_currentness` + `test_warden_verifier_interactions` with live-graph tests deselected (80 passed, 4 deselected); contracts verifier subset (3 passed); 19 mutant rows (17 judged) in two suites (`mutants.out`) plus `run_reorder.py` for M10; `run_flagfail.py`; three repro scripts.
NOT RUN: `tests/test_verifier_currentness.py::test_real_graph_verifier_namespace_and_review_projection`, `::test_review_edges_accept_legacy_default_silo[*]` (live Neo4j); `tests/infrastructure/test_repository_backend_parity.py` verifier tests and `test_falkor_tier2.py` verifier tests (live Neo4j and FalkorDBLite; `redislite`/`falkordb` not installed); any real FalkorDB execution of `candidate_verifier_evidence_cypher`; scheduler lease behaviour; concurrent seeding (ESCALATE-1); full suite and E2E (CI only).

## 12. Proposed verdicts

- A01 Reachability: **fail** - the setting-to-sync chain is OPT_IN/CONDITIONAL and runs end to end offline, but `link_reference` is UNWIRED and the documented flag/evidence effect is unreachable in the product (F01); the owner may downgrade to a documented limitation.
- A09 Wiring: **blocked** - setting -> scheduler -> job -> sync proven offline for the runtime layer; Falkor and live-Neo4j observable changes were not executed (static divergences listed); no defect in the proven links.
- A11 Tests: **fail** - seven wiring mutants (R1-R6, D1) and the I4 `0.0`/silo mutants (M3, M4) survive the unit's own tests, and I3 for a failing flag write rests on one structural test (F02, F03).

Review confidence: about 60/100. Strong on the setting-to-job chain, the producer search and the mutation evidence; weak on Falkor behaviour and any live-graph claim; `maintenance_scheduler.py`, `lifecycle_and_repairs.py` and the large settings/contract files only partly read.

## 13. Record template (`record-template.json` in the scratchpad directory, saved unmodified)

Fields a human must complete: `reviewer` (empty); `verdicts[].verdict` and `notes` for A01, A09, A11 (all `not_run`); `findings` (empty; add F01-F04 with IDs, severity, status); `unknowns` (empty; add the UNKNOWN reachability item, Falkor execution, ESCALATE-1/2, D3); `evidence.test_results`, `evidence.configurations`, `evidence.contracts_checked` (all empty); `linked_review_path` (null; this file); `end_to_end_path` (null; E05 is the natural path); `scope_notes`; `review_uuid` (generated `60568510-c3d3-4848-b8e3-96e927598e9a`, differs from the assigned `093f1326-...`; decide which is canonical). `prior_review_uuid` and `supersedes_review_uuid` stay null (first review).
