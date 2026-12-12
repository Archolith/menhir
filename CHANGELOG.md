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
