## 2026-12-15 - Section audits P5: claim check of the S4-S7 invariants

- Checked all 717 S4-S7 invariants the same way as S1/S2: Meta's `muse-ember-1.1` judged each claim with the files it names, their first-party imports and `git grep` hits for its identifiers (12 deliberately false claims were all caught), and every claim it marked false was re-read against the code.
- 73 were marked false: 71 were real and are corrected (text only) across 48 units (S4 18, S5 9, S6 23, S7 21), mostly an `only`, `every`, `always` or `never` the code does not hold, or a wrong name or line. The model was wrong on 2 (S5.3.4 I3, S7.2.6 I6), which are unchanged.
- Not checked: 52 claims stayed `CANNOT_TELL` (S4 7, S5 15, S6 20, S7 10).
- S3 was checked too but not edited, because its audit is in progress: 14 of its 15 false verdicts are real errors, reported separately.
- Possible issue #1353: `_walk_no_inner_defs` (`project_scanner_symbols.py:163-173`) walks a def that sits directly in the body it is given, so calls inside a nested function are attributed to the outer symbol (S5.1.1 I7). S4.3.6 I6 now names the Falkor TODO link whitelist that differs from the domain one, already tracked as #1294.

## 2026-12-15 - Section audits P5: claim check of the S1/S2 backfill invariants

- Checked the 438 invariants added by the S1/S2 backfill against the code. A script checked every cited path, line range and named symbol; Meta's `muse-ember-1.1` then judged each claim against the source file (12 deliberately false claims were all caught), and every claim it marked false was re-read against the code.
- Corrected 70 invariants across 29 units (text only): 10 wrong or ambiguous names and citations (S2.2.9 error class names, `writes.py` shorthand, `CombinedExtractionReceipt` line range, `scalar_namespaces_failed`, `harmful_automatic_mutation_allowed_cypher`, `LINK_OUTCOME_` names) and 60 overstated or wrong statements, mostly an `only`, `always` or `never` the code does not hold.
- Not checked: 81 claims that depend on code the checker could not see stayed `CANNOT_TELL`, and 13 claims got no verdict.
- Possible issue #1340: a report-only session LLM budget refusal does not debit the session window, although the code comment says it does (S1.2.1 I57).

## 2026-12-15 - Section audits P5: file-level invariants backfill (S2.3)

- Added file-level invariants to the six S2.3 units, so `uncovered.py S2.3` now reports 0 unnamed (was 24): S2.3.1 +5 (I6-I10, 2 files), S2.3.2 +16 (I6-I21, 11 files), S2.3.3 +3 (I5-I7, 2 files), S2.3.4 +3 (I6-I8, 1 file), S2.3.5 +11 (I7-I17, 6 files), S2.3.6 +3 (I6-I8, 2 files). This is the last backfill pass.
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S2.3.{1,2,3,4,5,6}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Possible issue #1339: `services/metric_write_coordinator_saga.py:220-226` reads `float(before.get("value", nan))`, so a before-state whose `value` key is present but None raises TypeError before PREPARE, while `state_fingerprint` (`metric_write_coordinator_common.py:92`) treats a falsy value as 0.0. Unchanged on `origin/main`.
- Noted, not filed (the column is NOT NULL, so stored rows always have the key): `services/metric_write_coordinator_reconcile.py:350-358` `replay_prepared_row` catches only TypeError and ValueError for `json.loads(row["request_json"])`, so a row with no `request_json` key raises KeyError, unlike `classify_prepared_row` (66-69) which also catches KeyError. Unchanged on `origin/main`.
- Noted, not filed (error wording only): `infrastructure/metric_receipts.py:145-148` reports every `sqlite3.IntegrityError` as "receipt already exists", so a NOT NULL violation is mislabelled. Unchanged on `origin/main`.
- Noted, not filed (comment drift only): `services/metric_write_coordinator_common.py:83` says a None state "fingerprints as ABSENT", but it returns a hash and the `ABSENT` constant (72) has no user besides the facade import.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S2.2 part 2: S2.2.6-S2.2.10)

