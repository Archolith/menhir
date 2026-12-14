## 2026-12-13 - Section audits: rebase onto god-file main, gate live registry checks

- Rebased `feat/section-audits-p0-p1` onto the god-file-merged `main` (`64bbb3b8`); `.agent/audit/baseline.json` regenerated at that base (884 unassigned + 3 owned = 887 tracked source files) and unit watches refreshed to the concrete split modules (`memory_queries_rederive.py`, `recall_pipeline_run.py`, `runtime_scheduler.py`, scheduler-task splits).
- `.agent/audit/units/S1.3.5.json`: invariants I3-I5 corrected against `derived_rederive.py` — deletion applies to facts (entities are cleared to empty text), and provider failures (leave pending) are split from embedder failures (keep the rewrite, queue `embedding_missing`).
- `scripts/section_audit/inventory.py`: regular-file-only denominator (symlinks/gitlinks excluded), gitignore-aware untracked candidates, and missing-`git` now exits 2 via `GitEvidenceError` instead of a traceback.
- `scripts/section_audit/__main__.py`: CLI output written as bytes so JSON stays LF-only on Windows.
- `scripts/section_audit/registry.py`: tracked-but-deleted-in-worktree files get an explicit diagnostic for owns/watches/tests/entry points; symlink mode is reported regardless of denominator membership.
- `pytest.ini`, `.github/workflows/tests.yml`, `.forgejo/workflows/tests.yml`: live-tree registry checks moved behind the `section_audit_live` marker and deselected in CI until a P4 gate decision, so P1 remains non-blocking.
- `tests/section_audit/`: cacheinfo-based symlink tests (no longer skipped on Windows), gitignore and missing-git tests, subprocess byte-determinism, pinned-`--ref` CLI, deleted-file, and space/non-ASCII path coverage.
- `.agent/audit/README.md`, `.agent/scripts-index.md`, `.agent/plans/README.md`, `.agent/handoffs/HANDOFF-2026-12-11-section-audits-p0-p1.md`: post-godfile/GitHub state and marker gating recorded.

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

## 2026-12-12 - Split Falkor todos_and_artifacts into core and repository modules

- `src/menhir/infrastructure/falkor_backend/todos_and_artifacts.py`
  (1,197 lines) is now a facade re-exporting the full original surface
  from `todos_and_artifacts_core.py` (shared constants/helpers) and topic
  modules: `FalkorTodoRepository` becomes a facade composing
  `_todo_create`/`_todo_read`/`_todo_lifecycle` mixins, while
  `FalkorArtifactRepository` and `FalkorWorkArtifactRepository` move
  whole into `_artifacts`/`_work`. Largest module is 269 lines. Bodies
  moved verbatim; all three classes' attribute sets and signatures
  unchanged.
- Erasure copier registry and auto-mutation census entries retargeted to
  the owning submodules. `scripts/quality_ratchet_baseline.json`
  redistributed with rule totals unchanged (import-cycle modules +6:
  the new submodules join the existing lazy component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split Falkor projection_lifecycle into core, tx, and mixins

- `src/menhir/infrastructure/falkor_backend/projection_lifecycle.py`
  (1,424 lines) is now a facade keeping construction/`activate` and
  composing `projection_lifecycle_core.py` (module constants, logger name
  preserved), `projection_lifecycle_tx.py` (tx adapter, deferred-work
  token, retained-version guard), and five repository mixins
  (`_definition`, `_pending`, `_freshness`, `_retained`, `_reconcile`),
  largest 305 lines. Bodies moved verbatim; repository attribute set and
  all 27 signatures unchanged.
- Auto-mutation census entry for `record_preparation_report` retargeted
  to `ProjectionRetainedMixin` in `projection_lifecycle_retained.py`.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  unchanged (import-cycle modules +5: the new mixin modules join the
  existing lazy component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split todo_repository into core and topic mixins

- `src/menhir/infrastructure/todo_repository.py` (1,104 lines) is now a
  facade keeping the `neo4j` annotation and `__init__`, composing
  `todo_repository_core.py` (shared constants/helpers) and five mixins
  (`_create`, `_links`, `_lifecycle`, `_read`, `_search`), largest 295
  lines. Bodies moved verbatim; repository attribute set and all
  signatures unchanged.
- Erasure copier registry, auto-mutation census, cf127 tenancy baseline
  (3 redistributed to read 2 + search 1), cf150 consumer list, and cf158
  converted-site list retargeted to the owning submodules (incl. the
  online `uuid4` patch seam moving to the create module).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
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
