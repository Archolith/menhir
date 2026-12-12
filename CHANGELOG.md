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

## 2026-12-11 - Split the graphiti_client god file into core and client mixins

- `src/menhir/infrastructure/graphiti_client.py` (1,685 lines) is now a
  `@dataclass` facade owning fields, `__post_init__`, and breaker properties,
  composing construction/add-episode/search mixins, plus
  `graphiti_client_core.py` (fork import guard, constants, helpers; logger
  name preserved) and `graphiti_client_breakers.py` (guarded embedder/
  cross-encoder wrappers). Bodies moved verbatim; signatures unchanged.
- Test patch seams retargeted to owning submodules (construction collaborators,
  entity-types warning flag, lifecycle-event recording).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals and
  import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the work_artifact_base god file into core and repository mixins

- `src/menhir/infrastructure/base/work_artifact_base.py` (1,872 lines) is now a
  facade composing eight mixins over `work_artifact_base_core.py`
  (`_safe_namespace_filter`): write, snapshots, sources, register,
  relationships, questions, declarations, and reads (including the abstract
  backend surface, still registered via ABC mixins). The facade keeps the
  docstring, `_CONSTRAINT_ERRORS`, field annotation, and `__init__` verbatim;
  bodies moved verbatim and the write↔register cycle was broken by moving
  `_write_locations` ownership to the write module.
- Census relocations: auto-mutation, cf127 baseline (8 redistributed), cf150
  consumer list (five modules), cf48 source checks (family-wide read).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals and
  import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the project_scanner god file into core and section modules

- `src/menhir/infrastructure/project_scanner.py` (1,923 lines) is now a facade
  owning `ProjectScanner`, plus six section modules: `project_scanner_core.py`
  (dataclasses, constants, contained-read helpers; logger name preserved),
  `_classification`, `_dependencies`, `_imports`, `_edges`, and `_symbols`.
  Bodies moved verbatim; signatures and imports unchanged.
- Test patch seams retargeted to owning submodules (contained-read text,
  host-system-path check, key-file cap). No census baselines changed
  (scanner files score zero there); `scripts/quality_ratchet_baseline.json`
  redistributed with rule totals and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the graphiti_extraction_policy god file into topic modules

- `src/menhir/infrastructure/graphiti_extraction_policy.py` (2,448 lines) is now a
  facade re-exporting the original surface from nine topic modules: core (receipt
  types/constants, logger name preserved), receipt, endpoints, payload,
  instructions, repair_context, self_binding, clients, and anchored_time.
  Bodies moved verbatim; the two naive import cycles were broken by ownership
  (self-label constants and anchored-time attach helpers in core, apply helpers
  with the clients runner).
