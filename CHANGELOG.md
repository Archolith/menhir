## 2026-12-13 - Test suite speedups: shared source corpus, timing lane by file, shared Neo4j driver

- `tests/_census_corpus.py`: `src/menhir/**/*.py` is read and parsed once per
  process (once per xdist worker, no on-disk cache) and shared by the census
  tests that used to re-walk and re-parse it. Assertions unchanged.
- The `timing` lane collects only the files in `tests/timing_files.txt`
  instead of the whole suite (`pytest -m timing $(cat ...)` in the offline,
  platform and online jobs of both workflows);
  `tests/test_timing_lane_files.py` fails if a `timing` test exists outside
  that list.
- `tests/conftest.py`: one Neo4j driver per worker (`_session_neo4j_repo`);
  the per-test `DETACH DELETE` is unchanged.
- Load flakes: `test_telemetry_stats::test_respects_since_hours` waits for the
  off-loop telemetry writer, the 402 breaker test's `add_episode_with_timeout`
  bound is 60 s instead of 5 s, and `test_large_prose_scans_quickly` (1 s wall
  bound) moved to the timing lane. No assertion changed.

## 2026-12-13 - CI: merge_group trigger and e2e_only dispatch

- `.github/workflows/tests.yml` (and the synced `.forgejo` copy) gains a
  `merge_group` trigger: every job that runs on a pull request runs on a
  merge-queue entry (`pr_scope.sh` already treats any non-PR event as a
  full run; `stdio-e2e` stays skipped as on a PR). merge_group runs are
  never cancelled (`cancel-in-progress` stays PR/push only).
- `workflow_dispatch` input `e2e_only` (boolean, default false): true runs
  only `stdio-e2e`; lint, quality-ratchet, offline-tests,
  offline-tests-platforms and online-tests are skipped. Empty on every
  other event, so push, pull_request, merge_group and schedule behave as
  before. `online-tests` has no `needs:`. `test_ci_pr_scope.py` covers
  merge_group.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Split recall_pipeline into core and topic modules

- `src/menhir/services/recall_pipeline.py` (2,549 lines) is now a
  facade re-exporting the full original surface (private names
  included) from `recall_pipeline_core.py` (constants, `_LaneSnapshot`,
  slot/lane helpers; logger name preserved), `_notes`, `_sources`,
  `_history` and `_run` (`run_recall` + `_run_recall`). Bodies moved
  verbatim. `_run_recall` is a single ~1,870-line function, so
  `recall_pipeline_run.py` stays near 1,970 lines; decomposing it needs
  body edits and is left for a separate change.
- Test seams retargeted to the owner module: `days_ago`,
  `_run_recall` and `_STALE_LEAD_ATTR_LIMIT` patches now target
  `recall_pipeline_run`; the cf106 and self-identity source scans read
  `recall_pipeline_run.py`; the memory-retire census keys point at
  `recall_pipeline_sources.py` / `recall_pipeline_history.py`.
  `scripts/quality_ratchet_baseline.json` redistributed with rule
  totals and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Split settings_model into core and topic modules

- `src/menhir/config/settings_model.py` (1,261 lines) is now a facade
  holding the `MemorySettings` field declarations and
  `retrieval_tuning`, re-exporting the full original surface from
  `settings_model_core.py` (env-value parsers, reconcile/loopback
  constants) and composing two mixins: `settings_model_validation.py`
  (`__post_init__` bounds/cross-field checks) and `settings_model_env.py`
  (`from_env`), largest 557 lines. Bodies moved verbatim; field order,
  defaults, `__init__` signature, repr and `from_env()` output are
  identical to main under a cleared `MENHIR_*` environment.
- Env-var census (`tests/_feature_flag_contract.py`,
  `test_feature_flag_registry.py`, the e2e `validate_registry`) and the
  `test_gate_relaxations` source scans retargeted to the settings_model
  module set. `scripts/quality_ratchet_baseline.json` regenerated with
  rule totals unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Docs: describe the code layout after the god-file decomposition

- `.agent/work-sections.md`, `.agent/architecture.md`, `docs/your-data.md` and
  `.agent/workflows/troubleshoot_enrichment_stalls.md` now name each split
  facade together with its `<stem>_<topic>.py` submodule family (globs where
  they match exactly the facade and its own modules), and architecture.md
  explains the facade convention and that tests patch the owner submodule.
