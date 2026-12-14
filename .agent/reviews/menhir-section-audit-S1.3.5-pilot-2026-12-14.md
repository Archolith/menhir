# Section audit S1.3.5 (Derived memory reconstruction) - pilot review

Lane: review-lane (Sonnet first pass, unverified)

Finding-ID prefix assigned for this review: `4b7fd77e-2f03-44f7-a0ea-52f874a418b9`.
Note: `section_audit snapshot` generated its own `review_uuid` (`5515bcd1-0ff8-4da2-8791-c509f29201b4`) in
`record-template.json`; a human must reconcile which UUID the record keeps.

## 1. Scope & pin

- Unit S1.3.5, parent S1.3, risk high. Audits A01 Reachability, A05 Recovery, A06 Integrity, A07 Privacy, A14 Memory quality.
  Reviewed SHA `a5a7eb81` (`a5a7eb81c6e50fefc65ee0791a4bafa51ebf9f42`; `src/` identical to main `9972c918`).
- Worktree `.agent/worktrees/menhir-section-audits-p3`, branch `feat/section-audits-p3-pilots`. No file under `src/`, `tests/` or the registry was edited
  (`git status --short src tests` empty at the end). Mutants ran in memory through a pytest plugin; nothing on disk was patched.
- Registry scope (`python -m scripts.section_audit scope S1.3.5`): owns 1 file, watches 7 files, 2 tests, invariants I1-I5,
  callers_to_inspect = `services/scheduler_tasks_telemetry.py`, entry point `derived_rederive.py#run_derived_rederive`.
- Scope enumeration: 8 source files (owns+watches) = 2635 lines, 2 test files = 325 lines, total 10 files / 2960 lines
  (428+92+332+917+156+421+127+162 = 2635; 161+164 = 325).
- Scratchpad directory (all offline fixtures): `C:/Users/thron/AppData/Local/Temp/claude/s/869715782693/scratchpad/s135/`
  Files, each under that directory: `test_s135_job.py`, `test_s135_cypher_capture.py`, `test_s135_extra.py`, `mutant_plugin.py`,
  `run_mutants.py`, `mutants_out.txt`, `cypher_capture.txt`, `leak_results.txt`, `record-template.json`.

## 2. Method reached (what was actually read)

Coverage table (row count 10 = enumerated 10):

| File | Lines | Depth |
|---|---|---|
| src/menhir/services/derived_rederive.py (owned) | 428 | read-deep, whole file |
| src/menhir/infrastructure/memory_queries_rederive.py | 332 | read-deep, whole file |
| src/menhir/services/erasure_coordinator.py | 917 | read whole file; deep on `_erase_and_verify` (378-470), `replay_prepared_row`, `_delete_memory_targets` |
| src/menhir/services/erasure_veto.py | 156 | read-deep, whole file |
| src/menhir/services/maintenance_scheduler.py | 421 | read-light: lines 100-125 (`__all__`), 314-315 (job row), 376-392 (lease); remainder NOT READ |
| src/menhir/services/scheduler_tasks_telemetry.py | 162 | read-light: lines 130-136 (wrapper); remainder NOT READ |
| src/menhir/services/scheduler_tasks.py | 127 | read-light: lines 64, 93; pure re-export facade |
| src/menhir/infrastructure/memory_queries.py | 92 | read whole file; facade composing the mixins |
| tests/test_derived_rederive_unit.py | 161 | read-deep |
| tests/test_erasure_veto.py | 164 | read-deep |

Files read that are neither owned nor watched (see Registry feedback):
- Source: `infrastructure/memory_queries_derived.py` (erasure scrub Cypher + repair MERGEs, 1-444; essential), `infrastructure/memory_queries_core.py`
  (namespace-erase predicate, `MemoryQueryBase`), `infrastructure/memory_queries_namespace_erase.py` (grep + 236-272), `infrastructure/memory_queries_erasure.py` (grep),
  `infrastructure/erasure_fence.py` (marker, seal, release), `infrastructure/erasure_subjects.py` (305), `infrastructure/cypher_dialect.py`,
  `infrastructure/neo4j_backend/pending_reads.py`, `neo4j_backend/memory_reads.py`, `neo4j_backend/backend_reads.py` (93-127), `infrastructure/falkor_backend/reads_provenance.py`,
  `falkor_backend/memory_reads.py`, `infrastructure/memory_graph_adapter_memory_queries.py`, `infrastructure/graph_backend.py` (503-508),
  `infrastructure/llm.py` (119-267, 394-457), `infrastructure/openai_rate_limit.py`, `infrastructure/circuit_breaker.py` (97-130),
  `infrastructure/neo4j.py` (execute logging, 405-436, 492-512), `infrastructure/falkor.py` (248-266 only), `infrastructure/telemetry/recall_store_archive.py` (55-95),
  `infrastructure/graph_text_inventory.py`, `infrastructure/anchored_time_persist.py`, `infrastructure/cypher.py` (331, 360-368, 411-416, 488-490),
  `services/maintenance_scheduler_runloop.py` (152-163, 313-420), `services/erasure_fence_registry.py` (header, 198-206), `services/subject_export.py` (comment),
  `core/runtime_init.py` (46-52, 155-192), `core/runtime_scheduler.py` (100-182), `core/bootstrap.py:64`, `infrastructure/graphiti_client_search.py:38`.
- Tests: `tests/test_derived_rederive_874.py`, `tests/test_derived_rederive_1005.py` (read-deep), `tests/infrastructure/test_derived_erasure_dialect.py`,
  `tests/test_erasure_rederive_online.py`, `tests/test_derived_rederive_1005_live.py`, `tests/test_derived_rederive_defer_live.py`,
  `tests/test_erasure_derived_cleanup.py`, `tests/test_erasure_inflight_race.py` (names and docstrings only for the online ones).
