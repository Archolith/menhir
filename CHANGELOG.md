## 2026-12-13 - Section audits P2 remediation: verdict-gated coverage, drift reports

- `scripts/section_audit/evidence.py`: a cell may be `current` only with a completed verdict (`pass`/`fail`) — `not_run`/`blocked` are `unknown` and all-`not_run` records are rejected at filing. Evidence completeness and the unit digest are verified against the registry at `reviewed_commit`, freshness compares working-tree bytes on local runs, and unreachable/shallow reviewed commits are `unknown` (ancestry deliberately not required; blob equality is the proof).
- `scripts/section_audit/evidence.py`: self-invalidating evidence paths (changelogs, review files, other records, generated reports) are rejected in snapshots and records; nested unknown keys and malformed field types produce diagnostics instead of tracebacks; finding origin/resolution and supersede-sharing rules are cross-checked; free-text fields are scanned for credential-like patterns.
- `scripts/section_audit/report.py`: reports render coverage with a `Registry diagnostics` section (still exit 1) when only registry drift exists, group findings by unit and audit, include unit tests in impact relevance, derive registration points from `entry_points`, take `last_verified_commit` from governing records only, and share one import graph per inventory.
- `tests/section_audit/test_evidence.py`, `tests/section_audit/test_report.py`: verdict gating (template-only and blocked-supersedes-pass counterexamples), evidence completeness, unstaged-edit, shallow-clone, method/taxonomy/unit-digest and test-file staleness, historical deletion, two-audit partial rerun, self-invalidation, record hygiene, drifted-registry reports, grouped findings, fresh-inventory determinism, and impact test/entry-point coverage.
- `.agent/audit/README.md`: lineage policy (why ancestry is not required under squash merges), partial-as-unit-rollup, and drifted-registry report behaviour recorded.

## 2026-12-13 - Section audits P2: evidence records, coverage reports and impact

- `scripts/section_audit/evidence.py` (new): strict evidence-record schema and validation under `.agent/audit/records/`, human-completed `snapshot` templates (never certifying), Git blob and canonical-JSON digest fingerprints, and derived per-unit/per-audit coverage (`current`/`stale`/`unknown`/`never_reviewed`/`justified_na`) with superseding-link, partial-rerun and stale-plus-open finding handling. Records are appended, never edited.
- `scripts/section_audit/report.py` (new): deterministic coverage reports (Markdown/JSON, no timestamp; issue state labelled last observed) and `impact --base/--head` comparison (renames, affected units, ownership changes, new static callers, registration-point flags; dynamic-caller limits stated, never claimed complete).
- `scripts/section_audit/__main__.py`: `snapshot`, `report` and `impact` commands wired into the existing 0/1/2 exit-code CLI.
- `scripts/section_audit/inventory.py`: tracked blob OIDs recorded alongside modes for evidence fingerprints; `try_resolve_ref` helper for historical-commit freshness checks.
- `tests/section_audit/test_evidence.py`, `tests/section_audit/test_report.py` (new): synthetic three-commit proofs (watched change stales only affected cells, pure rename visibility, partial re-review, competing records, stale-plus-open findings, archived lookup by UUID, historical deletion, new callers, byte-identical reports) plus a marker-gated live-tree evidence check.
- `.agent/audit/README.md`, `.agent/scripts-index.md`: P2 contract, commands and status recorded; P3/P4/P5 remain unimplemented.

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
