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

## 2026-12-11 - Structure publication uses the shared graph dialect (#1220)

- `src/menhir/infrastructure/structure_queries.py` — select the dialect for document publication and indexed-binding refresh while preserving the Falkor identity and scan-generation guards.
- `tests/test_structure_queries.py` — verify that the Falkor dialect selects guarded writes and rejects stale claims.
- `tests/infrastructure/test_graph_backend_sync_guards.py` — remove the three retired backend-type checks from the baseline.
- `CHANGELOG-archive.md` — move older entries out of the active changelog.

## 2026-12-11 - Graph backend preflight expands dotenv references (#1234)

- `src/menhir/config/graph_backend_config.py`: honor the runtime dotenv expansion and shell precedence when selecting a graph backend.
- `tests/test_cli_setup_backend_choice.py`: cover interpolated backend values and shell precedence.
- `.agent/workflows/operations_runbook.md`, `.agent/workflows/backend-first-mcp.md`: document how startup selects the backend.

## 2026-12-09 - Engine-switch ratchet for shared code (#1220)

- `tests/infrastructure/test_graph_backend_sync_guards.py`: `_ENGINE_SWITCH_BASELINE` freezes today's ad-hoc engine
  switches per module (AST census: `isinstance(x, FalkorLiteRepository)`, the private `_is_falkor*` probe helpers,
  and `native` parameters; the engine-owning modules are exempt). New or grown entries fail with a pointer to
  `dialect_for(repo)` / `GraphBackend.dialect`; removed ones fail until the baseline is lowered. Tests only.

## 2026-12-09 - FalkorDB: retention pattern comprehensions no longer sit inside list-predicate lambdas (#1229)

- FalkorDB evaluates a pattern comprehension inside `any/all/none(x IN list WHERE ...)` without binding `x`, so the
  retention-source pattern matched graph-wide: one flagged source episode anywhere made every candidate look
  retention-protected. Fixed with the per-node projection shape (`UNWIND nodes AS x WITH n, x, (<guard x>) AS r WITH n,
  collect(r)`, then fold the list) in `nominate_retire_candidates_falkor` (retire nomination found nothing) and in the
  native branch of `retire_memory` (probe and write refused every retire as `retention_protected`). Neo4j rendering is
  unchanged.
- `tests/infrastructure/test_retire_lambda_pattern_parity.py`: both-engine parity for nomination and `retire_memory`
  (single memories and episode pairs, with an unrelated flagged source in the graph).
- `tests/infrastructure/test_pattern_comprehension_lambda_guard.py`: offline guard that renders the FalkorDB builders
  and fails when a pattern comprehension names a lambda variable inside the lambda body.

## 2026-12-09 - Engine argument of the shared Cypher fragment helpers is required (#1220)

- `view_live_provenance_cypher`, `memory_retired_cypher`, `default_recall_visibility_cypher` (its `native=None`
  inference from `incoming_evidence` is gone), `destructive_retention_allowed_cypher`,
  `source_retention_protected_cypher`, `mutable_eligibility_cypher`, `memory_recency_cypher` and
  `view_provenance_live_field` take a keyword-only `native: bool` with no default. Neo4j rendering is unchanged.
- Fixes five operations that sent Neo4j-only Cypher to FalkorDB: `flag_memory`, `View list_views`,
  `fetch_relevant_pending_episodes` (retired predicate), `promote_memory` and `record_stale_anchor_verification`
  (literal `datetime()` replaced by `dialect.now`).
- `tests/infrastructure/test_engine_argument_guard.py`: AST guard (every helper call passes `native=`; no new
  defaulted `native` parameters, explicit allowlist that can only shrink). `tests/test_cypher_helper_rendering_stable.py`
  pins the Neo4j rendering by digest. `tests/infrastructure/test_recall_visibility_engine_parity.py`: both-engine parity.
- `_SHARED_CODE_BASELINE`: `datetime(` lowered in `memory_queries.py` (23 -> 22) and `tool_event_repository.py` (1 -> 0).