- Docs: `.agent/adr/0006-recoverable-sagas-for-cross-store-mutations.md`, `.agent/reports/menhir-576-m0-projection-paths-audit-2026-12-02.md`,
  `.agent/reports/menhir-726-phase1-measurement-2026-12-03.md`, `.agent/data_models.md` (530-575), `.agent/CHANGELOG.md` (hit only),
  `.agent/audit/units/S1.3.5.json`, `.agent/audit/README.md`, `.agent/plans/menhir-section-audits-2026-12-11.md`.

Offline tests run (all `-p no:cacheprovider`, PYTHONPATH worktree):
- `tests/test_derived_rederive_unit.py tests/test_erasure_veto.py tests/test_derived_rederive_874.py tests/test_derived_rederive_1005.py tests/infrastructure/test_derived_erasure_dialect.py`
  plus the five online files (`test_erasure_derived_cleanup`, `test_erasure_inflight_race`, `test_erasure_rederive_online`, `test_derived_rederive_1005_live`, `test_derived_rederive_defer_live`):
  85 passed, 43 skipped ("online tests are disabled by default"). The 43 skips are NOT RUN, and include the live counterexample tests for (a), (c), (d).
- My own fixtures (section 3): `test_s135_job.py` 15 passed, `test_s135_cypher_capture.py` 1 passed, `test_s135_extra.py` 2 passed.

## 3. Evidence chains per counterexample

Honesty labels used below: MOCKED = ran against the in-memory `Graph` fake in `test_s135_job.py`, which mirrors what the Cypher says; QUERY-TEXT = real
`MemoryQueryRepository` / `DerivedRederiveMixin` code ran against a stub executor (`test_s135_cypher_capture.py`; both Neo4j and Falkor dialects) and I asserted on the Cypher text;
READ-ONLY = proven only by reading Cypher or code; NOT RUN = needs a live Neo4j or Falkor engine or a model provider.
No step in this review executed a Cypher statement on a real engine.

### (a) Remove one of two sources

Entry: `MaintenanceScheduler.__post_init__` registers `derived_rederive` (`maintenance_scheduler.py:315`, 900 s) -> `maintenance_scheduler_runloop.py:152-163` ->
`scheduler_tasks_telemetry.py:130-136` -> `derived_rederive.py:222 run_derived_rederive`.
Trigger side: `ErasureCoordinator._delete_memory_targets` (`erasure_coordinator.py:750`) -> `delete_memory_detailed` -> `_derived_edge_body` (`memory_queries_derived.py:136-183`),
which for a live edge (episodes remain after stripping) sets `episodes` stripped, `fact=''`, `fact_embedding=null`, `rederive_pending=true`, `rederive_flagged_at=now` (156-163), removes anchored-time
attributes (166-168) and MERGEs `(:DerivedRederiveRepair {repair_key: $node_uuid + '\u001f' + uuid})` (169-182). Entities: `summary=''`, `content=null`, same flags (READ-ONLY).
Job: `load_derived_rederive_item` (`memory_queries_rederive.py:43-99`) returns the stripped episode list and `sources` = `ep.content` of the remaining `Episodic` nodes (77-90);
`rederive_from_sources` (`llm.py:394-457`) sees only those; apply writes through the CAS statement (`:163-173`).
- MOCKED: `test_a_remove_one_of_two_sources_rewrite_uses_survivor_only`: fact over episodes A and B, B erased; the model saw only A's text; stored text equals A's text; the erased string appears nowhere in the item. Passes.
- MOCKED: `test_a_last_source_removed_fact_is_deleted_without_llm`. Passes. Unit test `test_fact_without_sources_deleted_without_llm_call` also pins this (mutant M8 kills it).
- Hidden stale text check: the scrub clears the only stored copies on the item (`fact`, `fact_embedding`, `summary`, `content`); `current_text` passed to the model is therefore blank for a flagged fact
  (`llm.py` includes `<current_fact>` only when non-blank). Other text-bearing item properties (entity `name`, `attributes`) are outside this unit; `valid_at` / `invalid_at` / `expired_at` on edges are NOT cleared (see S2).
- Gap, QUERY-TEXT + MOCKED: the sources query is `MATCH (ep:Episodic) WHERE ep.uuid IN $episodes AND ep.content IS NOT NULL ... ORDER BY ep.uuid LIMIT 20`
  (`memory_queries_rederive.py:80-85`); `cypher_capture.txt` shows no `ErasureMarker`, `erasing_ops`, or `erased` predicate, identical on both engines. `marker_absent_cypher` exists (`erasure_fence.py:144`) and is used by other
  copiers (`cypher.py:368`, `episode_lifecycle_*`). `test_a_window_marker_set_cascade_not_yet_run_stale_source_is_exposed` shows the consequence under the fake: an episode that is sealed but not yet cascaded
  is handed to the model. Whether the window is reachable live is ESCALATE-1 (F02).
- NOT RUN: `tests/test_erasure_rederive_online.py::test_job_rewrites_flagged_fact_and_entity_from_remaining_sources_only` (live Neo4j).

### (b) Interrupt repair between durable steps, then restart or retry

Durable steps in the job: (1) the CAS statement `apply_derived_rederive`, which in ONE Cypher statement writes the item and finishes the repair node (`done`, `deleted`, or `embed_pending`; `memory_queries_rederive.py:155-173`);
(2) status writers (`mark_derived_rederive_status`, `defer_derived_rederive`, `record_derived_rederive_failure`, `record_derived_rederive_embed_failure`); (3) the re-embed statement (`:144-154`). There is no durable step between the LLM call and the apply.
- MOCKED `test_b_hard_kill_between_llm_and_apply_leaves_no_durable_trace`: a kill before apply leaves repair `pending`, `attempts=0`, item blank and hidden; the next run rewrites it. Terminal: `done`.
- MOCKED `test_b_apply_raises_spends_one_attempt_then_retry_converges`: an exception from apply goes to the generic handler (`derived_rederive.py:404-417`), spends ONE attempt, class name only recorded; next run converges to `done`.
  After `MAX_ATTEMPTS = 5` failing runs the repair is `failed` and the item stays blank and hidden although a surviving source exists (`test_b_repair_failed_after_max_attempts_is_terminal_and_item_stays_hidden`);
  `failed` is requeued after 7 days, at most 3 times (`:33-37`, `requeue_failed_derived_rederive` `memory_queries_rederive.py:241+`), then stays `failed` with one failure event (S5).