- Added file-level invariants to the five S2.2 units (part 2) that owned unnamed files, so `uncovered.py` run per unit id (S2.2.6 to S2.2.10) now reports 0 unnamed (was 50): S2.2.6 +18 (I7-I24, 12 files), S2.2.7 +10 (I6-I15, 3 files), S2.2.8 +9 (I6-I14, 3 files), S2.2.9 +33 (I7-I39, 20 files), S2.2.10 +19 (I6-I24, 12 files).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S2.2.{6,7,8,9,10}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree. Unwired code carries a "no production caller" fact confirmed by grep over `src/menhir` (`projection_coverage_service.py`, `realization_coverage_service.py`, `scalar_projection_materializer.py`, `scalar_projection_reconciliation.py`).
- Possible issue #1335: `infrastructure/falkor_backend/projection_lifecycle_core.py:57-59` and `projection_lifecycle_reconcile.py:258-260` compute `retained` without excluding a quarantined generation, unlike the Neo4j `_dirty_targets_tx` (`projection_lifecycle_repository_writes.py:254-259`); on Falkor a quarantined held generation cannot be superseded by a new write.
- Already fixed on `main` by #1302 (issue #1284), still present on this branch: `infrastructure/falkor_backend/projection_lifecycle_pending.py:49,83` passes every pending row through `_work_token_from_row`, so one corrupt row raises instead of being quarantined and skipped as the Neo4j scoped read does (`projection_lifecycle_repository_reads.py:423-428`).
- Noted, not filed (dead code): `domain/projection_coverage_types.py:35,56` define `EligibilityRole.RETRACTED` and `AuditFailureClassification.MULTIPLY_ACCOUNTED`, which nothing in `src/menhir` produces.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S2.2 part 1: S2.2.1-S2.2.5)

