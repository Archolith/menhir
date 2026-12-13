## 2026-12-12 - Split cli/setup into core and topic modules (stacked)

- `src/menhir/cli/setup.py` (987 lines) is now a facade re-exporting
  the full original surface from `cli_setup_core.py`
  (`SetupError`/`SetupItem`, provider/compose key tables, and
  `_restrict_secret_file` — moved here to break an apply/command
  import cycle) and seven modules (`_env`, `_falkor`, `_envwrite`,
  `_discovery`, `_apply`, `_interactive`, `_command`), largest 228
  lines. Bodies moved verbatim; module name set (64), all 30
  signatures, and the original 13-name `__all__` (as a subset)
  unchanged.
- Backend-choice test seams retargeted from the facade to the
  resolving submodules (`cli_setup_interactive`/`_apply`/`_falkor`).
  Also fixed in this stack: the autouse saga-latch reset in
  `tests/conftest.py` now clears `runtime_saga` (where the latch
  lives post-#1286) instead of only the runtime facade's stale copy,
  which had made refusal poisoning xdist-scheduling-dependent.
  `scripts/quality_ratchet_baseline.json` redistributed with rule
  totals unchanged (import-cycle modules +1: `_command` joins the
  existing lazy component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split recall_support into core and topic mixins (stacked)

- `src/menhir/services/recall_support.py` (964 lines) is now a facade
  keeping shutdown/task-tracking/scheduling, composing
  `recall_support_core.py` (logger only, name preserved) and four
  mixins (`_rehydration`, `_pending`, `_adjacency`, `_frontier`),
  largest 410 lines. Bodies moved verbatim except one documented
  word: `_pending_fallback_results` reaches its static sibling through
  `RecallPendingMixin` (its owning class here) instead of the composed
  class name. All signatures unchanged.
- `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split view_models into core and kind modules (stacked)

- `src/menhir/infrastructure/view_models.py` (972 lines) is now a facade
  re-exporting the full original surface from
  `view_models_core.py` (constraint-error guard, `ViewKind` ABC base,
  enums, shared stamps/helpers incl. tail normalization helpers; logger
  name preserved) and two kind modules (`_basic`: Counter/Timeline/
  AdmissionAudit kinds; `_scalar`: scalar-display helpers +
  ScalarState/ScalarHistory kinds), largest 417 lines. Bodies moved
  verbatim; all kind classes' attribute sets, names, and signatures
  unchanged.
- cf56 structural check retargeted to `view_models_scalar.py` (where
  `ScalarStateKind.VALUE_KINDS` now lives).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split counting_consolidation into core and topic modules (stacked)

- `src/menhir/services/counting_consolidation.py` (981 lines) is now a
  facade re-exporting the full original surface from
  `counting_consolidation_core.py` (prompt constants, graph protocols,
  `CountingConsolidationConfig`, perceiver-version helpers; logger name
  preserved) and three modules (`_run`, `_decide`, `_rebuild`), largest
  379 lines. Bodies moved verbatim; module name set and all signatures
  unchanged (facade `__all__` is a superset of the original 13-name
  list, which is preserved verbatim as a subset).
- `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  unchanged (import-cycle modules +3: the new run/decide/rebuild modules
  join the existing lazy component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split core/runtime into core and lifecycle modules (stacked)

- `src/menhir/core/runtime.py` (1,084 lines) is now a facade
  re-exporting the full original surface from `runtime_core.py`
  (logger name preserved, init/saga-gate timeouts) and five modules:
  `_startup` (initial scan + artifact reconcile), `_saga` (dispatcher,
  admission refusal global with its mutators, backlog recovery),
  `_scheduler` (scheduler start/stop, orphan recovery), `_shutdown`
  (cleanup/shutdown), `_init` (service initialization, bootstrap,
  MCP lifespan, start/stop). Largest module is 363 lines. Bodies moved
  verbatim; module name set and all signatures unchanged.
- Patch seams retargeted to owning modules: scheduler construction
  patches → scheduler module, `_state` replacements → the same fake
  object installed in both init and scheduler modules (they read the
  singleton through separate bindings), saga-observe/capabilities/
  build/prepare/session patches → init module; OpenAI timeout
  allowlist entry → `runtime_init.py`.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split mcp/formatters into core and topic modules (stacked)

- `src/menhir/mcp/formatters.py` (1,008 lines) is now a facade
  re-exporting the full original surface from
  `formatters_core.py` (datetime coercion; logger name preserved) and
  five topic modules (`_queue`, `_memory`, `_episode`, `_warnings`
  plus scored-item helpers inside `_memory` -- the memory/scored pair
  cross-call, so they share one module). Largest module is 355 lines.
  Bodies moved verbatim; module name set and all signatures unchanged.
  `_stuck_count_cache` stays in `_warnings` with its only user.
- Patch seams retargeted to owning submodules (stuck-count cache
  resets/reads → warnings, retry telemetry → conflicts module via the
  scheduler-tasks split, effective-row patch → episode module, cf62
  index-write patch → structure module).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split api/auth into core and middleware mixins (stacked)

- `src/menhir/api/auth.py` (997 lines) is now a facade keeping
  `BearerAuthMiddleware.__init__` and its tier/loopback helpers,
  composing `auth_core.py` (path/tier constants, duplicate-header and
  identity/session helpers, `ClientPolicyDenied`, OAuth bearer —
  logger name preserved) and four mixins (`_session`, `_dispatch`,
  `_client_token`, `_oauth`), largest 331 lines. Bodies moved verbatim;
  middleware attribute set and all signatures unchanged.
- `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged. No seam retargets were needed (the
  cf27 `asyncio.to_thread` patch resolves through the stdlib module
  object either way).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split polyglot_treesitter into core and extraction modules (stacked)

- `src/menhir/infrastructure/polyglot_treesitter.py` (1,029 lines) is
  now a facade re-exporting the full original surface from
  `polyglot_treesitter_core.py` (language tables, parser-cache globals
  with their mutator, tree helpers; logger name preserved) and three
  extraction modules (`_symbols`, `_imports`, `_resolve` incl. the
  symbol index and call-edge extraction), largest 339 lines. Bodies
  moved verbatim; module name set and all signatures unchanged.
- `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  unchanged (import-cycle modules +4: the new submodules join the
  existing lazy component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split explorer/app into core, helpers, and router modules (stacked)

- `src/menhir/explorer/app.py` (1,035 lines) is now a facade keeping
  `create_app` (and its no-module-level-app rationale comment),
  re-exporting the full original surface from `explorer_app_core.py`
  (scrubbing response/templates, static dir, packet request model),
  `explorer_app_helpers.py` (backend delegations, redaction, guards),
  and `explorer_app_router.py` (`create_explorer_router` whole — the
  single 574-line registration function). Bodies moved verbatim;
  module name set and the ordered 36-route table verified identical.
- Explorer patch seams retargeted to owning modules (pending/telemetry
  stores → router/helpers, recall-lab runner → router).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split scalar_state_service into core and topic mixins (stacked)

- `src/menhir/services/scalar_state_service.py` (1,034 lines) is now a
  facade keeping construction, mode properties, and fold/current reads,
  composing `scalar_state_service_core.py` (assertion/view protocols,
  slot/audit helpers, logger name preserved) and three mixins
  (`_rebuild`, `_repair`, `_reconcile`), largest 372 lines. Bodies moved
  verbatim; service attribute set and all signatures unchanged.
- `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged. No census retargets were needed.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.