- Test patch seams retargeted to owning submodules (extract_nodes_and_edges,
  anchored-time application, deepcopy); producer-census keys relocated.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  unchanged (anchored_time joins the existing import-cycle component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the enrichment_steps god file into pipeline-step modules

- `src/menhir/services/enrichment_steps.py` (2,220 lines) is now a facade re-exporting
  the original module surface from eight step modules: `enrichment_steps_context.py`
  (EnrichmentContext, shared logger), `_helpers`, `_early` (steps 1-2), `_extraction`
  (step 3 + source-memory embedding), `_repair` (edge-fact repair + anchoring),
  `_finalize` (step-4 fenced-write/mark-ready helpers), `_stamp`, and `_failure`
  (step 5 + timeout-bounded add_episode). Bodies moved verbatim; the logger keeps its
  original name. `stamp_and_finalize` remains one 487-line function (follow-up).
- Tests patching names on the old module now patch the owning submodule(s)
  (telemetry seams, extraction-receipt and fence helpers, capture helpers, embed
  timeout); source-text tests read the owning step modules.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals unchanged
  and no new import-cycle modules.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the episode_lifecycle god file into core and repository mixins

- `src/menhir/infrastructure/episode_lifecycle.py` (2,777 lines) is now a facade
  composing eight mixins over `episode_lifecycle_core.py` (shared constants,
  helpers, and the `_EpisodeGraphTime` clock base; logger name preserved):
  pending, twins, embedding, evidence, claim, ready, processing, and self.
  Bodies moved verbatim; construction and signatures unchanged.
- Census/registry relocations: erasure-fence registry, auto-mutation and retire
  censuses, cf127/sync-guard baselines (totals preserved), Graphiti coverage
  ratchet (writers counted across the family), cf158 converted sites, and the
  cf200 call-site list. `scripts/quality_ratchet_baseline.json` redistributed
  with rule totals unchanged (nine modules join the existing cycle component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the memory_graph_adapter god file into delegate mixins

- `src/menhir/infrastructure/memory_graph_adapter.py` (2,803 lines, 317 methods) is now a
  387-line `@dataclass` facade composing 17 delegate mixins
  (`memory_graph_adapter_<topic>.py`): episode intake/pending/links, memory queries,
  consolidation, episode reset, conflicts, structure, personal memory, counting,
  turn evidence, tool events, work artifacts, temporal/candidates, L4 artifacts,
  views, and merge. The facade keeps the dataclass fields (including
  `STRUCTURE_QUERY_TYPES`), backend wiring in `__post_init__`, the schema-bootstrap
  section, and `record_admission_audit` (its `_sleep` seam stays monkeypatchable
  on this module). Method bodies moved verbatim; signatures and imports unchanged.
- Census tests relocated to the owning mixins: `tests/test_auto_mutation_census.py`,
  `tests/test_memory_retire_census.py`,
  `tests/infrastructure/test_cf257_identity_transfer.py`;
  `test_graph_access_boundary.py` and `test_high_wave1_remediation.py` now scan/count
  over all `memory_graph_adapter*.py` modules; `test_merge_proposal_offloop_872.py`
  and `test_self_identity.py` exempt the adapter module family by prefix.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals unchanged
  (two new modules join the adapter's existing import-cycle component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the typed_scalar_rules god file into topic modules

- `src/menhir/services/typed_scalar_rules.py` (3,145 lines) is now a facade re-exporting
  the original module surface from ten topic modules: `typed_scalar_rules_source.py`,
  `_prompt`, `_proposal`, `_grounding`, `_parse`, `_gate`, `_commit`, `_semantics`,
  `_temporal`, and `_binding`. Function bodies moved verbatim; imports and signatures
  unchanged, including the private names tests import from the facade.
- Two import cycles in the naive slicing were broken by ownership, not lazy imports:
  `_req_episode_index` moved to the proposal module, the gate decision types/constants
  to the gate module, `_occurrence_count_value` to parse, and binding's
  `TypedScalarProposal` import is TYPE_CHECKING-only (annotation-only use).
- `tests/test_high_wave5_explorer_domain.py` — the normalized-frequency source check now
  reads `typed_scalar_rules_parse.py`. `scripts/quality_ratchet_baseline.json` —
  redistributed per file with rule totals unchanged and no new import-cycle modules.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the memory_queries god file into topic modules

- `src/menhir/infrastructure/memory_queries.py` (4,074 lines) is now a short facade:
  `MemoryQueryRepository` composes the topic mixins and re-exports the module-level
  constants and helpers other code imports from it, so public signatures and import
  paths are unchanged.
- New `memory_queries_core.py` (shared constants/helpers and `MemoryQueryBase`) and the
  topic modules `memory_queries_overview.py`, `memory_queries_flagged.py`,
  `memory_queries_episode_search.py`, `memory_queries_timeline.py`,
  `memory_queries_candidate.py`, `memory_queries_provenance.py`,
  `memory_queries_retention.py`, `memory_queries_derived.py`,
  `memory_queries_rederive.py`, `memory_queries_erasure.py`, and
  `memory_queries_namespace_erase.py` — method bodies moved verbatim. The largest
  remaining file is the erasure module (597 lines, dominated by the scalar-cascade
  method, a follow-up extraction).
- Census/ratchet tests updated for the new locations with totals preserved:
  `tests/test_cf127_tenancy_scope_predicate.py` (23 hand-written predicates redistributed;
  reads 21 because the scanner's SET-clause state no longer spans the old boundaries),
  `tests/infrastructure/test_graph_backend_sync_guards.py`, `tests/test_auto_mutation_census.py`,
  `tests/infrastructure/test_engine_argument_guard.py`, `tests/test_memory_retire_census.py`,
  `tests/test_memory_retired_reads.py`, `tests/test_counting_consolidation.py`,
  `tests/test_graphiti_coverage_ratchet.py`, and `scripts/quality_ratchet_baseline.json`
  (rule totals unchanged; the new modules join the import-cycle component `memory_queries`
  was already in).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.
