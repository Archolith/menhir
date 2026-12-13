## 2026-12-13 - Preview and stage project structure from a local scanner

- Added a standalone scanner and `menhir sync . --check --observation` for offline review.
  Use `--send-observation PROJECT_KEY` to send structural metadata to an enabled MCP receiver.
  A validation receipt leaves the graph unchanged. Plain sync still uploads source archives.
- The observation is lossless for the scan: it carries signatures, first docstring lines,
  descriptions, decorators, overloads, every edge and all coverage lists, and
  `observation_to_scan` rebuilds the `ProjectScanResult` so remote and local ingest write the
  same graph. Validation enforces safety bounds and refuses the whole observation instead of
  dropping rows. No file contents or source bodies are sent. A signature ends where the
  declaration's body begins (tree-sitter languages cut at the body node, whitespace collapsed,
  160 characters at most); a declaration with no body keeps its first source line. Scanner
  schema version 13 invalidates stored fingerprints so projects re-scan.
- Local `ingest_project` continues to use the shared scanner directly.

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

## 2026-12-12 - Split _turn_evidence_cypher into core and topic modules

- `src/menhir/infrastructure/falkor_backend/_turn_evidence_cypher.py`
  (996 lines) is now a facade re-exporting the full original surface
  from `_turn_evidence_cypher_core.py` (time helpers,
  `advance_keys_cypher_falkor`) and four modules (`_evidence`,
  `_counting`, `_purge`, `_receipts`), largest 320 lines. Bodies
  moved verbatim; module name set (45) and all 19 signatures
  unchanged.
- Auto-mutation census keys and the sync-guard `EXISTS {` count
  retargeted to the owning submodules (purge/counting/receipts).
  `scripts/quality_ratchet_baseline.json` redistributed with rule
  totals unchanged (import-cycle modules +5: the new submodules
  join the existing lazy component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split backend_protocol into section protocols

- `src/menhir/core/backend_protocol.py` (950 lines) is now a facade
  composing `MemoryBackend` from seven section protocols
  (`_ingest`, `_recall`, `_structure`, `_ops`, `_telemetry`,
  `_todos`, `_temporal`), largest 204 lines. All 99 method
  signatures moved verbatim; `dir(MemoryBackend)`, signatures, and
  runtime-checkable `isinstance` semantics unchanged.
- `scripts/quality_ratchet_baseline.json` redistributed with rule
  totals and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split cli/setup into core and topic modules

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

## 2026-12-12 - Split recall_support into core and topic mixins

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

## 2026-12-12 - Split view_models into core and kind modules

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

## 2026-12-12 - Split counting_consolidation into core and topic modules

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

## 2026-12-12 - Split core/runtime into core and lifecycle modules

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