- Removed the leftover "(stacked)" markers from the split entries in
  `CHANGELOG.md` and `CHANGELOG-archive.md`.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split turn_evidence_repository into core and topic mixins

- `src/menhir/infrastructure/turn_evidence_repository.py` (1,159 lines)
  is now a facade keeping `__init__` and composing
  `turn_evidence_repository_core.py` (silo/cursor constants, evaluation
  receipt helpers, templates, `CountingFenceLost`, key derivation) and
  four mixins (`_record`, `_claims`, `_occurrences`, `_purge`), largest
  322 lines. Bodies moved verbatim; repository attribute set and all
  signatures unchanged.
- Auto-mutation census and sync-guard baselines redistributed to the
  owning submodules (totals preserved: `EXISTS {` 10 and `datetime(` 23
  across core/record/claims/occurrences/purge).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split correlation_queries into core and repository mixins

- `src/menhir/infrastructure/correlation_queries.py` (1,293 lines) is now
  a facade keeping `CorrelationRepository.__init__`, the `_INELIGIBLE_*`
  class assigns, and `_ineligible_role_predicate`, composing
  `correlation_queries_core.py` (provenance-guard constants/helpers in
  original order, logger name preserved) and six mixins (`_edges`,
  `_eligibility`, `_snapshots`, `_merge_state`, `_merge`, `_vetoes`),
  largest 500 lines (`merge_entity` alone). Bodies moved verbatim;
  repository attribute set and all signatures unchanged.
