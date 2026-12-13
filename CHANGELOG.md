## 2026-12-12 - Split routes_support into core helpers and model modules (stacked)

- `src/menhir/api/routes_support.py` (1,047 lines) is now a facade
  re-exporting the full original surface from `routes_support_core.py`
  (tier/backend/session helpers, logger name preserved) and five model
  modules (`_recall`, `_context`, `_tool_events`, `_status`, `_admin` --
  the last keeping the backend-method tier tables with their
  module-level assert). Largest module is 262 lines. Bodies moved
  verbatim; module name set, all 44 pydantic model field sets, and
  helper signatures unchanged.
- Backend-scrub and pin-scope patch seams retargeted to the core module
  (where `_get_backend`/`_resolve_namespace` now resolve their
  collaborators). `scripts/quality_ratchet_baseline.json`
  redistributed with rule totals and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split scheduler_tasks into core and job-area modules (stacked)

- `src/menhir/services/scheduler_tasks.py` (1,055 lines) is now a facade
  re-exporting the full original surface from
  `scheduler_tasks_core.py` (logger name preserved, classification
  constants) and six job-area modules (`_queue`, `_conflicts`,
  `_counters`, `_consolidate`, `_structure`, `_telemetry`), largest 257
  lines. Bodies moved verbatim; `_PROJECT_INDEX_PATH` stays with its
  only writer in `_telemetry`.
- Patch seams and source-reading tests retargeted to owning submodules:
  `record_failure_event` → conflicts, counting-consolidation runners →
  consolidate, project-index path patches (incl. the autouse conftest
  fixture) → telemetry, cf99 AST scans across the split, cf257
  structure-writer census, and gate/scalar plumbing paths → consolidate.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split backend_client_ops into topic mixins (stacked on #1277)

- `src/menhir/core/backend_client_ops.py` (1,062 lines) is now a facade
  composing seven topic mixins (`_queue`, `_recall`, `_records`,
  `_conflicts`, `_operator`, `_todos`, `_candidates`) over the original
  imports, largest 219 lines. Bodies moved verbatim; the composed
  `BackendClientOpsMixin` attribute set and all 100 signatures
  unchanged. First split stacked on the previous decomp PR (#1277)
  instead of branching off main, so CI validates on this tip.
- `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split api/routes into core router and handler modules

- `src/menhir/api/routes.py` (1,204 lines) is now a facade re-exporting
  the full original surface from `routes_core.py` (shared `router`,
  logger name preserved, internal-backend prefix) and seven handler
  modules (`_system`, `_recall`, `_bootstrap`, `_ingest`,
  `_tool_events`, `_mutations`, `_admin`) imported in original file
  order, so route registration order is unchanged — verified: all 31
  routes (path/methods/endpoint, in order) identical pre/post. Bodies
  moved verbatim.
- Backend/tier/runtime-context patch seams in tests retargeted to the
  owning handler modules (whole-file fixtures patch every module that
  resolves `_get_backend`).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split maintenance_scheduler into core and lifecycle mixins

- `src/menhir/services/maintenance_scheduler.py` (1,222 lines) is now a
  facade keeping the `@dataclass MaintenanceScheduler` field block
  verbatim (84 fields, order/defaults unchanged) and `_ProjectionLane`,
  composing `maintenance_scheduler_core.py` (constants,
  `_LeaseLostDuringJob`, `_JobState`, logger name preserved) and four
  mixins: `_startup` (incl. `__post_init__`), `_lease`, `_runloop`,
  `_jobs`. Largest module is 403 lines.
- Patch seams and source-reading tests retargeted to owning submodules
  (telemetry patches → runloop, job-factory patches → jobs, erasure-job
  patch → runloop, cf100 renewal count / cf166 registration / plumbing /
  reserved-key census across the split). OpenAI timeout allowlist
  redistributed (lease 1 + runloop 2).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split view_write_repository into core and writer mixins

- `src/menhir/infrastructure/view_write_repository.py` (1,245 lines) is
  now a facade keeping `KINDS`, `__init__`, and the small execution
  helpers, composing `view_write_repository_core.py` (constraint-error
  guard, logger name preserved, lost-update prefix,
  `ViewWriteConflict`) and four mixins (`_anchors`, `_write`,
  `_provenance`, `_fact_provenance`), largest 446 lines
  (`_write_version` alone). Bodies moved verbatim; repository attribute
  set, signatures, and `KINDS` unchanged.
- Erasure copier registry, auto-mutation census, and sync-guard
  baselines redistributed to the owning submodules (totals preserved).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  unchanged (import-cycle modules +1).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split bench_runs into core constants and topic modules

- `src/menhir/explorer/bench_runs.py` (1,470 lines) is now a facade
  re-exporting the full original surface from `bench_runs_core.py`
  (module constants, logger name preserved) and seven topic modules
  (`_helpers`, `_checkpoint`, `_identity`, `_audit`, `_catalog`,
  `_reader`, `_outcomes`), largest 340 lines. Bodies moved verbatim;
  module namespace (55 names) and all 31 signatures unchanged.
  `_CACHED_CATALOG` lives with its only user in `_outcomes`; the
  bench-runs cache-reset fixture retargets there.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split the Falkor consolidation cypher module into topic modules

- `src/menhir/infrastructure/falkor_backend/_consolidation_cypher.py`
  (1,612 lines) is now a facade re-exporting the full original surface
  from `_consolidation_cypher_helpers.py` and six topic modules
  (`_decay`, `_gates`, `_session`, `_conflicts`, `_resolution`, `_resolve`),
  largest 395 lines (`resolve_conflict_group_falkor` alone). Bodies moved
  verbatim; module namespace (59 names) and all 35 signatures unchanged.
- Erasure copier registry and auto-mutation census entries retargeted to
  the owning submodules. `scripts/quality_ratchet_baseline.json`
  redistributed with rule totals unchanged (import-cycle modules +7: the
  new submodules join the existing lazy component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split anchored_time into core constants and topic modules

- `src/menhir/infrastructure/anchored_time.py` (1,385 lines) is now a
  facade re-exporting the full original surface from
  `anchored_time_core.py` (all module-level constants, logger name
  preserved) and seven topic modules (`_prompt`, `_calendar`,
  `_placement`, `_clause`, `_since`, `_items`, `_planning`), largest 311
  lines. Bodies moved verbatim; `_two_options` moved to placement with its
  only caller. Module namespace (142 names) and all 64 signatures
  unchanged.
- Item-isolation/overflow patch seams retargeted to the planning/since
  submodules; the planning-error frame assert follows the moved code.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split backend_runtime_data_ops into topic sub-mixins

- `src/menhir/core/backend_runtime_data_ops.py` (1,404 lines) is now a
  70-line facade keeping the module imports/logger and composing seven
  topic sub-mixins (`_queue`, `_admin`, `_delete`, `_recall`, `_records`,
  `_ingest`, `_structure`), largest 309 lines. Bodies moved verbatim;
  `RuntimeProviderDataOpsMixin` name, signatures, and instantiability
  unchanged.
- Test patch seams and source-reading tests retargeted to the owning
  submodules (pinned-namespace/ownership patches, cf257 tier/error patches,
  structure-writer census, cf98/cf103 source checks).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.