- MOCKED `test_b_embedder_down_keeps_rewrite_queues_embed_pending_then_drains`: embedder failure keeps the rewrite, repair becomes `embed_pending` (no attempt spent), run is `JOB_FAILED_KEY`-marked, next run with a healthy embedder reaches `done`. This is the one durable intermediate state.
- READ-ONLY (ambiguous commit): a `ServiceUnavailable` after server commit is not retried (`neo4j.py:420-428`), the job spends an attempt, but the repair is already `done`; the next run sees the item not pending and marks nothing wrong. No offline test.
- Erasure side (not owned): PREPARE -> seal -> graph delete -> release happen in one `_erase_and_verify` call (`erasure_coordinator.py:396-435`); the flagged uuids are journalled as `FLAGGED_UUID` before the purge (`:450-461`),
  and replay recovers them from repair keys (`ErasureFenceRepository.rederive_flagged_uuids`, `erasure_fence.py:40-70`; test `test_erasure_replay_still_finds_flagged_items_in_every_repair_status` in `test_derived_rederive_1005.py:572`).
  Replay therefore depends on repair nodes never being deleted (see F03).

### (c) Absent provider

- MOCKED `test_c_no_llm_skips_spends_nothing`: `llm is None` or no callable `rederive_from_sources` returns `{"skipped": "no_llm"}` (`derived_rederive.py:248-249`) before any read or write; repair `pending`, 0 attempts. Recorded by the scheduler as success; items stay hidden by `FACT_NOT_REDERIVE_PENDING` (`cypher.py:331,411-416`).
- MOCKED via the REAL `LLMAdapter` + `_chat_text` with a raising backend (`test_c_provider_fault_defers_spends_no_attempt_and_log_content`): timeout, 500, 429, 401 each yield `stopped = provider_unavailable`, repair `pending`, `attempts == 0`, `deferred_at` set. Pinned by existing tests in `test_derived_rederive_874.py` (mutants M5, M6 killed).
- Log content: see section 7 and S1: with an exception whose message contains source text, the string reached the logs for TimeoutError and a 500 (`leak_results.txt`: `timeout True`, `500 True`, `429 False`, `401 False`, `value_error True`).
  The job module itself logs class names and repair keys only (`derived_rederive.py:77,321,330,343,406,417`); the leak is in `llm.py:214,242,260-265`. Whether a real provider echoes prompt text is unproven (S1).
- NOT RUN: live Neo4j `test_unavailable_llm_skips_and_leaves_repairs_pending`; any real provider.

### (d) A newer write races a stale repair

- MOCKED `test_d_reflag_between_load_and_apply_refuses_stale_write_and_next_run_uses_new_sources`: a second erasure re-flags the fact between load and apply; apply returns False, the text stays blank,
  `cas_failed == 1`; the next run rewrites from the new sources and the stale source text does not appear. `test_d_episode_set_change_with_unchanged_flag_refuses_write` also passes.
- QUERY-TEXT: the fact CAS is `coalesce(r['rederive_pending'], false) AND toString(r['rederive_flagged_at']) = $flagged_at AND coalesce(r.episodes, []) = $episodes` (`memory_queries_rederive.py:139-143`) and the token is the RAW stored list
  (`episodes_raw`, `:95`, forwarded at `derived_rederive.py:284-287`); the entity CAS is set equality over `MENTIONS|RETENTION_SOURCE` plus `flagged_at` (`:175-186`).
  `test_m12_duplicate_episode_uuid_fact_is_repaired_on_first_pass` shows a de-duplicated token would fail the compare.
- NOT RUN: live tests `test_counterexample_second_erasure_reflag_between_load_and_apply_refuses_write` and `test_counterexample_episode_set_change_between_load_and_apply_refuses_write`; Falkor execution of the pattern comprehension and of the CAS.
- Not traced (ESCALATE-2): whether a single-statement `MATCH ... WHERE guard ... SET` is atomic against a concurrent committing cascade under Neo4j read-committed isolation and under Falkor; the statement takes no `fence_locks` and is registered UNFENCED (`erasure_fence_registry.py:201-206`).

## 4. Invariants I1-I5