- Erasure copier registry, auto-mutation census, and sync-guard baselines
  redistributed to the owning submodules (totals preserved); the cf200
  f-string guard fix from #1267 is carried here so the facade's class
  assigns do not false-flag. `scripts/quality_ratchet_baseline.json`
  redistributed with rule totals unchanged (import-cycle modules +4).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - GraphBackend contracts and execution visibility (#1257)

- Typed all 26 repository factories and checked call compatibility on both engines. Repository calls now publish operation names. Logging failures cannot mask graph results. Added a graph access inventory and an artifact review workflow test. Aligned Falkor promotion confidence with the domain default of 0.9.

## 2026-12-12 - GraphBackend repository parity: candidates, verifiers, TODOs, repairs, orphans, artifacts (#1251-#1257)

- `src/menhir/infrastructure/candidate_repository.py` (#1251): one `normalize_candidate_inputs` (secret scrub of content/label/notes, notes cap/truncation, 120-char name fallback, namespace stamping) now feeds both writers; the Falkor writer previously stored the raw label as the name capped at 200 and never capped notes. Falkor `create_candidate` defaults aligned to the Neo4j contract.
- `src/menhir/infrastructure/verifier_repository.py`, `falkor_backend/lifecycle_and_repairs.py` (#1252): Falkor verifiers now write the canonical Neo4j shape (`:Entity` + `is_verifier`, `verifier_kind`/`verifier_params`, shared human key, dashed uuid), the `REFERENCES` edge, recall's `needs_review` props, refreshed probe stamps, and the same namespace fences on link/edge/flag writes; `upsert_verifier` on both engines adopts legacy nodes (unstamped Neo4j, legacy Falkor `:Verifier`) in place. Falkor verifies the binding and edge safety in the same write, preserving the node, observations and all relationship metadata across retries. Adoption recognizes both historical default-namespace hashes and refuses a competing canonical binding in the same silo.
- `src/menhir/infrastructure/falkor_backend/todos_and_artifacts.py` (#1253): `close_todo` and bulk stale-close complete linked open TEMPORAL reminders in the same statement (no orphaned reminders); `close_stale_todos` returns the Neo4j preview shape (`preview`/`preview_count`/`older_than_days`, actual `closed_count` from the closing statement, 1..365 clamp, default 60d, namespace exact-silo filter) so MCP dry-run counts match committed state. `create_todo` source default aligned to `claude-code`.
- `src/menhir/infrastructure/falkor_backend/repairs_and_bindings.py` (#1254): scalar-rebuild receipts use the canonical `scalar_rebuild_repair_key`, synthetic view key, operation kind and `ingest_apply` source family; unscoped claims exclude operation-scoped kinds; claim/complete keep lease, token, fence-generation and current-version identity guards. Missing operations surface separately: `services/derived_rederive.py` no longer classifies `GraphOperationNotImplemented` as a provider fault (batch stops, item stays pending, no attempt spent), the two plain Falkor `NotImplementedError` raises became named GONIs, and the `erasure.fence` operation name is `erasure_fence` on both backends.
- `src/menhir/infrastructure/episode_maintenance.py`, `falkor_backend/lifecycle_and_repairs.py` (#1255): the seven-day orphan eligibility floor is clamped inside both backends (Falkor previously passed the caller's value through), `:ErasureMarker`-carrying episodes are never eligible, Falkor deletions journal the actually-deleted uuids captured from the mutation (Neo4j log now reports the actual bound), and the Falkor `dry_run` default/keyword shape matches Neo4j.
- `src/menhir/infrastructure/work_artifact_repository.py`, `falkor_backend/todos_and_artifacts.py`, `services/artifact_reconciliation_service.py` (#1256): activation verifies constraints by name (`SHOW CONSTRAINTS` on Neo4j; `CALL db.constraints()` introspection plus native UNIQUE install on Falkor, which previously reported ready unconditionally under wrong constraint names); the Falkor locator backfill ports the Neo4j legacy legs (version_kind, integrity_algorithm, resolution_status, schema_version=2, domain `locator_key`, unresolved keys cleared); preflight on both engines counts stale schema versions and missing version-kind/integrity-algorithm, gated in `prepare_sources`; Falkor mark-unresolved stamps schema v2 and returns the `applied` contract; source uuids are dashed on both engines.
- `src/menhir/infrastructure/graph_repository_contracts.py` (new), `graph_backend.py`, `neo4j_backend/__init__.py`, `falkor_backend/__init__.py` (#1257, integrated Codex implementation above): typed `Protocol` contracts for the todos/candidates/verifiers/view-projection-repairs accessors on the base class and both concrete backends, guarded by signature-parity tests. `src/menhir/infrastructure/graph_telemetry.py` (new) emits backend/operation/query-fingerprint/outcome/rows at DEBUG from both store `execute` boundaries (never query text or params). `tests/infrastructure/test_graph_access_boundary.py` derives the GraphBackend operation inventory from source and fails CI on undeclared operations invoked from proven backend receivers.
- Review fixes on this branch (#1252/#1254 + CI guards): verifier adoption selection runs in Python before any mutation (conflicting stored key disqualifies even an old `:Verifier`, keyless fallback requires the complete normalized binding including params, canonical identity preferred, ambiguity fails closed, Falkor copy-adoption refuses cross-silo/unexpected edges and preserves edge `created_at`); `ViewProjectionRepairService` surfaces `GraphOperationNotImplemented` instead of recording it as a dispatch failure; neo4j `ANN401` and Falkor artifact `C901` ratchet violations fixed without raising baselines, adoption uses the dialect clock, and the census classifies the adoption delete.
- Tests: offline stub parity suites per repository plus `tests/infrastructure/test_repository_backend_parity.py`, one parametrized both-engine workflow suite (TODO preview/reminder, candidate promotion, verifier evidence + legacy adoption, repair fencing, orphan safeguards, artifact prepare-twice) that runs on disposable Neo4j/FalkorDBLite in CI. Two existing Neo4j tests updated for the stricter activation verification and new preflight counters.

## 2026-12-12 - Split mcp/contracts into core and topic modules

- `src/menhir/mcp/contracts.py` (973 lines) is now a facade
  re-exporting the full original surface from `contracts_core.py`
  (JSON helpers, `ToolScope`, tier allow; logger name preserved)
  and five modules (`_query_auth` — allowlist cache/proxy and the
  mutable add_memory rate-limit state with its mutators, `_scope`,
  `_resource`, `_metadata`, `_tool`), largest 390 lines. Bodies
  moved verbatim; module name set (68) and all signatures unchanged.
- Test seams retargeted from the facade to the resolving
  submodules (81 `monkeypatch.setattr(contracts, ...)` sites across
  20 files, plus `patch.object`/string-target forms in the
  cf118/precompute/destructive-audit tests, the cf89 sweep-cursor
  assignments and cf115 source scan); the REST-route bind fixture
  also patches the facade names `route_tools` resolves at call time.
  `scripts/quality_ratchet_baseline.json` redistributed with rule
  totals unchanged (import-cycle modules +2).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.