- Added file-level invariants to the five S2.2 units (part 1) that owned unnamed files, so `uncovered.py` run per unit id (S2.2.1 to S2.2.5) now reports 0 unnamed (was 30): S2.2.1 +16 (I7-I22, 7 files), S2.2.2 +6 (I7-I12, 2 files), S2.2.3 +12 (I7-I18, 6 files), S2.2.4 +9 (I6-I14, 4 files), S2.2.5 +19 (I8-I26, 11 files).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S2.2.{1,2,3,4,5}.json` were appended to; existing invariants and every other field are untouched. S2.2.6 to S2.2.10 are not touched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Noted, not filed (style only): `domain/scalar_history.py:35` imports the private `_dedup_occurrences_per_turn` from `scalar_state_fold`, a cross-module private import.
- Noted, not filed (style only): `services/lane_outcomes.py:63,77` the `failed is not None` branch can never be false for the current `_LANES`, so it is dead for now.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S2.1)

- Added file-level invariants to the six S2.1 units that owned unnamed files, so `uncovered.py S2.1` now reports 0 unnamed (was 12): S2.1.1 +11 (I7-I17, 4 files), S2.1.2 +8 (I7-I14, 3 files), S2.1.3 +5 (I7-I11, 2 files), S2.1.4 +3 (I7-I9, 1 file), S2.1.5 +4 (I7-I10, 1 file), S2.1.6 +1 (I7, 1 file).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S2.1.{1,2,3,4,5,6}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Noted, not filed (comment drift only): `services/typed_scalar_rules_semantics.py:24-33` carries a header comment about binding and persistence (C.4.3) that describes behaviour implemented in `typed_scalar_rules_binding.py`, so it reads as stale in this module.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S1.3)

- Added file-level invariants to the five S1.3 units that owned unnamed files, so `uncovered.py S1.3` now reports 0 unnamed (was 38): S1.3.1 +7 (I7-I13, 6 files), S1.3.2 +12 (I6-I17, 10 files), S1.3.3 +14 (I6-I19, 13 files), S1.3.4 +10 (I6-I15, 6 files), S1.3.5 +7 (I8-I14, 3 files).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S1.3.{1,2,3,4,5}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Possible issue #1324: `mcp/tools/ingest/retire_memory.py:73` calls `backend.retire_memory(node_uuid, reason=reason)` without `retired_by`, so `memory_retired_by` is always empty for MCP retires.
- Possible issue #1324: `services/subject_export.py:223-228` removes the whole output directory with rmtree when `_export` fails, even if the caller's directory existed beforehand.
- Possible issue #1324: `infrastructure/memory_queries_erasure.py:571-572` returns the empty result silently when the fence-lock match finds no row (namespace changed between preflight and lock).
- Possible issue #1324: `services/erasure_backfill.py:45` says "these five" but `CONTENT_BEARING_OPERATIONS` (54-61) lists six entries.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S1.2)

- Added file-level invariants to the seven S1.2 units that owned unnamed files, so `uncovered.py S1.2` now reports 0 unnamed (was 49): S1.2.1 +48 (I10-I57, 22 files), S1.2.2 +19 (I5-I23, 8 files), S1.2.3 +7 (I6-I12, 4 files), S1.2.4 +20 (I4-I23, 9 files), S1.2.5 +3 (I6-I8, 1 file), S1.2.6 +12 (I6-I17, 4 files), S1.2.7 +3 (I5-I7, 1 file).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S1.2.{1,2,3,4,5,6,7}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line ranges whose first and last lines were checked in the current tree.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S1.1)

- Added file-level invariants to the five S1.1 units that owned unnamed files, so `uncovered.py S1.1` now reports 0 unnamed (was 34): S1.1.1 +17 (I7-I23, 11 files), S1.1.2 +7 (I9-I15, 4 files), S1.1.3 +8 (I5-I12, 7 files), S1.1.4 +5 (I6-I10, 3 files), S1.1.6 +15 (I6-I20, 9 files). S1.1.5 was already fully covered.
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S1.1.{1,2,3,4,6}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Possible issue #1322: `domain/payload_scrub.py:42` calls `resolve_policy()` outside the try, so an invalid `MENHIR_SECRET_POLICY` raises a bare ValueError that `api/scrub_route.py:28-31` and `core/backend_scrub.py:36-37` do not convert to the withheld response.
- Possible issue #1322: `snapshot/extract_worker.py:162,169-173` lets a non-dict or key-missing child reply escape as AttributeError/KeyError without removing the root; `snapshot/extraction_writer.py:121-133,185-189` could remove a root created between the exists check and mkdir.
- Possible issue #1322: `snapshot/canonical_view.py:165-169,267-269` can leave an empty generation-0 view node after a failed publish or a mark_degraded on an absent view; `snapshot/snapshot_structure.py:79-167,236-243` does not de-duplicate node rows and silently drops edges with a missing endpoint.
- Existing S1.1.6 I4 ("promotion verifies before the flip") is overstated for the reused-root path (`snapshot/promotion.py:133-137` vs `150-153`); not edited, recorded under #1322. The `snapshot/__init__.py` docstring ("nothing here reaches the graph") is stale.

## 2026-12-14 - Section audits P5: S7.3 ownership mapping

- Section-audit registry: new units S7.3.1 (telemetry store core, connection seam, off-loop writer, lineage schema, recorders, `recall_store.py` composition and package facade), S7.3.2 (event, failure, episode-task, lab-run and LLM-usage records, the read-only tool-usage query and `task_ids.py`), S7.3.3 (lifecycle audit, merge audit, retention pruning, client and session registry), S7.3.4 (erasure inventory, purge and denylist; S1.3.3 and S1.3.4 keep watching these files), S7.3.5 (`config/feature_flags.py`) and S7.3.6 (`MemorySettings` and its env, core and validation modules, `settings_helpers.py`, `result_settings.py`, `env_file.py`, `infrastructure/paths.py`). The baseline drops from 250 to 216 files.
- Backfill into committed units (same commit): `recall_store_receipts.py` and `recall_store_query_log.py` are now owned by S3.5.9 (receipts were only watched; I6 now points at the owned file and new invariants I8 and I9 cite it), `recall_store_folds.py` by S2.3.5 (was only watched; new I6), and `recall_store_archive.py` by S1.3.1, the owner of `services/lifecycle_decay.py` (new I6); S1.3.4 no longer watches the archive file.
- Deviations from the spec: S7.3.2 is kept at seven files with `tests/test_mcp_telemetry.py` and `tests/test_cf165_persistence_boundary.py` as store-level evidence because most of these mixins are reached only through `McpTelemetryStore`, not by direct import; `oauth_as_db_path` and `repo_root_for_project` are recorded in S7.3.6 I9 rather than split into a unit. The drafting was done inline, not through delegate, because each cited line had to be confirmed against the file anyway.
- Left in the baseline: `config/__init__.py`, `config/feature_scope.py` (unwired, only re-exported), `config/graph_backend_config.py`, `telemetry/recall_store_diagnostics.py` (mixed), `core/backend_protocol_telemetry.py`, `infrastructure/graph_telemetry.py`, `services/scheduler_tasks_telemetry.py`, `mcp/telemetry/__init__.py` and `mcp/telemetry/tracker.py`.
- Known gaps are recorded under possible-issue #1316, not fixed: `feature_flags.py:104-105` describes the loopback profile as default or operator while `settings_model_core.py:19` also accepts `lean`; `settings_model_env.py:94-107` parses the LLM-call budgets with `minimum=1` while `settings_model_validation.py:47-50` allows 0; `settings_model_env.py:282-287` parses telemetry retention days with a bare `int()`; `recall_store_folds.py:45-70` `fold_failures_by_operation` has no production caller and, unlike its siblings, does not drop erased rows; `store.py:112-115` repeats the WAL pragma; `lifecycle_store_stats.py:35-47` leaves `session_registry` and `client_registry` out of the retention tiers without saying so.
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.