| Inv | Code chain | Existing test that fails if it breaks | Result |
|---|---|---|---|
| I1 removed evidence cannot support reconstructed text | `memory_queries_derived.py:156-163` (scrub) -> `memory_queries_rederive.py:77-90` (remaining sources only) -> `derived_rederive.py:277-310` -> `llm.py:394-457` (prompt "ONLY information found in the sources", no post-hoc check) | Offline: none asserts the model sees only remaining sources through the real query; M11 (append the item's own text to sources) is killed ONLY via the no-source tests. Live: `test_job_rewrites_flagged_fact_and_entity_from_remaining_sources_only` NOT RUN. Own repro: `test_a_remove_one_of_two_sources_rewrite_uses_survivor_only` | Holds for the one-source-removed case (MOCKED). Window between seal and cascade is open (F02, ESCALATE-1). Model compliance is prompt-only (S3). |
| I2 stale repair cannot overwrite newer result | `derived_rederive.py:278-288` -> `memory_queries_rederive.py:139-143,175-186` | Offline: only job-reaction tests (`test_cas_failure_leaves_repair_pending` uses a boolean `cas_ok`). Mutants M1, M2, M3, M4, M12 all SURVIVE the listed and wider offline tests. Live tests NOT RUN. Own repro: `test_s135_cypher_capture.py` kills M1-M3; `test_s135_extra.py` kills M4 and M12 | Holds by reading and in the MOCKED race; not enforced offline (F04). Isolation of the single statement is ESCALATE-2. |
| I3 fact with no source deleted; entity rewritten empty, never from erased text | `derived_rederive.py:290-302` | `test_derived_rederive_unit.py::test_fact_without_sources_deleted_without_llm_call`, `::test_entity_without_sources_gets_empty_summary_not_deleted` (M8, M11 killed) | Holds. |
| I4 provider failure keeps item pending (deferred, no attempt), logs no text | `derived_rederive.py:316-332`, `_is_provider_fault` `:49-66`, `_defer` `:69-77` | `test_derived_rederive_874.py::test_timeout_through_real_adapter_*`, `::test_provider_429_*`, `::test_connection_error_*`, `::test_repeated_outages_never_fail_a_repair`, `::test_an_item_that_always_times_out_does_not_block_the_queue` (M5, M6 killed). "Logs no text": no test anywhere (zero `caplog` in the four relevant files); M9 and M10 SURVIVE | Pending/no-attempt/defer holds. "No text" holds in the job module but is unenforced, and the adapter layer can log raw exception text (F05, S1). |
| I5 embedder failure keeps rewrite, queues `embedding_missing`, logs no text | `derived_rederive.py:367-386` (`embedding_missing`), `_embed_or_none` `:80-89`, `_reembed_pending` `:171-219`, apply `memory_queries_rederive.py:170-171` | `test_derived_rederive_1005.py::test_failed_embedding_keeps_the_rewrite_and_queues_a_reembed`, `::test_reembed_on_a_later_run_finishes_the_repair`, `::test_reembed_while_embedder_down_spends_nothing_and_stops` (M7: 10 tests fail). Own repro `test_b_embedder_down_...`. "Logs no text": no test; the code logs `type(exc).__name__` only (`:88,213`) | Holds. Log clause unenforced (F05). |

## 5. A01 classification table

| Capability | Class | Evidence |
|---|---|---|
| `run_derived_rederive` (`derived_rederive.py:222`) / job `derived_rederive` | LIVE (CONDITIONAL on scheduler start and a usable LLM) | registered unconditionally `maintenance_scheduler.py:315`; dispatched `maintenance_scheduler_runloop.py:152-163`; wrapper `scheduler_tasks_telemetry.py:130-136`. Scheduler start is CONDITIONAL: `writable_maintenance = not candidate_readonly and not settings.benchmark_mode` (`runtime_init.py:49`), lease owner only (`maintenance_scheduler.py:376-392`), started at `runtime_scheduler.py:176`. Without a usable `llm` the job returns `{"skipped": "no_llm"}` (`derived_rederive.py:248`). Ran end to end MOCKED |
| Erasure trigger (flag + repair-node creation) | LIVE, indirect | `ErasureCoordinator` never imports or calls rederive; `_delete_memory_targets` (`erasure_coordinator.py:750`) calls `delete_memory_detailed`, whose Cypher (`memory_queries_derived.py:136-183, 340-360`) flags items and MERGEs repair nodes. Query text captured |
| Fail-closed recall of flagged items | LIVE | `FACT_NOT_REDERIVE_PENDING` (`cypher.py:331,411-416,488-490`); entity metadata CASE nulls text |
| `list_pending_derived_rederive` | LIVE, two implementations | `neo4j_backend/pending_reads.py:172-188`, `falkor_backend/reads_provenance.py:247-263`, identical Cypher (read side by side); base raises `GraphOperationNotImplemented` (`graph_backend.py:503-508`) |
| `load_derived_rederive_item` | LIVE, shared impl | both backends delegate to `MemoryQueryRepository._load_derived_rederive_item_impl` (`native=True` for Falkor; `neo4j_backend/memory_reads.py:141`, `falkor_backend/memory_reads.py:141`); capture shows `elementId(r)` vs `toString(id(r))` only |
| `apply_derived_rederive` (rewrite, delete, entity) | LIVE | adapter delegation `memory_graph_adapter_memory_queries.py:265-302`; Falkor gets its `MemoryQueryRepository` from `falkor_backend/fences_factories.py:98`. Live-engine execution NOT RUN |
| `mark_/defer_/record_failure/record_embed_failure/requeue_/list_embed_pending` | LIVE | same delegation; job calls each (`derived_rederive.py:109-168,179`) |
| Re-embed path (`embed_pending`) | CONDITIONAL on an embedder | `embedder=getattr(lifecycle_service, "graphiti_client", None)` (`maintenance_scheduler_runloop.py:156-163`); `embed_query` exists on the client (`graphiti_client_search.py:38`); no embedder -> repair finishes without a vector |
| `ErasureVeto`, `ErasedSubjectError`, `LiveErasureLookup` (`erasure_veto.py:50-156`) | TEST_ONLY / UNWIRED | `grep -rnE "erasure_veto\|ErasureVeto\|ErasedSubjectError\|assert_readable" src scripts client integrations` finds only the module itself and a comment at `recall_store_archive.py:74`; only `tests/test_erasure_veto.py` imports it. Intended integration: ADR 0006 point 5 (`.agent/adr/0006-...md:54`), module docstring, the `recall_store_archive.py` comment. Already recorded as unused in `.agent/reports/menhir-576-m0-projection-paths-audit-2026-12-02.md:250,284`, `menhir-726-phase1-measurement-2026-12-03.md:112` and `.agent/CHANGELOG.md:30` (issue #1165 per the 726 report). Equivalent predicate is applied separately for the sidecar (`_erasure_suppresses`, `erasure_subjects.py:305`) |
| Falkor-only pieces of the rederive path | UNKNOWN (execution) | pattern comprehension `[(ep:Episodic)-[:MENTIONS\|RETENTION_SOURCE]->(e) \| ep.uuid]` and `all(x IN cur ...)` CAS: query text only; `redislite` / `falkordb` not run |

Classes not used: SHADOW, BENCH_ONLY (the scheduler is off in benchmark mode, `runtime_init.py:49`), SUPERSEDED, ORPHANED, RETIRED (none found).
`tests/test_erasure_veto.py` is the only consumer of `ErasureVeto` and itself contains a vacuous assertion at line 76 (`t == "namespace"` against the upper-case subject type `"NAMESPACE"`; line 75 covers the same case, so no behaviour is unpinned).

## 6. Wiring / backend section (Neo4j vs Falkor divergences)

- Dialect is chosen by `dialect_for(repository)` reading `cypher_engine` on the repository TYPE (`cypher_dialect.py:201-208`). Captured text for the same call on both engines
  (`cypher_capture.txt`): fact match `elementId(r)` vs `toString(id(r))`; clock `datetime()` vs `$now`; entity apply otherwise byte-identical.
- `list_pending_derived_rederive` is duplicated per backend with identical text, so a future edit to one could diverge silently; no parity test compares them offline
  (`test_falkor_operation_matrix_parity.py` is the nearest, not run here).
- Falkor `MemoryQueryRepository` is built with `backend=self` (`falkor_backend/fences_factories.py:98`); `_execute_erasure` holds `fence_locks` only on the native path (`memory_queries_core.py`), but none of the rederive statements go through `_execute_erasure`.
- Not proven on Falkor: pattern comprehension inside `MATCH`, the CAS `WHERE`, and `all(...)` over the comprehension. Existing Falkor tests that mention these (`tests/infrastructure/test_falkor_tier1.py`, `test_falkor_operation_matrix_parity.py`) were not run.

## 7. Tests / mutants

In-memory mutants (`run_mutants.py`, output `mutants_out.txt`). LISTED = the unit's two tests; WIDER = `test_derived_rederive_874.py`, `test_derived_rederive_1005.py`, `test_derived_erasure_dialect.py`;
OWN = `test_s135_cypher_capture.py` (and `test_s135_extra.py` for M4 and M12). SURVIVED means all those tests stayed green.

| Mutant | Inv | LISTED | WIDER | OWN |
|---|---|---|---|---|
| M1 drop `flagged_at` CAS (fact) | I2 | SURVIVED | SURVIVED | KILLED |
| M2 drop episode-list CAS (fact) | I2 | SURVIVED | SURVIVED | KILLED |
| M3 entity CAS drops superset half | I2 | SURVIVED | SURVIVED | KILLED |
| M4 entity CAS drops `flagged_at` | I2 | SURVIVED | SURVIVED | SURVIVED in capture, KILLED by `test_s135_extra.py` |
| M5 provider fault not classified (attempt spent) | I4 | SURVIVED | KILLED (7 fail) | n/a |
| M6 provider fault not deferred | I4 | SURVIVED | KILLED (2 fail) | n/a |
| M7 `embedding_missing` dropped | I5 | SURVIVED | KILLED (10 fail) | n/a |
| M8 no-source branch disabled | I3 | KILLED (2 fail) | SURVIVED | n/a |
| M9 job logs `str(exc)` at the per-item handler | I4/I5 log | SURVIVED | SURVIVED | n/a |
| M10 4xx path logs raw `exc` instead of `describe_provider_error` | I4 log | SURVIVED | SURVIVED | n/a |
| M11 item's own text appended to sources | I1 | KILLED only through no-source tests | SURVIVED | n/a |
| M12 fact CAS token de-duplicated | I2 | SURVIVED | SURVIVED | SURVIVED in capture, KILLED by `test_s135_extra.py` |

Mutants M1-M4 and M12 are killed offline only by my own fixtures; the repository's offline tests do not assert that the CAS exists. The live online tests (NOT RUN) are the repository's only pin.

## 8. Findings (classified)

Reachability note (A01/A07): ADR 0006 point 5 says "affected node/namespace reads are suppressed until purge completes" through the veto; `ErasureVeto` has no consumer. This is the same gap already reported in the M0 and 726 reports.
For S1.3.5 the rederive path does not depend on it (flagged items are hidden by `FACT_NOT_REDERIVE_PENDING`), so F01 is a watched-file finding, not a defect in the owned job.

CONFIRMED
- F01 (A01, A07; Medium/P2; ALREADY TRACKED, duplicate of #1165 and the M0/726 reports) `ErasureVeto` has no production caller (`src/menhir/services/erasure_veto.py:59-156`); the only other occurrences are a comment (`src/menhir/infrastructure/telemetry/recall_store_archive.py:74`) and its own test.
  Also its failure log prints `subject_value` with `exc_info=True` (`erasure_veto.py:85-92`) and `ErasedSubjectError` carries `node_uuid` and `namespace` (`:146-149`); these are identifiers, not text. Unwired, so no effect today.
- F02 (A06, A07; severity UNASSIGNED, exploitability is ESCALATE-1; registry already marks the APPLY side UNFENCED, `erasure_fence_registry.py:201-206`, but not the SOURCE READ) The rederive source read and all three apply statements carry no erase-marker, `erasing_ops`, or namespace predicate
  (`src/menhir/infrastructure/memory_queries_rederive.py:80-85, 139-143, 175-186`; captured text in `cypher_capture.txt`, both engines). Under the fake, an episode that is sealed (marker written, `erasure_fence.py:391`) but not yet cascaded is handed to the model and the resulting text is applied, with the CAS passing because the flag and episode set are still unchanged.
  The window is the interval between `seal` and the cascade statement inside one `_erase_and_verify` call (`erasure_coordinator.py:396-416`), or until replay if the process dies between them. Other copiers use the predicate (`cypher.py:368`, `consolidation_queries_decay.py:264` comment).
  For a NAMESPACE erase the seal writes no per-member markers at all (`erasure_fence.py:449-450` docstring), so the source text of an erasing namespace remains readable by the job.
- F03 (A06, A07; Low/P3) `DerivedRederiveRepair` nodes are never deleted (`grep -rn DerivedRederiveRepair src` finds MERGE and reads only; the only DETACH DELETE statements are test cleanups: `tests/test_erasure_inflight_tombstone.py:120`, `test_erasure_rederive_online.py:105`, `test_erasure_derived_cleanup.py:107`, `test_erasure_inflight_race.py:152`, `test_derived_rederive_1005_live.py:31`, `test_derived_rederive_defer_live.py:29`) and a namespace erase does not remove or count them:
  `NAMESPACE_ERASE_PREDICATE` (`src/menhir/infrastructure/memory_queries_core.py:50-78`) matches `n.group_id = $group_id` plus listed labels, the repair node stores `rr.namespace` and no `group_id` (`memory_queries_derived.py:114-123,169-182`), and `count_namespace` (`neo4j_backend/backend_reads.py:93-106`) uses the same predicate.
  After a namespace erase the namespace name, item uuids and error class names remain, and the residue check does not see them. No text is retained. Retention for memory erasure is load-bearing (replay reads keys by prefix), so only the namespace-erase residue is reported as a defect; the unbounded growth is an owner decision (INTENTIONAL, below).
- F04 (A06; Low-Medium/P3) The I2 guard lives only in Cypher and is pinned only by live tests (NOT RUN): mutants M1, M2, M3, M4, M12 survive every offline test in the unit and in the neighbouring files (section 7). The unit's fake adapter takes a boolean `cas_ok` (`tests/test_derived_rederive_unit.py:17-34`).
- F05 (A07; Low/P3) The "logs no text" clause of I4 and I5 is unenforced: there is no `caplog` assertion in `test_derived_rederive_unit.py`, `_874.py`, `_1005.py` or `test_erasure_veto.py`, and mutants M9 (job logs `str(exc)`) and M10 (adapter logs raw `exc` on the 4xx path) survive. The only text-related assertion is on the failure-event payload (`test_derived_rederive_874.py::test_max_attempts_records_a_failure_event`).

SUSPECTED (not verified bugs)
- S1 (A07) `llm.py` logs the raw exception for timeouts (`:214`), for non-provider status-less failures (`:242`) and the full exception with traceback after a failed attempt (`:260-265`); only 429 and 4xx use the sanitised `describe_provider_error` (`:224-228, 241-243`).
  The rederive prompt contains up to 20 sources of 2000 characters each (`llm.py:394-457`). Mechanism REPRODUCED (`leak_results.txt`: timeout, 500 and a `ValueError` carrying `<source>...` reached the log text); trigger NOT shown: no evidence that a real provider or the OpenAI client echoes the prompt in an error message. Low.
- S2 (A14) The rewritten fact keeps `valid_at`, `invalid_at`, `expired_at` and the entity keeps `valid_at`/`source_confidence`/`corroboration`/`sources` (the scrub SET list at `memory_queries_derived.py:156-163` does not touch them; `graph_text_inventory.py` lists them as structural). They may have been derived from the erased episode. Needs Graphiti semantics to decide.
- S3 (A14) The reconstruction is trusted on the model's say-so: prompts ask for "ONLY information found in the sources" but nothing checks the output against the sources; sources carry no timestamp or provenance (`<source>` text only), are chosen by `ORDER BY ep.uuid LIMIT 20` (arbitrary, not recency), and an entity rewrite has no `unsupported` branch
  (`llm.py` docstring: "always a summary rewrite"). A summary built from an arbitrary subset has no grounded time or scope. Unproven without a live model.
- S4 (A07) No rederive query filters on namespace (list, load, sources, apply, status writers): they key on `repair_key` / `item_uuid` / `ep.uuid` only. Safe if uuids are globally unique and edges are namespace-bound (the scrub has `__EDGE_NS_FILTER__`), but a cross-namespace episode uuid in an edge's episode list would be read as a source. No such case found; no test.
- S5 (A05) The generic per-item handler spends an attempt for any exception, including graph-store faults (`derived_rederive.py:404-417`); a partial outage that lets `list_pending` succeed while `load` or `apply` fail would take repairs to `failed` after 5 runs (about 75 minutes at 900 s). `failed` is requeued after 7 days, at most 3 times, then permanent (`MAX_REQUEUES`), leaving the item blank and hidden despite surviving evidence.
  Documented in the docstring; whether that trade-off is right is the owner's call.
- S6 (A06) The fact CAS does not compare `r.fact`; a writer that changed only the text of a still-flagged edge would not be detected. No such writer found (flagged text is blank and other copiers refuse pending items, per the `consolidation_queries_decay.py:264` comment). Unresolved.
- S7 Falkor execution of the pattern comprehension and CAS is untested here (section 6).

INTENTIONAL LIMITATION
- Apply is UNFENCED by design pending "G-copy" (`erasure_fence_registry.py:201-206`: "item CAS only"). The registry text cites "P5 lane G C-05"; no readable document of that name exists in the worktree (UNKNOWN).
- Repair nodes are kept so replay can recover flagged uuids by key prefix (`erasure_coordinator.py:450-452`, `erasure_fence.py:40-70`, `test_erasure_replay_still_finds_flagged_items_in_every_repair_status`).
- Anchored-time attributes are removed from a flagged edge and not restored on rewrite (CF-330; `memory_queries_derived.py:164-168`).
- An entity is never deleted by this job, only blanked (`derived_rederive.py:290-302`); deletion is the erasure's own fenced decision.
- `no_llm` is recorded as a successful run (`derived_rederive.py:248-249`; tested in `test_derived_rederive_1005.py::test_no_llm_skip_is_unchanged`).
- Maintenance interval 900 s and limit 25 per run bound the throughput.

REJECTED
- "Exceptions that escape the per-item try leak item text to the scheduler log": the escape points (`list_pending`, the embed-pending lister, `_requeue_failed`'s event write, `derived_rederive.py:182,259`) carry no text-bearing parameter, and `neo4j.py` execute logs only the driver exception (`:420-428, 497-504`). The Falkor execute path was not read in full.
- "A de-duplicated CAS token would work": rejected; M12 fails `test_m12_duplicate_episode_uuid_fact_is_repaired_on_first_pass` and the live duplicate-uuid test exists.
- "`ErasureVeto` should also gate the job": rejected; it is a read suppressor, the job reads sources by uuid, and flagged items are hidden by Cypher predicates.

Open Questions (ESCALATE: concurrency / persistence ordering; not fully traced, no severity assigned)
- ESCALATE-1 (F02 exploitability) Window between the marker/`erasing_ops` seal and the cascade: can the job read a sealed episode, send its text to the provider, and apply a rewrite that is visible to recall before the cascade re-scrubs it?
  Facts traced: marker written at seal (`erasure_fence.py:391`) while the episode keeps its content; the cascade re-flags any edge whose episodes still contain the erased uuid (`memory_queries_derived.py:140-163`, so the exposure self-heals if the cascade runs); the seal, delete and release happen in one synchronous call (`erasure_coordinator.py:396-435`), so the window is short unless the process dies between seal and delete.
  Not traced: whether graph reads suppress facts whose source episodes are marked in that window (UNKNOWN; the veto is unwired, F01), the duration under replay, and namespace erase (no per-member markers).
- ESCALATE-2 Single-statement CAS atomicity: `MATCH (rr) MATCH ()-[r]->() WHERE <guard> SET ...` evaluates the guard, then SET takes the write lock. Under read-committed isolation a concurrent erasure cascade committing between the two could be overwritten; on Falkor the isolation model differs and no `fence_locks` is held. Not reproduced (needs a live engine and two writers). The live `*_between_load_and_apply_refuses_write` tests cover a re-flag BEFORE apply, not DURING it.

## 9. Issue drafts (do not file)

### 4b7fd77e-2f03-44f7-a0ea-52f874a418b9/F01 (already tracked: #1165, `.agent/reports/menhir-576-m0-projection-paths-audit-2026-12-02.md:250,284`, `menhir-726-phase1-measurement-2026-12-03.md:112`)
- Primary unit S1.3.5 (watched file). Related: none in the registry for the sidecar/graph read paths. A codes: A01, A07. Reviewed SHA `a5a7eb81`.
- Trigger: an erasure has committed intent but not finished purging and a read path serves the subject.
- Observed: `src/menhir/services/erasure_veto.py:59-156` has no production caller; ADR 0006 point 5 (`.agent/adr/0006-recoverable-sagas-for-cross-store-mutations.md:54`) lists it as the read veto. The sidecar re-implements the predicate (`src/menhir/infrastructure/telemetry/recall_store_archive.py:74`).
- Expected: wired into the read paths ADR 0006 names, or the ADR and module docstring say it is intentionally unused.
- Impact: Medium; graph read suppression during PREPARED is unproven (ESCALATE-1).
- Evidence: the grep in section 5; `tests/test_erasure_veto.py` is the only importer.
- Acceptance check: either one production read path calls `ErasureVeto` with a test that fails when the call is removed, or the owner records the removal decision in the ADR and the module is deleted or marked.

### 4b7fd77e-2f03-44f7-a0ea-52f874a418b9/F02 (severity pending ESCALATE-1)
- Primary unit S1.3.5. Related: the erasure-fence units (not in this registry slice). A codes: A06, A07. SHA `a5a7eb81`.
- Trigger: a rederive run executes while another erasure has sealed an episode that a flagged item still cites, or while a namespace erase is sealed.
- Observed: `src/menhir/infrastructure/memory_queries_rederive.py:80-85` (sources) and `:139-143,175-186` (apply) have no `ErasureMarker` / `erasing_ops` predicate (`cypher_capture.txt`). `marker_absent_cypher` (`src/menhir/infrastructure/erasure_fence.py:144`) exists and other copiers use it.
- Expected: the source read refuses an episode with an erase marker or in a namespace with an open `erasing_ops`, and the apply refuses while one is open, or an ADR records why not.
- Impact: provisional; the model can be handed text of an episode that is being erased, and the rewritten text is applied until the cascade re-scrubs (ESCALATE-1).
- Evidence: query capture, MOCKED `test_a_window_marker_set_cascade_not_yet_run_stale_source_is_exposed`, registry note `erasure_fence_registry.py:201-206`.
- Acceptance check: a live test seals an episode cited by a flagged fact, runs the job, and asserts the model call (spied) never receives that episode's text and the fact is not rewritten from it.

### 4b7fd77e-2f03-44f7-a0ea-52f874a418b9/F03
- Primary unit S1.3.5. Related: namespace-erase code (`memory_queries_namespace_erase.py`, `memory_queries_core.py`), unowned in the registry slice. A codes: A06, A07. SHA `a5a7eb81`.
- Trigger: namespace erase of a namespace that had a memory erasure producing repair nodes.
- Observed: `DerivedRederiveRepair` nodes (`rr.namespace`, `item_uuid`, `repair_key` containing the erased node uuid, `last_error` class) are not matched by `NAMESPACE_ERASE_PREDICATE` (`src/menhir/infrastructure/memory_queries_core.py:50-78`) and not counted by `count_namespace` (`src/menhir/infrastructure/neo4j_backend/backend_reads.py:93-106`); nothing deletes them.
- Expected: removed with the namespace (and counted), or documented as retained.
- Impact: Low; no text, but the namespace name and uuids persist after an erase that reports zero residue.
- Evidence: `grep -rn DerivedRederiveRepair src` (no DELETE), predicate and Cypher at the cited lines.
- Acceptance check: after a namespace erase, `MATCH (rr:DerivedRederiveRepair {namespace: $ns})` returns no rows, or the docs name the retention.

### 4b7fd77e-2f03-44f7-a0ea-52f874a418b9/F04
- Primary unit S1.3.5. A code: A06 (test pinning). SHA `a5a7eb81`.
- Trigger: a change to the CAS in `src/menhir/infrastructure/memory_queries_rederive.py:139-143` or `:175-186`, or to the CAS token at `src/menhir/services/derived_rederive.py:278-288`.
- Observed: mutants M1, M2, M3, M4, M12 survive all offline tests (section 7); only live tests (not run offline) would fail.
- Expected: an offline query-text or fake-engine test that asserts the guard clauses and the raw-list token for both dialects.
- Impact: Low-Medium; the erasure-integrity guard can regress with a green offline suite.
- Evidence: `mutants_out.txt`; fixtures `test_s135_cypher_capture.py` and `test_s135_extra.py` (scratchpad) kill all five.
- Acceptance check: with the fixtures adopted into `tests/`, each of M1-M4 and M12 fails at least one test.

### 4b7fd77e-2f03-44f7-a0ea-52f874a418b9/F05
- Primary unit S1.3.5. A code: A07. SHA `a5a7eb81`.
- Trigger: a change that logs an exception message, item text or source text in `derived_rederive.py` or in the provider error path of `src/menhir/infrastructure/llm.py:214,224-246,260-265`.
- Observed: no log-capturing test exists; M9 and M10 survive. The adapter logs raw exception text on non-429/4xx paths (S1).
- Expected: a test that drives a failing provider with a source-bearing exception message and asserts no log record (message or traceback) contains the source text, plus a decision on the adapter's raw-`exc` paths.
- Impact: Low.
- Evidence: `leak_results.txt`, `test_s135_job.py::test_c_provider_fault_defers_spends_no_attempt_and_log_content`.
- Acceptance check: the test fails under M9 and M10.

## 10. Registry feedback (did `scope S1.3.5` point at the right code?)

- Mostly yes for the job: owned file, entry point, and `scheduler_tasks_telemetry.py` as caller are correct, but the real dispatch site `services/maintenance_scheduler_runloop.py:152-163` is not in `callers_to_inspect`.
- Needed but neither owned nor watched (add as watched): `infrastructure/memory_queries_derived.py` (the scrub and the repair MERGEs, the source of I1 and I3; the single most important missing file), `infrastructure/erasure_fence.py` (markers, seal, `rederive_flagged_uuids`),
  `infrastructure/neo4j_backend/pending_reads.py` and `infrastructure/falkor_backend/reads_provenance.py` (the list query), `infrastructure/falkor_backend/memory_reads.py` and `neo4j_backend/memory_reads.py` (load delegation), `infrastructure/llm.py` (`rederive_from_sources`, `_chat_text`), `infrastructure/cypher.py` (read-side hiding),
  `services/maintenance_scheduler_runloop.py`, `core/runtime_init.py` and `core/runtime_scheduler.py` (scheduler start condition), `infrastructure/memory_queries_core.py` and `memory_queries_namespace_erase.py` (namespace-erase predicate), `services/erasure_fence_registry.py` (UNFENCED note).
- Tests needed but not listed: `tests/test_derived_rederive_874.py` and `tests/test_derived_rederive_1005.py` (they, not the unit's file, cover I4 and I5), `tests/test_erasure_rederive_online.py` and `tests/test_derived_rederive_1005_live.py` / `_defer_live.py` (live pins for I1, I2, I3), `tests/infrastructure/test_derived_erasure_dialect.py`.
- Docs needed: `.agent/adr/0006-recoverable-sagas-for-cross-store-mutations.md`, `.agent/data_models.md` (530-575: statuses and requeue), `.agent/reports/menhir-576-m0-projection-paths-audit-2026-12-02.md`, `menhir-726-phase1-measurement-2026-12-03.md`.
- Watched but thin or irrelevant: `services/scheduler_tasks.py` (re-export facade), `scheduler_tasks_telemetry.py` (7 relevant lines of 162), `maintenance_scheduler.py` (2 relevant lines of 421), `infrastructure/memory_queries.py` (facade only; the real code is in `memory_queries_derived.py` and `memory_queries_rederive.py`),
  `services/erasure_coordinator.py` (917 lines, only an indirect trigger; the part that matters is `_erase_and_verify`), `services/erasure_veto.py` and `tests/test_erasure_veto.py` (no relation to the rederive path; a TEST_ONLY class).
- Invariants: I1-I5 do not cover namespace fencing, repair-node retention, the seal/cascade window, or the veto's wiring; the unit lists a veto the job does not use. A14 has no invariant about time, scope or confidence of the rewritten text.

## 11. Tests run / NOT RUN

Run: section 2 (offline sets, 85 passed / 43 skipped) and my fixtures (15 + 1 + 2 passed). In-memory mutants M1-M12 (section 7).
NOT RUN: all `--run-online` tests (43 skips), including `test_erasure_rederive_online.py` (live counterexamples a, c, d), `test_derived_rederive_1005_live.py`, `test_derived_rederive_defer_live.py`, `test_erasure_derived_cleanup.py`, `test_erasure_inflight_race.py`;
any Cypher on a real Neo4j or Falkor engine; any real model or embedder call; Falkor parity tests; `tests/test_erasure_coordinator.py` (grep only).

## 12. Proposed verdicts

- A01 Reachability: **fail**. The owned job is LIVE and CONDITIONAL on the scheduler; the failure is F01 (watched `ErasureVeto` is UNWIRED/TEST_ONLY against ADR 0006 point 5), already tracked as #1165. Owner may downgrade to pass-with-note, since the rederive path does not depend on it.
- A05 Recovery: **blocked**. Job-level recovery is proven MOCKED (hard kill leaves no trace, apply fault spends one attempt and converges, embedder down converges via `embed_pending`); single-statement finish of the repair node is READ-ONLY; the live backend tests are NOT RUN and ESCALATE-2 is untraced. No defect confirmed.
- A06 Integrity: **fail**. F02 (no marker/`erasing_ops` predicate on source read and apply; exploitability ESCALATE-1), F03 (namespace-erase residue), F04 (CAS pinned only by live tests).
- A07 Privacy: **fail (Low)**. F03 (namespace name and uuids survive a namespace erase and its residue check), F05 (no enforcement of the no-text-logged clause), plus S1/S4 suspected. No erased or remaining text was found in any returned payload, event or job-module log.
- A14 Memory quality: **blocked**. Reconstruction from remaining sources is proven MOCKED only; whether the text stays at the right subject, time, scope and confidence needs a live model and Graphiti semantics (S2, S3 suspected, no confirmed defect).

Review confidence: 62/100. High on code-reading of the job, CAS Cypher text and the A01 classes; medium on the fake-based counterexamples (they mirror my reading of Cypher, not an engine); low on ESCALATE-1/2 and on all Falkor execution; no live engine, provider or model was used.

## 13. Record template (`record-template.json` in the scratchpad directory, saved unmodified)

Generated by `python -m scripts.section_audit snapshot S1.3.5 --audit A01,A05,A06,A07,A14 --format json`; all five verdicts are `not_run` in the template and must be filled from section 12.
Extra evidence paths to pass to `snapshot --evidence` are listed in section 2 (files read that are neither owned nor watched) and section 10.
