## 2026-12-14 - Section audits P5: S7.2 ownership mapping

- Section-audit registry: new units S7.2.1 (circuit breaker and provider-refusal classification: `circuit_breaker.py`, `openai_rate_limit.py`), S7.2.2 (OpenAI-compatible call seam, request shaping and model profiles), S7.2.3 (Graphiti fork pin guards and client construction), S7.2.4 (breaker-guarded embedder and reranker, embedding cache), S7.2.5 (Graphiti `add_episode` wrapper), S7.2.6 (Graphiti LLM adapter, request ceiling and retry policy), S7.2.7 (outbound DNS cache transport), S7.2.8 (synchronous chat seam) and S7.2.9 (`LLMAdapter` lifecycle chat, providers and `ProviderConfig`). 16 paths moved out of `baseline.json` (266 to 250). Mapping only: no source behaviour changed.
- Deviations from the spec: S7.2.5 is kept as its own unit because tests exercise the wrapper (`tests/test_graphiti_client.py` calls `GraphitiClient.add_episode`, `tests/test_entity_kinds.py` patches `graphiti_client_add_episode` and `tests/services/test_add_episode_timeout_cancels_before_retry.py` patches its telemetry call); `tests/infrastructure/test_falkor_native_publication.py` does not import it and is not listed. The spec's `pyproject.toml` pin watch for S7.2.3 is not possible because watches must be tracked `.py` source paths, so the pin (`archolith-graphiti-core==0.32.1.post5`, `pyproject.toml:17`) is cited in the S7.2.3 responsibility and I4. The spec's `telemetry/` watch is the single file `telemetry/__init__.py`. Several spec line cites were corrected against current code (for example the provider refusals in `graphiti_client_construction.py` are at 107-119, the temperature pin is at 160, and the S7.2.6 retry loop sits at 552-669). The spec's stale-name note about `RateLimitedChatClient` was dropped: the alias exists at `graphiti_llm_adapter.py:376`. `graphiti_resolution_policy.py` is named in the S7.2 code anchor but is mixed resolution policy, so it stays in the baseline and is only watched.
- Left in the baseline: `graphiti_resolution_policy.py`, `observability.py`, `graphiti_helpers.py`, the replay and observation evidence files, `embedding_dimensions.py` and `core/runtime_preflight_providers.py`. Files owned elsewhere were not touched: `graphiti_client_search.py` (S3.1.1), `view_embedder.py` (S2.2.6), `graphiti_extraction_policy*.py` and `graphiti_edge_invalidation.py`.
- Known gaps are recorded under possible-issue #1315, not fixed. Also noted while reading: `graphiti_client.py:30` re-exports `_ENTITY_TYPES_UNSUPPORTED_WARNED` by value, but `graphiti_client_add_episode.py:291` rebinds the module global, so the facade copy goes stale (tests patch the `add_episode` module attribute); the error messages at `graphiti_client_core.py:208` and `:234` name older minimum fork versions than the pin (both say "or later").
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S7.1 ownership mapping

- Section-audit registry: new units S7.1.1 (graph drivers: `neo4j.py`, `falkor.py`, `falkor_atomic.py`), S7.1.2 (Cypher dialect and query builder), S7.1.3 (schema, constraints and readiness), S7.1.4 (vector indexes and Graphiti vector search), S7.1.5 (graph backend port and repository contracts), S7.1.6 (backend facades and factories), S7.1.7 (`MemoryGraphAdapter` facade) and S7.1.8 (runtime assembly in `core/bootstrap.py`). 18 paths moved out of `baseline.json` (284 to 266). Mapping only: no source behaviour changed.
- Deviations from the spec: invariants were re-read against current code and several citations corrected (the `falkor_atomic.py` refusal of reads, CALL and UNION is at 240-256, not only 84-99; a failed vector query invalidates the catalog only for vector-query errors; `keep_only_keys` on Falkor renders `SET x = {}` where `remove_keys` renders `SET x += {}`); the spec's "only path that creates the scalar-state indexes" claim was reworded to the `activate_scalar_state` docstring because it was not verified across the codebase; the structure-publication code at the end of `falkor.py` is mixed content and S7.1.1 makes no claim about it; `config/graph_backend_config.py` is watched only. The spec's "Backfill for already-committed units" section was already done in commit 71908833 and is skipped.
- Left in the baseline: the mixed and responsibility-owned backend modules (`falkor_backend/*` and `neo4j_backend/*` other than the four facade files, `memory_graph_adapter_*.py` mixins, `graph_telemetry.py`, `graph_write_plan.py`) and `config/graph_backend_config.py`.
- Known gaps are recorded under possible-issue #1319, not fixed: `open_graph_store()` with no settings reaches `neo4j_connection_options` (`graph_backend.py:808-822`), which dereferences `settings` when it is None; `vector_indexes.py:179` and `:235` detect Falkor through `execute.__self__`; `falkor_schema.py:142-158` counts RANGE indexes by property presence rather than by name; `neo4j_backend/schema_structure.py:81` imports `PhaseOneSchemaResult` through the `memory_graph_adapter` facade although it is defined in `schema.py`; the structure-publication code at the end of `falkor.py` sits in the driver module.
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S6.4 ownership mapping

- Section-audit registry: new units S6.4.1 (scheduler runtime, startup, state, stop and force takeover, plus the `pause_scheduler`, `resume_scheduler` and `force_scheduler_takeover` MCP tools), S6.4.2 (scheduler run loop and job execution), S6.4.3 (scheduler lease store), S6.4.4 (scheduler job tasks and dependency protocols), S6.4.5 (saga journal store), S6.4.6 (operation ownership, process liveness, writer heartbeat and outcomes), S6.4.7 (saga reconcile dispatcher, routing and outcomes) and S6.4.8 (reconciliation gate, preflight, startup recovery and operator tooling). 33 paths moved out of `baseline.json` (317 to 284). Mapping only: no source behaviour changed.
- Deviations from the spec: S6.4.4 does not own `services/scheduler_tasks_structure.py` (S5.1.3 already owns it); S6.4.4 and S6.4.2 watch it, and the structure-refresh invariants stay with S5.1.3. The invalid `services/maintenance_startup.py` entry point was replaced by `services/maintenance_scheduler_startup.py#MaintenanceStartupMixin.stop`. `cli/saga_ops.py` (S6.3.5) is watched by S6.4.8, never claimed; the coordinators, `scheduler_tasks_conflicts/core/queue` (S1.2.3) and `scheduler_tasks_consolidate` (S2.2.4) are watched only.
- Left in the baseline: `core/runtime_preflight*.py`, `services/artifact_reconciliation_service.py`, `domain/artifact_reconciliation*.py` and `infrastructure/consolidation_queries_maintenance.py` (outside S6.4 per the spec).
- Known gaps are recorded, not fixed: possible-issue #1312 (S6.4.2: four of the six `_run_*` helpers at `services/maintenance_scheduler_jobs.py:146-162` have no caller; S6.4.7: `saga_reconcile_outcomes.py` comments still say "reachable in CF-20a" and "reserved for CF-20b", and `saga_reconcile_dispatcher.py:443` says nothing enforces readiness until CF-20c although `core/runtime_saga.py:219-224` does; S6.4.8: `core/runtime_saga.py:170` logs "recovery is not active until CF-20c" on observe mode).
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S6.3 ownership mapping

- Section-audit registry: new units S6.3.1 (CLI entry point, serve ops, console and operator diagnostics), S6.3.2 (CLI setup and up flow), S6.3.3 (hook CLI, output and bootstrap), S6.3.4 (ingest CLI: plan, apply, replay, reextract, bolt URI and replay endpoint), S6.3.5 (saga CLI), S6.3.6 (Explorer app, router, taxonomy and the Neo4j/Falkor explorer read repositories), S6.3.7 (bench-run inspection, bench-inspection/v1, and `bench_graph_reads.py`), S6.3.8 (Recall Lab and the typed recall packet prototype), S6.3.9 (served Extraction Lab) and S6.3.10 (tool-usage CLI). 55 paths moved out of `baseline.json` (372 to 317). Mapping only: no source behaviour changed.
- Deviations from the spec: S6.3.5 lists `tests/test_saga_operator.py`, which reaches `saga_ops` only through `test_cli_help_lists_five_commands` (it invokes `saga --help`); S6.3.10 watches `api/mcp_remote.py` (where `production_tool_catalog` is imported from) instead of `api/contracts`; S6.3.2 has an extra invariant I11 for `cli_setup_command.py` and `cli_setup_env.py`; S6.3.9 was written from the code because the spec had no invariants for it.
- Left in the baseline: the 12 unwired extraction/shadow lab experiment files; `services/ingest_apply.py`, `services/ingest_stage_contracts.py`, `infrastructure/ingest_apply_runs.py` and `domain/ingest_manifest.py` (watched by S6.3.4); `infrastructure/telemetry/*` (watched only, S7.3); `env_file.py` and `privacy.py`.
- Known gaps are recorded in the invariants, not fixed: possible-issue #1309 (S6.3.3: `cli/hook.py:324` emits `event="Stop"` for the gated UserPromptSubmit path; S6.3.1: the `serve_ops.py:323,403` watchdog backoff never resets and `console.py:59-74` `_tail_lines` may return a partial first line, unverified; S6.3.7: an empty `MENHIR_BENCH_ACTIVE_RUN_ID` stays `""` in `bench_runs_outcomes.py:96-98`; S6.3.6: `_scope_badge`, `_node_kind` and `_graph_node_class` are duplicated in `explorer_app_helpers.py` and both backend explorer repositories).
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S6.1 ownership mapping

- Section-audit registry: new units S6.1.1 (runtime lifecycle), S6.1.2 (startup preflight), S6.1.3 (backend protocol seam), S6.1.4 (BackendClient HTTP adapter), S6.1.5 (RuntimeProvider adapter), S6.1.6 (REST app composition), S6.1.7 (REST route handlers and shared support), S6.1.8 (MCP remote transport), S6.1.9 (MCP contracts and tool base), S6.1.10 (MCP server, profiles and resources). 75 paths moved out of `baseline.json` (447 to 372). Mapping only: no source behaviour changes.
- Deviations from the spec: `api/routes_handlers.py` goes to S6.1.7 and its client-admin mint/list/revoke handlers are named as S6.2 strays; not owned and left in the baseline are `mcp/service_access.py`, the formatters, `core/bootstrap.py`, `core/ingest_guard.py`, `core/reader_identity.py`, `core/__init__.py`, `api/__init__.py`, `mcp/telemetry/*`, `core/runtime_saga.py` and `core/runtime_scheduler.py`. `backend_runtime_data_ops_ingest.py` and `_structure.py` stay with S5.1.3. `routes_bootstrap`, `routes_ingest`, `routes_tool_events`, `routes_support_admin`, `routes_support_tool_events`, `contracts_query_auth.py` and `tools/conflict/__init__.py` are owned elsewhere.
- Known gaps are recorded in the invariants, not fixed: possible-issue #1306 (S6.1.7: `_require_tier` passes a request with no tier and an unknown backend operation raises RuntimeError, a 500; S6.1.8: the always-visible tool list and the tier map are duplicated; S6.1.9: stale `mcp/server.py:63` reference and `FastMCP` in `contracts.py` `__all__` bound only under TYPE_CHECKING), possible-issue #1282 (S6.1.7: `RecallRequest.query` unbounded) and possible-issue #1274 (S6.1.7: `TurnEvidenceRequest.text` unbounded). Also recorded: namespace-less todo and artifact ops in S6.1.3 and S6.1.5, unfiltered dataclass construction in `backend_shared.py`.
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S5.3 ownership mapping

- Section-audit registry: new units S5.3.1 (anchor extraction and linking), S5.3.2 (Hook Center tool events and stale detection), S5.3.3 (stale-anchor advisory constants and labeling helper) and S5.3.4 (git change record value type). 7 paths moved out of `baseline.json` (454 to 447): `infrastructure/structural_anchoring.py`, `infrastructure/tool_event_repository.py`, `api/routes_tool_events.py`, `api/routes_support_tool_events.py`, `infrastructure/memory_graph_adapter_tool_events.py`, `services/stale_labeling.py`, `domain/git_staleness.py`. Mapping only: no source behaviour changes.
- Deviations from the parent scope: the routes and the adapter mixin go to S5.3.2 because the scope names `POST /api/tool-events`; `tests/test_diff_attachment.py` is not listed because it exercises no S5.3 module. `domain/git_staleness.py` is the S8.1 opt-in slice and S5.3.4 says in its responsibility that the module defines no staleness logic despite its name.
- Left in the baseline: mixed `infrastructure/falkor_backend/misc.py` (Falkor anchoring twins plus the personal-memory and consolidation watermarks, watched by S5.3.1) and `cli/hook.py`.
- Known gaps are recorded in the invariants, not fixed: possible-issue #1304 (S5.3.1: the anchor edge uuid is dashed on Neo4j and `.hex` on Falkor; S5.3.2: `ToolEventRequest` fields that no route reads and a `clear_file_dirty` with no `src` caller; S5.3.3: the duplicated `ALLOWED_VERIFICATION_OUTCOMES` and the hard-coded stale reason) and possible-issue #1286 (S5.3.3: `label_stale_anchors` has no production caller and recall inlines the label).
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S5.2 ownership mapping

- Section-audit registry: new units S5.2.1 (query_structure MCP tool), S5.2.2 (query path normalization) and S5.2.3 (structure read engine and coverage-aware impact). 4 paths moved out of `baseline.json` (458 to 454): `mcp/tools/recall/query_structure.py`, `domain/structure_paths.py`, `infrastructure/graph_structure_reads.py`, `infrastructure/structure_queries_reads.py`. Mapping only: no source behaviour changes.
- Deviation from the parent scope (`structure_queries*.py`): the structure graph writer (`structure_queries.py`, `_core`, `_project`, `_index`, `_cleanup`, `_writes`) is owned by S5.1.5, because the S5.2 scope covers the 13 query modes only. S5.2 units watch those files; `structure_queries_reads.py` is the one `structure_queries*` file S5.2 owns. `domain/structure_paths.py` is not in the S5.2 Code list but is the query-time path normalizer, so S5.2.2 owns it (anchoring-time path handling stays with S5.3).
- Left in the baseline: mixed modules `memory_graph_adapter_structure.py`, `core/backend_protocol_structure.py`, `core/backend_runtime_data_ops_structure.py`, `falkor_backend/coverage_structure.py`, `neo4j_backend/entity_reads.py`, `falkor_backend/backend_reads.py`, `falkor_backend/reads_provenance.py` (S7.1 rule); unwired `domain/structure_temporal.py` and `domain/structural_expansion.py`. The two live structure tests are not listed because they import only the writer facade.
- Known gaps are recorded in the invariants under possible-issue #1301: the tool's `documents` mode never passes `doc_type` and `_root_status` checks the server filesystem (S5.2.1); a single-letter first directory is read as a drive path (S5.2.2); a stale comment at `graph_structure_reads.py:304-308`, the routing split where documents, dependencies and cross_refs bypass `structure_reads()`, a stale `:1096` reference, and the unfiltered importer and test side in `query_imports`, `query_tests` and the blast-radius TESTS query (S5.2.3).
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S5.1 ownership mapping

- Section-audit registry: new units S5.1.1 (deterministic project scanner), S5.1.2 (polyglot Tree-sitter extraction), S5.1.3 (project ingest orchestration, MCP tool and structure watcher), S5.1.4 (project identity, root topology and structure write fence) and S5.1.5 (structure graph writer). 34 paths left `baseline.json` (492 to 458). S5.1.5 is a deviation from the S5.2 anchor `structure_queries*.py`: S5.2's scope covers only the 13 query modes, so the writer facade and its mixins (`structure_queries.py`, `_core`, `_project`, `_index`, `_cleanup`, `_writes`) and `falkor_backend/structure_writes.py` go to S5.1.5, while `structure_queries_reads.py` goes to S5.2. `path_containment.py` and `text_io.py` go to S5.1.1. The ingest and structure runtime-ops files go to S5.1.3 with their strays named (`ingest_document` and the `query_structure` routing, the latter an S5.2 stray). `memory_graph_adapter_structure.py` (mixed), `core/ingest_guard.py`, `structure_queries_reads.py` and the other S5.2 files, `domain/structure_temporal.py`, `infrastructure/structural_anchoring.py`, the backend factories and the `schema_structure` adapters stay in the baseline.
- Known gaps are recorded in the invariants, not fixed: possible-issue #1299 (S5.1.1: polyglot reads skip the 2 MB cap, gitignore negation is unsupported, a dead `.env` and port block; S5.1.2: the polyglot size cap; S5.1.3: the scan generation is bumped on every watcher cycle even when the scan is skipped, and the project name is taken from the raw path; S5.1.4: `raise_fence`, `lower_fence`, `clear_conflict` and `read_binding` have no caller in `src`) and possible-issue #1301 (S5.1.5: heat, `symbols_truncated` and the edge writes match on display name only, and some writer wrappers have no production caller).
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S4.3 ownership mapping

- Section-audit registry: new units S4.3.1 (work-artifact domain and shape contract), S4.3.2 (work-artifact persistence mixins and read/link/transition tools), S4.3.3 (pure reconciliation planner), S4.3.4 (reconciliation service, corpus scanner, source snapshots and relocation), S4.3.5 (todo persistence, lifecycle and tools on Neo4j and Falkor), S4.3.6 (todo location domain) and S4.3.7 (L4 institutional artifacts). 63 paths left `baseline.json` (555 to 492). `services/artifact_service.py`, the backend todo ops and protocol, and `services/saga_reconcile_*` stay in the baseline; the service is watched by S4.3.7 because nothing in `src` calls it.
- Known gaps are recorded in the invariants, not fixed: possible-issue #1294 (Falkor todo link whitelist and scan caps diverge from Neo4j in S4.3.5; the domain whitelist reaches Neo4j and the MCP tool only in S4.3.6) and possible-issue #1295 (locator lookup and `apply` carry no namespace in S4.3.4; `CREATED_FROM` ignores the namespace in S4.3.5; L4 artifacts have no namespace and the L4 adapter delegates have no production caller in S4.3.7). None of these paths is claimed tenant-scoped.
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P5: S4.2 ownership mapping

- Section-audit registry: new units S4.2.1 (conflict scan, LLM confirmation and stale auto-resolve), S4.2.2 (conflict group state persistence), S4.2.3 (conflict listing and resolution tools), S4.2.4 (resolution transaction, listing queries and bridges), S4.2.5 (review inbox) and S4.2.6 (operator warning acknowledgement and the warnings store). 16 paths left `baseline.json` (571 to 555). Mapping only: no source behaviour changes. The `_consolidation_cypher_*` Falkor modules go to the unit of their responsibility under the S7.1 ownership rule; `operator_warnings_store.py` goes to S4.2.6 as part of the ack lifecycle.
- Known gaps are recorded in the invariants under possible-issue #1293: `lifecycle_conflicts.py` carries 35 unused imports (S4.2.1); `resolve_conflict` asks for 5000 groups but listing clamps to the newest 200 in both backends, so older groups report "not found" (S4.2.3, S4.2.4); two lock property names guard the same member nodes and the Falkor member operations have no direct test (S4.2.2); `list_conflict_pairs` and `bridge_edges_for_node` have no production caller (S4.2.4).
- Left in the baseline: `mcp/formatters_warnings.py`, `core/backend_client_ops_conflicts.py`, `core/backend_runtime_admin_ops.py`, `infrastructure/memory_graph_adapter_conflicts.py` (S7.1 composition facade), `services/correlation_service.py`, `services/lifecycle_consolidation.py`, `infrastructure/consolidation_queries.py`, `infrastructure/consolidation_queries_core.py`, `falkor_backend/consolidation.py`, `falkor_backend/_consolidation_cypher.py`, `memory_queries_overview.py` and `mcp/tools/ops/get_memory_stats.py`; each serves more than one unit (the S4.2 units watch them).

## 2026-12-14 - Section audits P5: backend adapter backfill

- Section-audit registry: five single-responsibility backend adapter files moved from `baseline.json` (576 to 571) into the unit that owns their responsibility, under the S7.1 ownership rule. Mapping only: no source behaviour changes, no new unit ids, no test changes.
- S1.1.2 (TurnEvidence capture and episode admission) now owns `infrastructure/memory_graph_adapter_turn_evidence.py` and `infrastructure/falkor_backend/_turn_evidence_cypher_evidence.py` (invariants I6 to I8; `tests/infrastructure/test_falkor_tier3.py` added to its tests). S1.2.1 (enrichment queue, claims, leases) now owns `infrastructure/memory_graph_adapter_episode_pending.py` and `infrastructure/memory_graph_adapter_episode_reset.py` (I6 to I9). S2.2.5 (counting consolidation) now owns `infrastructure/memory_graph_adapter_counting.py` (I6, I7). Each file left the owning unit's `watches`.
- Left in the baseline because they mix units: `falkor_backend/turn_evidence.py` (turn evidence, counting, scalar lanes, build report, receipts), `falkor_backend/_turn_evidence_cypher.py` (re-export facade over S1.1.2, S1.3.3, S2.2.5 and ingest-receipt builders), `falkor_backend/_turn_evidence_cypher_core.py` (shared time and cursor helpers), `falkor_backend/_turn_evidence_cypher_receipts.py` (ingest receipt inventory and build-report integrity, not snapshot staging), `turn_evidence_repository_core.py`, `memory_graph_adapter_episode_links.py`, `episode_lifecycle_embedding.py` and `memory_graph_adapter_views.py`. No Neo4j-side counterpart was single-responsibility for these units.

## 2026-12-14 - Section audits P5: S4.1 ownership mapping

- Section-audit registry: new units S4.1.1 (candidate staging store and review transitions), S4.1.2 (PROMOTED ground-truth authority tool), S4.1.3 (truth vocabulary SSOT), S4.1.4 (user-tier admission gate and assertion spans), S4.1.5 (`get_provenance` receipt expansion), S4.1.6 (recall result provenance) and S4.1.7 (belief domain substrate). 15 paths left `baseline.json` (591 to 576). Mapping only: no source behaviour changes. Known gaps are recorded in the invariants under possible-issue #1292: `source_confidence` on a staged candidate is unbounded and survives approval (S4.1.1); the `promote_memory` write matches on uuid and scope only, and namespace safety rests on a separate pre-check and the backend pin check (S4.1.2); the `domain/truth/kinds.py` docstring is stale and `TruthAttestation`, `ReviewState` and the registry extension API have no production caller (S4.1.3); the gate's `_normalize_text` alias is unused (S4.1.4); `BeliefScorer` and the currentness policy are test-only (S4.1.7).
- Anchor drift: `domain/truth/assertion_spans.py` is named in the S2.1 code anchor, but S2.1's scope is scalar perception and the module's only production importer is the user-tier admission gate (`domain/truth/admission_gate.py`), so it is owned by S4.1.4. `domain/belief.py` moved to S4.1.7 as the S4.1 opt-in slice; only `QueryIntent`, `RecallBucket` and `EvidenceSignal` are live.
- Left in the baseline as unwired: `domain/admission.py`, `infrastructure/admission_source.py` and `services/typed_scalar_proposer_reviewer.py`; unwired code placement is deferred until after P5. Left in the baseline because each serves more than one unit (the S4.1 units watch them): `core/backend_client_ops_candidates.py`, `infrastructure/memory_graph_adapter_temporal_candidates.py`, `infrastructure/memory_queries_provenance.py`, `infrastructure/falkor_backend/reads_provenance.py`, `infrastructure/falkor_backend/lifecycle_and_repairs.py`, `infrastructure/graph_repository_contracts.py` and `infrastructure/memory_queries_retention.py`. `mcp/tools/ops/review_inbox.py` and `mcp/tools/conflict/` belong to S4.2, `infrastructure/memory_queries_candidate.py` to S3.1, and `infrastructure/graphiti_candidate_capture.py` is not the CANDIDATE tier.

## 2026-12-14 - Section audits P5: S3.5 ownership mapping

- Section-audit registry: new units S3.5.2 (startup bootstrap handshake), S3.5.3 (recall_history tool), S3.5.4 (recall_timeline), S3.5.5 (RecallService facade), S3.5.6 (Beacon evidence), S3.5.7 (Beacon subprocess and publication), S3.5.8 (Beacon generation and CLI), S3.5.9 (recall usefulness feedback) and S3.5.10 (token-budgeted context packing). The id S3.5.1 is retired in `history.json` (scalar authority moved to S3.6.1) and cannot be reused, so context packing takes S3.5.10. 19 paths left `baseline.json` (610 to 591). Mapping only: no source behaviour changes. Known gaps are recorded in the invariants: #1290 (the MCP `build_context` `max_tokens` is unbounded, an authority block that does not fit drops all later blocks, `decode_cursor`, `dump_evidence` and `RATABLE_OPERATIONS` have no production caller, and `_index_backed` is filed in the timeline module although candidate and episode search use it).
- `services/recall_service.py` moved from the baseline to S3.5.5, because the S3.5 parent names it. The S3.2 entry left it in the baseline. `api/routes_bootstrap.py` is owned by S3.5.2; its `POST /context` wrapper is the S3.5.10 operation and is named there as a stray. `infrastructure/memory_queries_timeline.py` is owned by S3.5.4.
- Left in the baseline: `services/recall_pipeline_history.py`, `infrastructure/memory_queries_flagged.py`, `infrastructure/falkor_backend/timeline.py`, `api/routes_support_context.py`, `mcp/lifecycle.py` and `core/runtime_support.py`, because each serves more than one unit; the S3.5 units watch them.

## 2026-12-14 - Section audits P5: S3.4 ownership mapping

- Section-audit registry: new units S3.4.1 (warden verdict model and chain), S3.4.2 (memory scope identity and conflict check) and S3.4.3 (assertion pipeline). 3 paths left `baseline.json` (613 to 610). Mapping only: no source behaviour changes. Known gaps are recorded in the invariants: #1289 (`AssertionPipeline` falls back to the default chain on an empty `wardens` list, the `unsettled_conflict` flag does not check `conflict_group_id`, `ExhaustionWarden` is not wired, its 0.4 attenuation is duplicated in `domain/exhaustion.py`, and the `domain/warden.py` module docstring still names it as the only warden).
- Left in the baseline: `domain/exhaustion.py`, because it is unwired in production (only `domain/warden.py` imports it and `ExhaustionWarden` is never instantiated in `src`); unwired code placement is deferred until after P5. S3.4.1 watches it. `services/recall_support_frontier.py` stays with S3.3.6 and `services/recall_support_adjacency.py` with S3.2.3; the S3.4 units watch them.

## 2026-12-14 - Section audits P5: S3.3 ownership mapping

- Section-audit registry: new units S3.3.1 (oracle contract and bounded executor), S3.3.2 (per-candidate oracle set), S3.3.3 (bitemporal fact producer), S3.3.4 (task intent, content role and affinity), S3.3.5 (log-space oracle combiner), S3.3.6 (recall oracle frontier) and S3.3.7 (evidence-kind mapping). 11 paths left `baseline.json` (624 to 613). Mapping only: no source behaviour changes. Known gap recorded in the invariants: #1288 (`OracleTarget.SAFETY` is unused, and comments cite an `EvidenceAnchorWarden` that does not exist, so no warden enforces provenance trust).
- `services/recall_support_frontier.py` moved from the baseline to S3.3.6, because about 64% of it is oracle frontier work. The S3.2 entry left it in the baseline; S3.2 units still watch it. Its facet pass and view-authority suppression planning are named in S3.3.6 as strays.
- Left in the baseline: `domain/structure_temporal.py`, because it has no production importer (unwired code placement is deferred until after P5). `services/recall_support_adjacency.py`, `services/rerank_oracle.py` and `services/cross_encoder_rerank.py` stay with S3.2; `services/assertion_pipeline.py`, `domain/warden.py`, `domain/exhaustion.py` and `domain/scope.py` stay for S3.4. S3.3 units watch them where relevant.

## 2026-12-14 - Section audits P5: S3.2 ownership mapping

- Section-audit registry: new units S3.2.1 (relevance scoring and retrieval trace record), S3.2.2 (pinned cross-encoder rerank), S3.2.3 (graph adjacency signal and recall reinforcement) and S3.2.4 (stale count-lead attribute relation). 7 paths left `baseline.json` (631 to 624). Mapping only: no source behaviour changes. Known gaps are recorded in the invariants: #1285 (the trace marks every candidate as surviving the floor under rerank) and #1286 (dead `_DEFAULT_RECENCY_LAMBDA`, `context_node_ids` supplied by no caller).
- Left in the baseline with the units watching them where relevant: the mixed recall coordinators (`recall_pipeline_run.py`, `recall_pipeline_core.py`, `recall_support_frontier.py`, `recall_policies.py`, `recall_service.py`, `recall_support.py`), `domain/recall.py`, `domain/retrieval_tuning.py` and `infrastructure/memory_queries_provenance.py`. `services/stale_labeling.py` and `domain/git_staleness.py` stay for S5.3 and `domain/oracles.py` for S3.3. `tests/infrastructure/test_reranker_rate_limit.py` is not listed: it tests the Graphiti LLM reranker, not the cross-encoder.

## 2026-12-14 - Section audits P5: S3.1 ownership mapping

- Section-audit registry: new units S3.1.1 (entity hybrid search, BM25 plus cosine), S3.1.2 (opt-in facet candidate lane and rank fusion), S3.1.4 (source-memory episode lane and `recall_memories` compact bounding) and S3.1.5 (pending-episode injection and observation dedup). 10 paths left `baseline.json` (641 to 631). Mapping only: no source behaviour changes. S3.1.3 (file_context structural-neighbor injection) is not created: its only planned file, `services/recall_support_rehydration.py`, is already owned by S1.3.1, and a unit must own at least one file.
- Left in the baseline with the units watching them where relevant: the mixed recall modules (`recall_pipeline_run.py`, `recall_pipeline_core.py`, `recall_pipeline_history.py`, `recall_pipeline_notes.py`, `recall_pipeline.py`, `recall_support_frontier.py`, `recall_service.py`, `recall_support.py`, `recall_policies.py`, `api/routes_recall.py`, `retrieval_tuning.py`, `memory_queries_candidate.py`, the Falkor and Neo4j `memory_reads.py`, `recall_visibility.py`, `structural_memory.py`), `structural_expansion.py`, `structure_temporal.py`, `structural_anchoring.py` (S5.3) and `count_anchor_hint.py` (S3.5). `facet_derivation.py` stays with S3.6.1. Known gaps are recorded in the invariants: #1281 (isolated-lane fallback maps the default silo to all groups; the facet query has no namespace filter).

## 2026-12-14 - Section audits P5: S2.1 ownership mapping

- Section-audit registry: new units S2.1.1 (row extraction, parsing, prompt and canonicalization), S2.1.2 (source-grounding guards, hedged/approximate abstention, temporal disposition), S2.1.3 (K-sample gate), S2.1.4 (perception coordinator and public facades), S2.1.5 (subject binding and assertion construction) and S2.1.6 (compositional scalar identity, unwired). 20 paths left `baseline.json` (661 to 641). Mapping only: no source behaviour changes.
- Left in the baseline with the units watching them where relevant: `domain/truth/assertion_spans.py` (admission-gate splitter, S4.1), `services/assertion_pipeline.py` (S3.4), `domain/count_anchor_hint.py` (S3.1), `services/occurrence_event_time.py` and `services/grounded_event_time.py` (S3.6) and `services/seam_types.py` (cross-cutting). `typed_scalar_persistence.py` stays with S2.2.3. S2.1.6 is research code with no production caller and records the grep. The other unwired research modules (`research_scalar_*`, `scalar_dependency_evidence*`, `typed_scalar_proposer_reviewer.py`) stay in the baseline until placement of unwired code is decided.

## 2026-12-14 - Section audits P5: S2.2 ownership mapping

- Section-audit registry: new units S2.2.1 (typed assertion model and store), S2.2.2 (scalar fold, history and fold algebra), S2.2.3 (ScalarState/History rebuild, reconcile and repair service), S2.2.4 (consolidation pass), S2.2.5 (counting consolidation), S2.2.6 (View write core and evidence provenance), S2.2.7 (scalar View write and read), S2.2.8 (View projection repair), S2.2.9 (generic projection framework and lifecycle) and S2.2.10 (projection and realization coverage, scalar projection adapter). 84 paths left `baseline.json` (745 to 661). Mapping only: no source behaviour changes.
- Left in the baseline with the units watching them: `infrastructure/consolidation_audit.py`, `extensions.py`, `cli/ingest_apply.py`, `turn_evidence_repository_core.py`, the mixed Falkor modules (`repairs_and_bindings.py`, `lifecycle_and_repairs.py`, `publication_and_counting.py`, `turn_evidence.py`, `fences_factories.py`, `factories.py`), `neo4j_backend/projections.py`, the `memory_graph_adapter_*` facades and the typed-scalar perception, timeline and snapshot modules. Known gaps are recorded in the invariants: #1276 (stale view-projection-repair header), #1277 (`suppressible_provenance` namespace spelling) and #1278 (fold-algebra, coverage and projection-evaluation code with no production caller).

## 2026-12-14 - Section audits P5: S1.1 ownership mapping

- Section-audit registry: new units S1.1.1 (episode and document write intake with size bounds), S1.1.2 (TurnEvidence capture and episode admission), S1.1.3 (secret scrubbing, scanning and blocking), S1.1.4 (snapshot sync client), S1.1.5 (snapshot receive and staging) and S1.1.6 (snapshot extraction and promotion). 43 paths left `baseline.json` (788 to 745). Mapping only: no source behaviour changes.
- Left in the baseline with the units watching them: `core/ingest_guard.py` and `core/backend_runtime_data_ops_ingest.py` (generic filesystem containment, S5.1), `api/routes_support_context.py` (mixed models, S6.1), `cli/hook.py`, the mixed S7.1 evidence and graph-write modules, the admission-gate modules and the ADR 0011 offline migration tooling. Known gaps are recorded in the invariants: #1273 (turn evidence fetch ignores namespace), #1274 (`TurnEvidenceRequest` unbounded) and #1275 (`_belief_commit_context` has no production caller).

## 2026-12-14 - Section audits P5: S6.2 ownership mapping

- Section-audit registry: new units S6.2.1 (request authentication and credential tiers), S6.2.2 (client policy and per-client restrictions), S6.2.3 (embedded OAuth 2.1 authorization-server flows), S6.2.4 (OAuth token verification, keys and stores) and S6.2.5 (namespace pin and isolation). 45 paths left `baseline.json` (833 to 788). Mapping only: no source behaviour changes.
- `mcp/service_access.py`, `api/routes_handlers.py` and `operator_diagnostics.py` stay in the baseline (mixed identity/backend-URL content, S6.1 and S6.3); the units watch them. Known gaps are recorded in the invariants: #1268 (REST mint lacks the declared-client rule) and #1269 (unlisted backend operations default to readonly).

## 2026-12-14 - Section audits P5: S1.2 ownership mapping

- Section-audit registry: new units S1.2.1 (enrichment queue, claims, leases, operator tools), S1.2.2 (pipeline steps), S1.2.3 (failure classification, retry, budgets), S1.2.4 (combined-extraction policy), S1.2.5 (edge invalidation guard), S1.2.6 (canonical self binding) and S1.2.7 (protocol-2 publish fence). 49 paths left `baseline.json` (882 to 833). Mapping only: no source behaviour changes.
- `enrichment_steps_failure.py` and `episode_lifecycle_evidence.py` stay in the baseline: their dominant content (Graphiti dispatch with receipt; evidence-projection minting) does not match the planned unit.

## 2026-12-14 - Section audits P5: S2.3 ownership mapping

- Section-audit registry: S2.3.1 additionally owns `verifier_repository.py`; new units S2.3.2 (anchored-time resolution and placement), S2.3.3 (blind attach check), S2.3.4 (contract persistence and world-end stamp), S2.3.5 (experience counters and Metric write saga) and S2.3.6 (view-reachability probe). 25 paths left `baseline.json` (907 to 882). Mapping only: no source behaviour changes.
- Ownership rule recorded under S6.4 in `work-sections.md`: S6.4 owns the generic saga framework; a saga's domain-specific write and reconcile modules belong to the unit whose data they write.

## 2026-12-14 - Section audits P5: S3.6 ownership mapping

- Section-audit registry: S3.6.1 now owns `scalar_view_suppression.py`, `temporal_intent.py` and `temporal_lexicon.py` (invariants I8-I11, three more tests); new units S3.6.2 (authority lane gating and freshness demotion) and S3.6.3 (scalar View contributor drill-down). 7 paths left `baseline.json` (914 to 907). Mapping only: no source behaviour changes.
- Ownership decision order gains rule 6: a parent's Scope text in `work-sections.md` prevails over rule 1, and its Code anchors never assign ownership.

## 2026-12-14 - Section audits P5: S1.3 ownership mapping

- Section-audit registry: new units S1.3.1 (decay, compression, rehydration), S1.3.2 (retention flags, bootstrap pins, retire/restore), S1.3.3 (erasure coordination, namespace erase) and S1.3.4 (erasure fences, subjects, read veto). S1.3.5 additionally owns `memory_queries_rederive.py` and `memory_queries_derived.py`, and `tests/test_erasure_veto.py` moved to S1.3.4. 38 paths left `baseline.json` (952 to 914). Mapping only: no source behaviour changes.
- MCP tool modules are owned by the unit of the operation they expose (recorded in `work-sections.md` under S6.1 and as rule 5 of the plan's ownership decision order).

## 2026-12-11 - Permanent section audits P0/P1: registry, inventory and three pilot units

- `scripts/section_audit/` (new): offline Git inventory, strict registry validation, `scope` lookup and `baseline-proposal` (`python -m scripts.section_audit ...`), with pinned `--ref` reads, deterministic JSON and 0/1/2 exit codes. No Menhir code is imported.
- `.agent/audit/taxonomy.json`, `.agent/audit/units/S1.3.5.json`, `.agent/audit/units/S8.1.1.json`, `.agent/audit/units/S3.5.1.json`, `.agent/audit/history.json`: permanent review-unit registry seeded at base `e1c3cfea` (derived reconstruction, verifier sync, current scalar authority).
- `.agent/audit/baseline.json`: seeded baseline of unassigned tracked source paths (658 of 661 at the audited base; 3 owned, zero overlap).
- `.agent/audit/README.md`, `.agent/README.md`, `.agent/scripts-index.md`, `.agent/work-sections.md`, `.agent/plans/README.md`: operating contract, routing and script index for the registry. P2 evidence/staleness, pilot reviews and any blocking CI gate are explicitly not included.
- `tests/section_audit/` (new): synthetic-Git-repository inventory/registry contract tests and real-registry checks (expected 27 parents, denominator, taxonomy, scopes).

## 2026-12-15 - Snapshot bundles stay inside the repository and inside the limits

- `menhir sync` no longer follows a symlink or Windows junction at a tracked path (or in a parent
  directory) out of the repository; such paths are omitted, and `write_bundle` re-checks containment.
- The archive planner enforces `SnapshotLimits.max_expansion_ratio` (now 100, the value it already
  used), refuses entries claiming bytes from zero compressed bytes, and checks the raw entry name so
  a backslash is refused on Windows too.
- The file-count limit counts only files that would be bundled, so a late `.env` refusal is not hidden.
- `prod.env`-style names are refused as secret risks. Manifest parsing refuses malformed omissions
  and bool/float/negative counts instead of crashing or coercing. A failed `git status` stops the sync.
- Upload client: broken replies, empty MCP content and bad chunk plans become upload errors and abort
  the reservation. Keyless loopback now hides the snapshot staging tools; staging endpoints run their
  file work off the event loop.
- Snapshot staging receiver: uploads record their namespace and a pinned caller reaches only its own;
  every chunk must match the declared plan exactly (zero chunk size and plans over 4096 chunks are
  refused); record changes are serialised per upload so a sweep, abort and chunk cannot overwrite
  each other; idle uploads cannot be revived, EXPIRED/FAILED stay final, zero-byte uploads seal at
  begin, and a non-upload directory under the staging root no longer crashes begin or sweep.

## 2026-12-14 - Client sync functional-test fixes

- Endpoint entities are keyed per file, `endpoint:{file}:{route}` (the snapshot path already did this),
  so a route defined in several files is one node per file instead of one node whose content names
  whichever file wrote last. `name` stays the route (`GET /`). Local ingest and client sync now agree.
  Old `endpoint:{route}` nodes are removed by the existing complete-scan endpoint prune; a truncated
  scan leaves them until the next complete one. The `endpoints` read orders by name then path.
- Structure reads that sort by line (`context`, `symbols` per file, directory and whole project, on
  Neo4j and Falkor) now break ties by name, then structure path, so two symbols on one line come back
  in the same order after every re-ingest.
- Publishing a checkout under a new name (`menhir sync <path> --name B`, or `ingest_project` with a
  new name) when its identity already owns a structure project under name A is refused before any
  write, instead of failing on the unique `(structure_project_id, structure_path)` constraint. The
  guard is part of the publication statement on both backends. Local ingest raises
  `StructureNameConflict`; observation apply returns `observation.name_conflict` (not `internal`) and
  does not retry. Renaming an indexed checkout is not supported.
- A local `ingest_project` of a folder that is already indexed, under a new name and without an
  identity action, is now refused before the scan. Before, it reported "Scanned <new name> ... Graph
  write running in background" and the background write then failed on the name check, so nothing was
  written and only the server log said so. The MCP tool now returns an error with code
  `name_conflict` and the same message as the publication check; over HTTP the backend answers 409
  and the client re-raises it. A same-name re-ingest and `identity_action="new"` are unaffected. The
  background check stays as the backstop for a race.
- `query_structure(query_type="projects")` shows each project's last write, e.g.
  `[last write: by=alice auth=verified source=observation:<id>]`, when one is recorded.

## 2026-12-14 - FalkorDB projection queue and certification parity (#1284)

- `projection_queue_reads.py` shares scoped pending scans and receipt validation across both backends. Malformed generations are quarantined while workers continue to valid work.
- `projection_lifecycle_pending.py` and `falkor.py` apply one commit deadline to fence acquisition, reads and the final atomic command. A slow Python callback must return before the deadline can be checked again.
- Added offline and embedded FalkorDB tests for corrupt work, stale receipts, review holds and timeouts.

## 2026-12-14 - Preserve default namespace in isolated search lanes (#1281)

- `graphiti_client_search.py` keeps explicit default searches scoped during fallback and rank tracing.
- `test_cf175_concurrent_lanes.py` checks default, named and unrestricted searches in both paths.

## 2026-12-13 - Observation tools move to agent tier; held-bytes quotas; write attribution (P4)

- The five observation tools (`begin_project_observation`, `put_project_observation_chunk`,
  `get_project_observation_status`, `abort_project_observation`, `apply_project_observation`) are
  now agent tier (OAuth scope `menhir:write`). The snapshot staging tools, `host_repository` and
  `unhost_repository` stay operator tier; `list_hosted_repositories` stays readonly. The receive-mode
  gate still applies.
- Staging quotas count held bytes: a RECEIVING upload counts its declared size, any other staged
  upload counts the bytes still on disk (zero once dropped). New `max_staged_bytes_per_principal`
  (default 512 MiB, never above `disk_budget_bytes`; an explicit larger value is refused at
  construction) and the instance `disk_budget_bytes` are both enforced at begin and re-checked after
  the reservation is written, so concurrent begins cannot both be admitted. The refusal code is
  `snapshot.upload.staged_bytes_for_principal`. Sealed-but-unapplied uploads no longer escape the
  caps.
- Concurrent begins can no longer both be admitted over a cap: the orphan sweep leaves a
  recordless upload directory alone until it has been idle for 60 seconds (it may be a reservation
  still being written), and a quota check that cannot read an existing record refuses the begin
  (retriable `snapshot.upload.disk_budget`) instead of counting it as zero.
- Every structure publication records who wrote it on the project identity, in the same statement
  as the publication check (`last_write_by`, `last_write_source`, `last_write_auth`,
  `last_write_at`). A refused write leaves the previous attribution untouched.
  `query_structure(query_type="projects")` rows carry a `last_write` object (null if never
  attributed). Source is `observation:<upload_id>` for remote applies, the session id for local
  ingest, and `system:watcher` / `system:rescan` for background writes.
- Under the shared static key the principal is the self-declared `x-menhir-user-id`, so the
  per-principal cap is fairness, not isolation, and attribution reports `auth: self_declared`.
  Registered client tokens and OAuth report `verified`; background writes report `system`.
- `menhir sync --send-observation` and the standalone `menhir-scanner --send-observation` now accept
  an agent key: `MENHIR_AGENT_KEY`, then (CLI only) `MENHIR_API_KEY`, then `MENHIR_OPERATOR_KEY`.
  Plain `menhir sync` (source-archive upload) still requires `MENHIR_OPERATOR_KEY`.
- `menhir-scanner --send-observation` now prints the same success line as `menhir sync`:
  `Applied observation: <outcome> (project <id>, scan generation <n>)`.
- `pip install -e scanner` now stops with a message to use `pip install ./scanner` (the build
  vendors menhir modules into the wheel, so an editable install could not import them).

## 2026-12-13 - Apply client observations to remote projects (P3b)

- `begin_project_observation` now requires `host_label`, `root_path` and `scan_started_at`
  (positive integer, Unix nanoseconds) and takes optional `name`, defaulting to the last
  component of `root_path`. The envelope is validated before anything is reserved
  (`snapshot/observation_envelope.py`); invalid fields are refused with
  `observation.host_label`, `observation.root_path`, `observation.name` or
  `observation.scan_started_at`.
- New operator-tier tool `apply_project_observation`, taking `upload_id`: it applies a
  validated, sealed observation to the structure graph without reading the client
  checkout (`services/observation_apply.py` settles the remote identity from the envelope
  and the observation's repository, then writes the supplied scan). It is idempotent per
  upload — repeating the call returns the stored outcome without applying again. Refusals
  carry `observation.unhosted`, `observation.stale_order`, `observation.name_owned`,
  `observation.stale_scan`, `observation.frozen`, `observation.invalid`,
  `observation.not_validated` or `observation.apply_in_progress`.
- `menhir sync --send-observation PROJECT_KEY` now sends that envelope, accepts `--name`
  and `--host-label` (default: sanitized hostname), and applies the observation after
  validation. It no longer leaves the graph unchanged: a validated send publishes the
  project structure. It still never falls back to a source archive.
- Ordering is never-backwards: an applied observation records its `scan_started_at` as
  the identity's `last_observation_at`, and a later apply whose start is not after the
  stored value is refused (`StaleObservation`, surfaced as `observation.stale_order`).
  Local ingest passes no observation time and is unaffected.
- The standalone scanner (`python -m menhir_scanner PATH --send-observation KEY`) sends the same
  envelope, accepts `--name` and `--host-label`, and applies after validation, like `menhir sync`.
- FalkorDB: the name-ownership check in the publication guard collects owner ids before matching
  rival identities. The previous form failed with "No record was given to locate a value with
  alias owner" when no project entity matched the name yet.
- An apply whose scan generation is superseded by a concurrent write is retried, up to three
  attempts in all; the result reports `attempts`.
- The remote-project lookup fails closed: when the graph cannot answer it, local ingest and
  the symbol rescan refuse, and the watcher reports every project as
  `remote_check_unavailable` and scans none.
- Remote projects — identity host `remote:<host_label>` — are skipped by the structure
  watcher (status `remote`), the background symbol rescan and Beacon evidence capture,
  and are refused by local ingest; they are updated only by observation upload
  (`services/remote_projects.py`).
- Tests: `tests/test_observation_apply.py`, `tests/test_remote_project_guards.py`,
  `tests/infrastructure/test_p3b_observation_order.py` and
  `tests/mcp/test_observation_apply_tool.py`.
- Staging fixes: the staging sweep now actually protects an in-flight apply (a terminal
  record whose apply is `applying`, started under an hour ago, keeps its record and bytes
  past `terminal_retention_s`); and `apply_project_observation` decodes the staged
  observation on a worker thread instead of blocking the event loop.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Hosted repositories, remote binding hosts and one identity per structure name

- Operators can register a repository the server hosts: `host_repository(remote_url)` and
  `unhost_repository(remote_url)` (operator tier) and `list_hosted_repositories`. The registry is
  the Part 1 repository subset in the graph on both backends: `(:Repository {hosted})` with a
  `(:RepositoryAlias {kind:'remote', key})` keyed by `remote_key`, uniquely constrained. Hosting is
  idempotent; unhosting leaves existing projects alone.
- Identity bindings can now live on a remote host: `remote_host(label)` returns `remote:<label>`
  (label `[a-z0-9][a-z0-9.-]{0,63}`), which can never equal a server hostname. The host is threaded
  through `bind_project_identity`, `lookup_project_root_binding`, `active_project_id_for_root` and
  the backends' `write_project_structure`; every existing caller keeps the server host.
- `settle_remote_checkout` binds a client checkout without reading the filesystem or running git:
  only a hosted repository, a new `(host, root)` is minted, a binding naming another repository is
  refused and never rebound. Nothing calls it yet; applying observations is the next phase.
- Behaviour change for every structure write, local included: a structure name belongs to one
  active identity. A write is refused with `StructureNameOwned` when another project id whose
  binding is still `bound` already owns the name; a superseded owner (after `identity_action=new`)
  may be replaced.
- Concurrency fix: on Neo4j two different identities publishing the same unclaimed structure name
  at once could both commit a project entity (each locked only its own identity). A name-bearing
  write now first takes an exclusive `(:StructureNameLock {name})` (unique constraint
  `structure_name_lock_unique`, created by the schema bootstrap), then the identity guard, so the
  loser is refused with `StructureNameOwned`. Lock order is name, then identity.
- Tests: `test_p3a_remote_identity.py` (offline) and `test_p3a_remote_identity_online.py` (CI
  online job), `test_hosted_repository_registry*.py`; tool inventory lists gained the three tools.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - A linked Git worktree can be ingested as its own project

- `ingest_project` (and the structure watcher) now accept a live linked worktree as a project of its
  own. The first ingest returns `needs_decision`, like any new directory; an operator
  `identity_action=new` gives it its own identity bound to that directory. Nothing adopts or touches
  the primary checkout's project, and a worktree whose folder name matches an already-recorded
  project still needs a distinct `name`.
- Submodules, stale or unresolvable worktrees and directories missing on the host are still refused.
  A write whose directory changed kind since the scan started is refused.
- `normalize_repository` moved to `domain/repository_identity.py` as `remote_key` (same behaviour;
  the old name remains an alias).

## 2026-12-13 - One file-selection ruleset for local ingest and client scans

- `ProjectScanner.scan` now selects files exactly as the client observation scan does, so
  `ingest_project` and `menhir sync --observation` index the same files and report the same
  `omitted_files`. Inside a Git work tree that does not ignore the directory (linked worktrees
  included) the candidates are tracked files plus untracked files Git does not ignore
  (`git ls-files`); elsewhere the walk applies the root's own `.gitignore`. Both modes omit
  secret-named files (`.env`, keys), symlinks and junctions, reserved, `:` and case-colliding
  names, and files over 2 MB, and count them. Git mode needs the git executable; without it
  the scan uses the walk with the root `.gitignore`. Other git failures (timeout, non-zero
  exit, unreadable index, unmerged entries) refuse the scan. Behaviour change for local ingest: secret-named and oversize files and
  in-root file symlinks are no longer indexed, untracked files in a repository now are, and a
  parent repository's ignore rules apply to a subdirectory scanned on its own.
- `scan_observation` is the shared scan plus client-only refusals (transfer limits, missing
  parser). `snapshot/observation_scan._Selector`, the tracked-files helper and the "no tracked
  files" refusal are gone. A `go.mod` is read through the scan reader and only when selected.
  Scanner schema version 14 invalidates stored fingerprints so projects re-scan.
- `tests/test_scan_selection_parity.py` asserts both paths produce equal results; it replaces
  `test_local_scanning_is_untouched_by_this_work`.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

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

## 2026-12-11 - Split the FalkorBackend god file into core and topic mixins

- `src/menhir/infrastructure/falkor_backend/__init__.py` (1,842 lines) is now
  an 84-line facade owning construction/driver access and composing
  `core.py` (replay-instant helpers/constants) plus 12 topic mixins
  (factories, coverage/structure, memory reads, schema/namespaces, structure
  writes, timeline, fences/factories, exports, timeline replay, reads/
  provenance, verbatim replay, backend reads), largest 366 lines. Bodies
  moved verbatim; signatures and `cypher_engine` unchanged.
- Erasure copier registry and auto-mutation census entries retargeted to
  `TimelineReplayMixin` in `falkor_backend.timeline_replay`.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  unchanged (import-cycle modules +13: the new submodules join the existing
  lazy component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the Neo4jBackend god file into core and delegate mixins

- `src/menhir/infrastructure/neo4j_backend/__init__.py` (1,919 lines, 133
  methods) is now a facade composing eight mixins over `GraphBackend`, plus
  `neo4j_backend/core.py` (subject-export namespace constant, portable replay
  properties): factories, projections, memory_reads, schema_structure,
  timeline_replay, entity_reads, pending_reads, and backend_reads. The facade
  keeps connection probing, fields, `__init__`, and driver construction
  verbatim; bodies moved verbatim.
- Census relocations: auto-mutation and retire-census qualified names, cf168
  source check (now scans the backend package family).
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  unchanged (eight modules join the backend's existing cycle component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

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

## 2026-12-11 - Split the consolidation_queries god file into core and delegate mixins

- `src/menhir/infrastructure/consolidation_queries.py` (1,936 lines) is now a
  `@dataclass` facade composing six mixins over `consolidation_queries_core.py`:
  maintenance, decay, session, conflict-status, conflict-bridges, and resolve
  (`resolve_conflict_group`). The facade keeps the `neo4j` field, so the
  `__init__` signature is unchanged; bodies moved verbatim and the logger
  keeps its original name.
- Auto-mutation census entries and sync-guard baselines relocated/redistributed
  (totals preserved); the backend-isolation lint covers all eight modules.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  unchanged (six modules join the repository's existing import-cycle component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Split the structure_queries god file into core and writer mixins

- `src/menhir/infrastructure/structure_queries.py` (2,058 lines) is now a facade:
  `structure_queries_core.py` (shared constants/helpers, logger name preserved) plus
  five `StructureGraphWriter` mixins — `_project` (`write_project`), `_index`
  (document writes, coverage/path queries, beacon guards, binding refresh, mtimes),
  `_cleanup` (stale cleanup), `_reads` (query_structure read side), and `_writes`
  (private symbol/entity/edge writes). The facade keeps the dataclass fields, so
  the `__init__` signature is unchanged; bodies moved verbatim.
- Auto-mutation census entries relocate to the owning mixins; the source-confidence
  SSOT test scans the whole `structure_queries*.py` family.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals unchanged
  (two modules join the writer's existing import-cycle component).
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

## 2026-12-12 - Split mcp/formatters into core and topic modules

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

## 2026-12-12 - Split api/auth into core and middleware mixins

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

## 2026-12-12 - Split polyglot_treesitter into core and extraction modules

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

## 2026-12-12 - Split explorer/app into core, helpers, and router modules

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

## 2026-12-12 - Split scalar_state_service into core and topic mixins

- `src/menhir/services/scalar_state_service.py` (1,034 lines) is now a
  facade keeping construction, mode properties, and fold/current reads,
  composing `scalar_state_service_core.py` (assertion/view protocols,
  slot/audit helpers, logger name preserved) and three mixins
  (`_rebuild`, `_repair`, `_reconcile`), largest 372 lines. Bodies moved
  verbatim; service attribute set and all signatures unchanged.
- `scripts/quality_ratchet_baseline.json` redistributed with rule totals
  and import-cycle count unchanged. No census retargets were needed.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split routes_support into core helpers and model modules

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

## 2026-12-12 - Split scheduler_tasks into core and job-area modules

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

## 2026-12-12 - Split backend_client_ops into topic mixins

- `src/menhir/core/backend_client_ops.py` (1,062 lines) is now a facade
  composing seven topic mixins (`_queue`, `_recall`, `_records`,
  `_conflicts`, `_operator`, `_todos`, `_candidates`) over the original
  imports, largest 219 lines. Bodies moved verbatim; the composed
  `BackendClientOpsMixin` attribute set and all 100 signatures
  unchanged. Split verified on its own PR tip
  in CI.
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

## 2026-12-07 - CI Neo4j services publish no fixed host port

- `.github/workflows/tests.yml` and `.forgejo/workflows/tests.yml`: `online-tests` and `stdio-e2e` publish the
  service's 7687 on a Docker-chosen host port (`ports: - 7687`) instead of `7688:7687` / `7690:7687`. A first step
  writes `TEST_NEO4J_URI` to `$GITHUB_ENV`: on GitHub `bolt://127.0.0.1:<job.services.neo4j.ports['7687']>`, on
  Forgejo `bolt://neo4j:7687` (service name on the job network, as before). Two runs on one Forgejo runner host
  collided on 7688 (PR #1212's online-tests failed to start while main's run held it).

## 2026-12-07 - The project index writer refuses the real path under pytest

- `src/menhir/services/scheduler_tasks.py`: `_write_project_index` logs a warning and returns when
  `PYTEST_CURRENT_TEST` is set and the target is the real `~/.claude/hooks/project-index.json`
  (`_REAL_PROJECT_INDEX_PATH`). A backstop for the conftest fixture: the hook index was found
  clobbered with a pytest-tmp "shop" entry again on 2026-12-07, from a checkout predating the fixture.
- `tests/test_project_index_isolation.py`: refusal under pytest, normal write outside pytest, other
  paths unaffected.

## 2026-12-07 - Bare entity mention completes READY as policy-empty

- `src/menhir/infrastructure/graphiti_extraction_policy.py`: a turn that is only a name (e.g. `Paul Frankl`) with one entity and no edge in both passes (or an empty repair) now completes READY labelled `bare_entity_mention` instead of a non-retryable relationless failure.

## 2026-12-06 - A replay-served chat answer leaves no usage row or spend (#469)

- `src/menhir/infrastructure/openai_calls.py`: `acreate_chat_completion` / `create_chat_completion` take an
  optional `on_send` hook, run once only when a provider call is about to be made (never for a served answer).
- `src/menhir/infrastructure/providers.py`: `OpenAIStyleChatBackend` announces its `llm_usage_events` call
  (and the report-only budget charge) from `on_send`, so an answer served by replay no longer shows up as
  paid spend. Paid and non-replay calls are unchanged. A verify-mode miss now leaves no started row.
- `src/menhir/infrastructure/sync_llm.py`: `make_sync_chat` announces usage from `on_send` the same way.
- `tests/test_replay_served_usage.py` (new): served, migrate-miss, no-context, failure and verify-miss cases,
  plus served and no-context `sync_chat` cases. `test_cf190_sync_llm_fail_fast.py`: its fake
  `create_chat_completion` now runs `on_send` like the real seam; no assertion changed.

## 2026-12-06 - Recall without a namespace returns the default silo's totals (#1183)

- `src/menhir/services/recall_pipeline.py`: the observation, authority and history lanes run when
  recall names no namespace, reading the default silo where namespace-less writes land (lane reads
  pass `stamped_namespace(None)`). Other silos' scalar Views stay out of that ranked list, so it
  never holds a second, conflicting total, and stale-fact suppression runs against the default
  silo. The count note follows the same rule. Self-tier labeling still needs a namespace. These
  lanes now also run on unpinned recall that omits the namespace, which adds their reads there.
- `tests/test_counting_recall_authority_only.py`: a namespace-less recall searches assertions and
  reads the slot's View in the default silo only, ranks no other silo's scalar View, and plans
  suppression against the default silo; `tests/test_count_unavailable_hint.py` expects the count
  note there.
- `README.md`: totals without a namespace come from the default namespace; pass the hook's
  workspace as `namespace=` for its totals.

## 2026-12-06 - The A0 recall baseline answers its museum count question with a counted total (#1185)

- `tests/view_baselines/corpus.py`: the corpus subject "me" is the namespace's canonical self, so
  first-person questions resolve to it and the subject gate admits its slots.
- `tests/view_baselines/test_stored_view_baselines_live.py`, `test_recall_baselines_live.py`:
  `populate()` takes a `mode` override. The recall harness rebuilds its namespace with count
  matching on, as live recall reads it, and embeds the planted assertions before the graph is
  exported. The frozen-graph test fails if the fixture holds no embedded assertions.
- `tests/view_baselines/test_recall_baselines_live.py`, `tests/e2e/_harness/providers.py`: the
  recall harness passes the configured retrieval tuning, as the backend and `build_context` do (the
  default config has no similarity floor), and embeds through a provider whose shared slot weighs as
  much as one token (`EMBEDDING_ANCHOR = 0.05`; other users keep 1.0). Unrelated texts now fall below
  the 0.675 floor instead of scoring about 0.99.
- `tests/fixtures/view_baselines/`: regenerated. The stored and fold goldens differ only by the
  new "me" uuid (`stored_raw_properties.json` also reorders its hash-derived ids). The token
  embedder also serves ingest, so the fixed graph resolves entities differently (38 -> 40). Its
  assertion embed stamps carry a pinned provider port. The recall golden answers "How many museum
  visits have I made?" in a0-base-a with an advisory counted verdict, `museum_count` at least 7,
  and gives no other query a verdict; the frozen test now asserts both.
- `CHANGELOG-archive.md`: the oldest entry moved there to keep ten.

## 2026-12-06 - MCP writes accept an idempotency key for safe retries (#1186)

- `src/menhir/mcp/tools/ingest/add_memory.py`, `add_memory_and_track.py`: an optional
  `idempotency_key` (up to 256 characters, stripped) is forwarded to the write. A retry with the same
  key returns the first episode with "Already stored (same idempotency_key); nothing new was
  queued." and its processing state, plus repair guidance when that write failed; the tracking tool
  keeps the note on terminal states. The same key with any other text or option, or through the
  other tool, is refused with code `idempotency_conflict`, in process and over HTTP. Blank `diff` and
  `turn_evidence_uuid` count as absent. TEMPORAL writes ignore (and do not validate) the key.
- `src/menhir/domain/ingest.py`, `src/menhir/services/ingest_intake.py`: the conflict message is a
  shared constant, so the tools recognize the HTTP 400 form by its text.
- `docs/agent-usage.md`: when to pass the key.

## 2026-12-06 - Claude Code hooks honor the client's namespace pin (#1187)

- `src/menhir/core/tenancy.py`: `pinned_namespace_for(client_name, settings)` resolves a pin
  without a request session; `pinned_namespace` uses it.
- `src/menhir/cli/hook.py`: the recall and post-compact hooks read todos, reminders, context and
  flagged pins from the pinned namespace of `MENHIR_CLIENT_NAME` when `MENHIR_CLIENT_NAMESPACES`
  pins it, else from `--workspace`, which still selects the flagged pins' bootstrap scope.
- `src/menhir/cli/turn_capture.py`: captured turns are written to the pin, overriding
  `--workspace` and `MENHIR_TURN_NAMESPACE`.
- `docs/post-install.md`: the pin rule. `tests/test_hook_namespace_pin.py` covers both hooks and
  capture, pinned and unpinned.

## 2026-12-06 - Falkor commits Views atomically with certification receipts and bounds write plans (#1174)

- Upgrade `FalkorTxAdapter` and `FalkorProjectionLifecycleRepository.commit()` to compose staged View writes, snapshot re-checks, and the certification receipt into one atomic FalkorDBLite command, with fail-closed refusals for unsupported `ViewRepository._write_version` paths.
- Bound `FalkorWritePlan` and `compose_atomic_write` (`MAX_ATOMIC_WRITE_STEPS`, `MAX_ATOMIC_SNAPSHOT_READS`, `MAX_ATOMIC_SNAPSHOT_ROWS`) against unbounded `CALL {}` buffering (`FalkorDB#1482`).
- Route `examples/decision_timeline.py` through `build_graph_backend(graph).projection_lifecycle()` and `snapshot(..., order_by=("decision_id",))`, verified live on FalkorDBLite for create, supersede, stale-snapshot rollback, and certification-fence rollback.

## 2026-12-06 - Counts and current values work from user statements on a default install (#1110)

- `src/menhir/services/ingest_intake.py`: `add_memory(user_statement=...)` keys its evidence on the
  request (the idempotency key, else the new episode id), so a repeated identical statement is a
  separate observation instead of merging onto the first. Two racing first submits of one request
  still merge.
- `src/menhir/mcp/tools/ingest/add_memory.py`: the `user_statement` help tells agents to set it
  whenever the memory records something the user said, since counts and current values are built
  only from user statements.
- `src/menhir/cli/turn_capture.py` (new), `src/menhir/cli/hook.py`: a packaged turn-capture hook,
  `menhir hook run --event capture`, records prompts that pass the producer triage as role='user'
  evidence in the default namespace, straight to the graph. It prints nothing and never fails the
  turn. `install_hooks(capture_turns=True)` and `menhir hook install --capture-turns` register it
  beside the recall hook on `UserPromptSubmit`; uninstall removes it with the other Menhir hooks.
- `src/menhir/cli/setup.py`: `menhir setup --install-claude-hooks` asks before enabling capture;
  `--capture-turns/--no-capture-turns` skips the question, and non-interactive runs leave it off.
- `scripts/hooks/menhir_turn_evidence_common.py`, `turn_capture.py`: a new `occurrence` triage
  rule ("again", "failed", "broke", "crashed", "went down", "outage", "happened"). On 4,442 local
  prompts it adds 0.7% to the 17.8% the filter already keeps.
- `src/menhir/domain/count_anchor_hint.py`, `src/menhir/services/recall_pipeline.py`: a count
  question that recall answers without a counted total gets a `query_hint` saying so, joined with
  the anchored-count hint when both apply.
- `README.md`, `docs/post-install.md`: where counting evidence comes from, the capture opt-in and
  the five-minute delay.
- Review fixes: the agent-quoted evidence is written only after the episode exists, so a failed
  request leaves none and a retry is not counted twice. The count note appears only where a total
  could come back (counting and authority on, a namespace given) and no current value, stated or
  counted, came back, including on the empty and pending-only returns. The capture hook writes to
  its `--workspace`, gives up after 5 seconds, and a reinstall without a capture flag keeps the
  current choice. `MENHIR_TURN_NAMESPACE` is registered. The A0 recall golden gains the note on its
  five count questions, none of which gets a verdict from recall.
- Tests: `tests/test_agent_quoted_repeat_evidence.py`, `tests/test_turn_capture.py`,
  `tests/test_hook_capture_install.py`, `tests/test_count_unavailable_hint.py`, and E2E-22
  (`tests/e2e/test_e2e_22_repeated_user_statement_count.py`: three identical statements, one
  pass, a counted View of 3).

## 2026-12-04 - One write plan with Neo4j and Falkor adapters (#109)

- Add a backend-neutral write plan: stage blind writes, declare reads with `snapshot`, and commit once. Nothing is dispatched until commit, so there is nothing to undo.
- Neo4j runs the plan in a real transaction; Falkor re-asks each snapshot read inside the composed command and refuses the commit when the rows changed.
- Report a Falkor plan that committed nothing instead of returning success, and stop mistaking a write keyword inside a string literal for a write clause.

## 2026-12-04 - Falkor commits a source edit together with its queued projection fold (#109)

- Queue projection work inside the host's own write on FalkorDBLite by composing both into one native command, so an edit or erasure can never commit without its queued fold.
- Re-check the published definition version and refuse retained work inside that command, where a failed postcondition rolls back every write.
- Add the backend-neutral `execute_atomic_writes` entry point and use it for the decision timeline's put and erase. `execute_write` still refuses without running its callback.
- Verify the composition offline and the rollback on a live embedded store.

## 2026-12-04 - Paid ingest-migrate accepts embedded FalkorDBLite endpoints (#109)

- Extend the paid `ingest-migrate` to `falkor:<absolute .rdb path>` sources and targets, alongside Bolt.
- Preflight every captured timestamp against the embedded target's microsecond contract before any write or paid call.
- Require `--offline-snapshot` for embedded endpoints and refuse an RDB that aliases the manifest, sidecar, journal, or run store.
- Add offline CLI contract tests and a cross-engine paid-migration parity test on disposable Neo4j and FalkorDBLite.

## 2026-12-04 - Replay captured snapshots through Bolt or FalkorDBLite

- Support explicit FalkorDBLite RDB endpoints in snapshot export and provider-free replay.
- Initialize a new embedded target with a stable approval identity or create a stamped source copy.
- Read embedded snapshots from private copies and preflight replay timestamps before applying.

## 2026-12-04 - Tighten replay and projection recovery on both graph engines

- Require a matching run journal before replay can apply to a populated target.
- Prepare replay targets without startup maintenance and release the run lease when startup fails.
- Require matching existing projection receipts before Falkor certifies completed work.
- Compare duplicate constraint groups and receipt conflicts on disposable Neo4j and FalkorDBLite.

## 2026-12-03 - Match Falkor projection and embedding health checks

- Refuse stale, quarantined, or inconsistent projection work before invoking a materializer.
- Count native Falkor vectors and legacy empty lists in embedding health checks.
- Apply the same legacy default-namespace rules to Falkor subject exports as to Neo4j.
- Compare projection fences, embedding health, symbol results, and subject exports on both graph engines.

## 2026-12-03 - Verify interrupted worker replay across graph engines

- Replay captured episodes from Neo4j to FalkorDBLite and back with provider calls disabled.
- Preserve capture authorization, order correlation veto inputs consistently, and compare replay graph output at the engines' common precision.
- Clean up reserved FalkorDBLite twins from interrupted publication and verify published twins during resume.

## 2026-12-03 - Preserve replay seed timestamps on both graph engines

- Normalize the queue timestamp, embedding receipt and admitted turns before retrying an interrupted worker replay seed.
- Check that both replay directions preserve native timestamp types and rebuild one pending queue row and admission link.

## 2026-12-03 - Share and verify replay evidence writes

- Route both graph engines through the same registered writers for loose turns and verbatim episodes.
- Verify that replay retries preserve one copy of the episode, evidence, and admission link.
- Carry verbatim replay across Neo4j and FalkorDBLite with native timestamps and projection readiness checks.

## 2026-12-03 - Persist Falkor snapshot store identity

- Bind snapshot approvals and replay identity checks to the embedded graph's persisted identity.
- Verify that reopening or copying a store preserves its identity and separate graphs get distinct identities.
- Normalize FalkorDBLite ISO-8601 instant strings in `ingest_replay.semantic_rows()` so `semantic_digest()` matches Neo4j `DateTime` values across engines.
- Implement the remaining 14 `GraphBackend` operations on `FalkorBackend` (replay carry-over/writes, structure & facet reads, symbol queries, embedding dimension health, constraint duplicate checks, secret scan paging, extraction candidate names, typed-assertion hydration, node namespaces, and artifact source owner lookup).

## 2026-12-03 - Match Falkor snapshot and repair receipt freshness

- Falkor snapshot coverage and embedding repair require the receipt timestamp to match the current vector, as Neo4j does.
- The dual-backend test checks current, replaced, undated, and malformed receipts through the snapshot and repair operations.

## 2026-12-03 - Keep backend refactor checks on the active query and artifact paths (#1159)

- Reuse the shared derived-view exclusion in Falkor erasure preview.
- Install the embedded FalkorDBLite dependency in the online CI job.
- Verify artifact domain rules at the shared repository, and retain coverage of injected Graphiti drivers and the structure pruning queries.

## 2026-12-03 - Embedded FalkorDBLite on GraphBackend (#1159)

- Wire the embedded store to the named graph operations and keep the standard runtime on Neo4j.
- Implement Falkor projection upgrade reporting, retained-work inspection, and version-checked operator resolution.
- Exercise both engines through named operations, erasure and retained projection work against disposable graphs.

## 2026-12-03 - Route application graph access through GraphBackend (#1158)

- Move graph operations, connection settings, and probes behind named backend methods. Keep Neo4j as the graph store.
- Keep Neo4j query and repository implementations in the Neo4j backend. Missing backend operations raise before touching the graph.
- Verify that application callers cannot bypass the backend and that runtime connections use the updated password after rotation.

## 2026-12-02 - archolith-menhir-client releases on its own tags (#1156)

- `.github/workflows/publish-client.yml`: a `client-vX.Y.Z` tag publishes `client/` to PyPI as `archolith-menhir-client`. It uses the same exact-commit `tests.yml` gate as the server release, checks the tag against `client/pyproject.toml` and `menhir_client.__version__`, installs the wheel on its own and refuses it if it pulls in the server, Graphiti or the web stack, then publishes with trusted publishing and creates a GitHub release not marked Latest. `v*` tags and `publish-pypi.yml` are unchanged.
- `deploy/release_pipeline.py`: `pypi-state --project` (the server or the client; default the server) so a retried client release adopts the client files PyPI already has.
- `docs/runbooks/release.md`: client release steps and the one-time setup (PyPI trusted publisher, `client-v*` in the `release-tags` ruleset). `client/README.md`: install from PyPI; versioning.
- Tests: `tests/test_publish_client_workflow.py` (tags never cross, the test gate matches the server's, version checks, isolation smoke, token only in the publish job, pinned actions); `pypi-state` asks PyPI about the project it is given and refuses others.

## 2026-12-02 - Projection upgrades resolve held work in the background, quarantine bad rows and report per host (#1145, #1146, #1154)

- `src/menhir/services/projection_upgrade.py`: scheduler start only publishes (`publish_projection_definitions`). The retained-work policy runs in `RetainedWorkResolver`, a resumable pass that stops between items, keeps its place, runs in time slices checked after every item, retries an unreadable page up to five times, and ignores a second concurrent `run`. Without a policy the pass is one count query. `prepare_projection_definitions` remains as the blocking form for tools and tests. `ProjectionUpgradeReport` gains `state` (`running`, `stopped`, `done`) and `as_dict()`. (#1145)
- `src/menhir/services/maintenance_scheduler.py`: a lane with retained work runs `resolve_retained_projection:<id>` in 10-second slices every 5 seconds, before its reconcile job. The pass stops on shutdown or lease loss, and the job retires (`_JobState.retired`) once the pass is done; its last report stays in status. `core/runtime.py` builds the resolvers. (#1145)
- `ProjectionLifecycleRepository.retained_work` quarantines a malformed retained row, as scoped pending reads do, and continues past it; a quarantined hold no longer refuses writes to its target, and the next write replaces it. New reads: `retained_count`, `quarantined_work`, `preparation_reports`. (#1146)
- `record_preparation_report` stores each host's latest report per definition (`ProjectionPreparationReport`, a new unique `report_key` constraint), on publication and after every page of the pass. A `running` report never overwrites a `done` one at the same version; reports untouched for 30 days are removed. `attention` covers only passes at the current version. (#1154)
- `menhir projections list` shows each host's last pass per definition and an `attention` list (failed policy answers, `retained_read_failed`, `superseded_during_startup`); new `menhir projections quarantined --definition`. (#1146, #1154)
- `scripts/projection_stress/`: hosts publish, then run the pass in slices and record reports, as the runtime does; the report lists the quarantined bad row and the passes `list` flags.
- Tests: the resolver (budget, stop and resume, progress, no-policy count, an error retried next run), the lane job, startup wiring, `list` and `quarantined`, and on Neo4j a malformed held row quarantined, listed, skipped by the pass and healed by the next write.

## 2026-12-02 - archolith-menhir-client: a small async client for the core profile (#725)

- `client/` (new distribution, `archolith-menhir-client` 0.1.0): `MenhirClient` over httpx for recall, context, flagged reads, provenance, `add_memory`, `query_structure` and todos, through `/api/internal/backend/{operation}`. Imports nothing from Menhir. README states the 0.x compatibility policy.
- `tests/test_menhir_client_contract.py` (new): every client operation is dispatched by the server, accepts every argument the client sends and receives every argument it requires, with filled and empty calls; tiers stay readonly or agent; importing the client loads no server modules; online, the todo methods round-trip through the real HTTP runtime.
- `client/tests/`: paths, identity headers, bodies and errors against a mock transport.
- Review fixes: `recall` includes this session's memories and waits for pending ones (as the `recall_memories` tool does); any non-2xx, a redirect included, raises `MenhirError`, which now carries `code` and `request_id` and also covers network errors and non-JSON replies; `add_memory` raises on a failed write; `base_url` and `timeout_s` hold with a supplied `http_client`; defaults match the MCP tools; LICENSE and NOTICE ship in the wheel; the README states the pin, allowlist and token-auth limits. The contract test checks `query_structure` params against the structure query and maps every method to a `core` tool.

## 2026-12-02 - A stress harness for projection extensions (#725)

- `scripts/projection_stress/` (new): runs a strict ledger extension (three versions with different semantics) against a disposable Neo4j. It uses separate writer, host and sampler processes, and covers warmup, host kills and materializer chaos, a poison record, a rolling v1 to v2 upgrade under traffic, the `menhir projections` CLI, a drain, and a large retained backlog with a planted malformed row. Verification is exact: no lost or phantom writes, every View equals its fold at its version, and each generation has one receipt. `report.md` lists the gaps the run hit, each with a number. The harness refuses the shared ports and any non-empty DB that it did not create.
- `tests/test_projection_stress_ledger.py` (new): the fold semantics and upgrade policy the verifier relies on.
- `.gitignore`: `results/projection-stress/`.

## 2026-12-02 - `menhir projections`: list and resolve projection work held after an upgrade (#725)

- `src/menhir/cli/projection_ops.py` (new): `menhir projections list|held|migrate|retire`. Loads Menhir's `.env`, connects with the Neo4j settings and closes the connection on every path; needs no extension code. JSON output; exit 0 done, 1 refused, 2 usage error, 3 failed. `retire` is a dry run until `--apply`.
- `src/menhir/services/projection_operator.py` (new): `migrate` and `retire` act only on the exact generation (`--generation`) and the definition version (`--current-version`) the operator saw, both rechecked under the locks; a newer publication in between is refused. Every repository refusal is `ok: false`, never a traceback. `--by` is a printable name of at most 100 characters, recorded as `operator_<action>:<name>`.
- `ProjectionLifecycleRepository`: `resolve_retained_work_at_version`, `definition_current_version`, `retained_token`, `definition_summaries`. `migrate_retained_work` and `retire_retained_work` keep their signatures.
- `src/menhir/cli/saga_ops.py`: `menhir saga` loads Menhir's `.env` too.
- `.agent/workflows/operations_runbook.md`: a section on held projection work.
- `tests/test_projection_operator.py`: every refusal (stale generation, a version published after inspection or between the check and the lock, unpublished, corruption, bad `--by`), dry run, paging, exit codes, `.env` loading and connection close, and on Neo4j the whole path including a v3 publication after inspection.

## 2026-12-02 - Extensions publish at startup and resolve work left at an older version (#725)

- `src/menhir/extensions.py`: `ProjectionExtension` gains a required `semantic_hash` and an optional synchronous `on_retained_work(token) -> "migrate" | "retire" | None`.
- `src/menhir/services/projection_upgrade.py` (new): when the scheduler starts, each extension's definition is published, then its policy is applied to pending work retained at older versions, before any projection lane runs. `None`, no policy, a policy error or an answer that is not `"migrate"` or `"retire"` (of any type) leaves that item pending for review. When a newer version is published mid-run, the policy is not asked about the rest. A host older than the shared definition publishes and resolves nothing, so its lane idles. A changed hash without a version bump stops startup.
- `ProjectionLifecycleRepository.retained_work`: pages retained generations by work key, so held work cannot hide the rest. A malformed retained row stops that definition's scan at the row, on every start, until it is repaired.
- `src/menhir/core/runtime.py`: runs the preparation in a worker thread before the projection lanes are built.
- `examples/decision_timeline.py`, `examples/README.md`: the example declares its hash once, as `SEMANTIC_HASH`; authoring notes for upgrades, including keeping a previously published hash and that held work blocks writes to its target.
- `tests/test_projection_upgrade.py`: policy outcomes, paging past held work, older host, hash change, field validation (every async policy shape), wrong-type answers, a newer publication mid-run, an unreadable page, paging while work drains, and on Neo4j work left at v1 migrated, retired or held, then drained by the v2 worker. `tests/test_degraded_startup.py`: scheduler start prepares definitions before any worker exists, and a preparation failure stops it.

## 2026-12-02 - Extensions declare the contract version they were built for (#725 D4)

- `src/menhir/extensions.py`: `EXTENSION_API_VERSION = 1` and a required keyword field `ProjectionExtension.extension_api`. `RuntimeExtensions` refuses a missing, non-int or different value, so an incompatible extension fails at registration, before any graph or runtime resource exists. The number is separate from the package version and goes up only when the extension contract changes.
- `examples/decision_timeline.py`: declares `extension_api=EXTENSION_API_VERSION`. Extensions written for v0.3.22 must add the field.
- `tests/test_runtime_extension_registry.py`: a different version, `0`, `True`, a float and a string are refused; the field is required; `create_app` fails before the runtime connects or binds the process registry.

## 2026-12-02 - Graphiti fork 0.32.1.post5: fulltext ranking seam for replay (#469)

- `pyproject.toml`, `uv.lock`: `archolith-graphiti-core==0.32.1.post5`, fork commit `a46a2edd`. Pins, docs and release checks updated.

## 2026-12-01 - The replay digest compares the Graphiti stage only (#469)

- `src/menhir/cli/ingest_replay.py`: `semantic_rows` keeps entities and twins (nodes with `group_id`)
  and the edges between them. Queue nodes, `TurnEvidence` and skipped queue items are the replay's
  inputs or other stages' state. `_PRESENCE_ONLY_KEYS` compare as null-ness, as in the candidate
  digest; `scope` (lifecycle promotion) is left out by name. D8: 43 nodes and 110 edges equal.
- `tests/test_replay_scoped_digest.py`: other stages' differences do not count; ten kinds of
  Graphiti-output change still do.
- `.agent/tasks-ingest.md`, `docs/runbooks/release.md`: what the digest covers.

## 2026-12-01 - Self-bound episodes are seeded and replayable (#469)

- Under replay capture, an episode whose receipt carries a self-subject or inferred endpoint is now
  seeded too. The namespace's canonical and inferred self uuids go to the fork's new
  `uuid_seed_preserve` (`archolith-graphiti-core==0.32.1.post4`), so the reseed keeps the bound
  node's uuid and the pre-resolution hook still finds it (ADR 0010 unchanged: the reseed never
  assigns a reserved uuid, it only leaves one in place). Before this the call ran unseeded and its
  capture was `incomplete`, which made D8 episode 12 `unavailable`. On a fork without the parameter
  the old fail-closed path stays. Production (capture off) is unchanged.
- The twin records `ingest_graphiti_candidate_incomplete_reasons` (sorted reason slugs, null unless
  `incomplete`); the erasure tombstone removes it.
- Graphiti capture contract stays at version 2: it already defines seeded uuids under capture, and
  no complete receipt can change, since these calls were `incomplete` before.

## 2026-12-01 - Replay digests keep only whether an edge expired (#469)

- `expired_at` joins the presence-only keys, on edges and in node attributes. Graphiti stamps
  `utc_now()` when it invalidates an edge, so a replay that invalidated the same edge a few minutes
  later diverged at verification point 1 (D8 episode 8). Graphiti's decisions only test it for null.
  `valid_at` and `invalid_at` come from model output and stay hashed by value.
- `CANDIDATE_DIGEST_VERSION` is 4.

## 2026-12-01 - Replay digests ignore conflict-flagger bookkeeping (#469)

- The candidate digest now reduces `conflict_group_id`, `conflict_created_at`, `conflict_confirmed_at`
  and `conflict_pending_since` to null-ness. The conflict flagger writes a random group id and
  `datetime()` stamps during ingest, so a flagged candidate got a different digest on every run and the
  replay diverged at verification point 1. `conflict_status` stays in the digest.
- `CANDIDATE_DIGEST_VERSION` is 3, so earlier captures are refused rather than served.
- A replay `differs` row now records `outcome: reason` (for example
  `candidates: add_episode candidate universe changed`), not just the outcome.

## 2026-12-01 - Replay side: serve, verify, ingest-replay (#469 replay foundation, Phase 4b)

- `ReplayContext` (ContextVar, mode `verify|pay`) in `graphiti_replay_serving.py`: chat is served by
  (request digest, ordinal) at `openai_calls`, embeddings by input sha256 at
  `BreakerGuardedEmbedder`; both caches are bypassed while bound. Verify mode trips (and counts) any
  call that would leave the process: `create_embedding`, `_InstrumentedEndpoint.create`. A miss
  raises `ReplayMiss` and bumps a sticky counter the runner checks, so a swallowed miss still fails.
  `observation_store.stage` raises `ReplayMiss` under a context. Every hook is a no-op unbound.
- Verification point 1 (`MenhirPublishFence.after_write`, raises `ReplayDiverged` inside the
  publish transaction) and point 2 (before the READY write). Replay READY writes a reference receipt
  (`observation_store_id`, `replayed_from` twin fields; schema version unchanged) and stages nothing.
- Fixes found by the live run: the receipt outcome is now `complete`/`no_output` (it wrote `reusable`,
  which `receipt_from_twin` rejects); candidate digests reduce wall-clock `created_at`/`last_accessed`
  row keys to null-ness (`CANDIDATE_DIGEST_VERSION` 2, so earlier receipts differ on inputs);
  replay needs a target with indexes (the CLI runs `prepare_memory_runtime`).
- A replay without a capture fails closed: the fence refuses to publish and READY is not written
  (`replay_without_capture`). `--apply` refuses a target that is the source graph and a process
  telemetry DB or `--journal-db` that is the source sidecar.
- Known limit: a source attempt that got no response (a timeout) replays as a miss. Flex 429
  retries stay inside the backoff and do not count as attempts.
- `claim_pending_episode(reserved_twin_uuid=)` lets a replay reuse the source twin uuid.
- `services/graphiti_replay.py`, `menhir ingest-replay`, sidecar table `graphiti_replay_outcomes`
  (structural, listed as non-content in the erasure inventory), read-only `read_readonly`.

## 2026-12-01 - Replay receipt capture side (#469 replay foundation, Phase 4a)

- With capture on, the publish writes `BlockedOutcome(unavailable, pending_finalize)` plus the
  capture id on the twin; the READY write (`mark_episode_ready_with_receipt`, one fenced
  transaction via `run_fenced_call`, returns `ready | not_owner`, a fenced one raises `FenceLost`)
  turns it into a reusable receipt only when the capture id matches and the capture and request
  log are complete. A twin finalized under another claim is `unavailable: finalize_interrupted`.
- `stamp_and_finalize` builds and stages the observation off the loop before READY, deletes the
  staged row when READY did not commit, and indexes the written uuids afterwards. The conflict
  cooldown answer is recorded on the capture. Capture off still calls `mark_episode_ready`.
- `receipt_from_twin`, `authorize_observation` and `verify_candidate_universe` (the split of
  `load_graphiti_observation`); optional additive receipt fields keep the schema at version 1;
  `docs/graphiti-replay-receipt.schema.json` regenerated.
- `ReplayMiss(BaseException)` in `graphiti_replay_serving.py`: the worker releases the claim as
  failed (`replay_miss`) and keeps running; the circuit breaker frees a half-open probe without
  counting a failure. Nothing raises it yet (Phase 4b).

## 2026-12-01 - Replay stays bench-only (#469 replay foundation)

- `prompt_attributes='declared'` (D9) is passed only under replay capture; production prompts
  are as before #469 (two `test_graphiti_client.py` expectations restored).
- The worker binds the job-wide request log only under capture; otherwise `add_episode` keeps
  its per-call log. The anchored-time caches are skipped only under capture (restores the two
  pre-Phase-1 cache expectations).
- Production declares `graphiti` stage contract 1 again; the capture contract is
  `GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION` = 2, for receipts.

## 2026-12-01 - Observation retention store and erasure (#469 replay foundation, Phase 3)

- New `graphiti_observation_store.py` and `domain/graphiti_observation.py` (`graphiti-observation.1`):
  `stage` (one sqlite transaction, read back, `StageRefused` routes as a publish fence), `read`
  (hash check, 64 MiB cap, twin bound), `delete`, `drop_purged`, `sweep`, and a pure
  `build_observation` that refuses (`ObservationIncomplete`) when a body or vector was not kept.
  Nothing calls `stage` yet (Phase 4).
- Sidecar tables `graphiti_observations`, `graphiti_replay_vectors`, `graphiti_replay_subjects`,
  `erasure_namespace_floor`, with BEFORE INSERT triggers: a denylisted subject or a gate epoch
  below the namespace floor drops the observation; a vector needs a live parent payload.
- Erasure: two `INDEXED_SUBJECT` inventory entries (`via_bucket`, `extra_key_columns`); the purge
  ORs the namespace key clause with the subject index; the coordinator raises the floor on a
  namespace erase and on saga replay, and drops purged observations after residuals read zero.
  Existing `graph_operations` purge SQL is unchanged.
- Under replay capture the job's request log keeps each attempt's raw completion (taken at
  `openai_calls`, valid or not) and each embedded vector. Off by default.
- `ingest-plan` receipt inventory: observation and vector counts per namespace.

## 2026-12-01 - Candidate universe capture (#469 replay foundation, Phase 2, Menhir half)

- New `graphiti_candidate_capture.py` (`CandidateCapture`, a `ResolutionTrace`): per-candidate
  content digests at record time, ordinal keys, empty pools, hook reads, a View/structural guard
  and a stable `universe_sha256`. Off by default: `MENHIR_GRAPHITI_REPLAY_CAPTURE`.
- The publish fence writes `ingest_graphiti_publish_seq` (per-namespace, strictly increasing),
  `ingest_graphiti_candidate_status` and `ingest_graphiti_universe_sha256` on the twin when
  capture is on; the erasure tombstone drops them.
- `add_episode` always passes `prompt_attributes='declared'` (two `test_graphiti_client.py`
  expectations updated); with capture on it also passes `resolution_trace` and
  `uuid_seed=<twin uuid>` when the installed fork accepts them (else `not_captured`). A call with
  a declared or inferred self endpoint runs unseeded and is `incomplete`.
- The correlation `search_scored` result list is captured in full (D0 (b)).
- Exact vector scan under capture; `uuid` tie-break on the ANN `ORDER BY`.
- Extraction stage contract `graphiti` version 2 (baseline fixture and compatibility registry).
- `pyproject.toml`, `uv.lock`: `archolith-graphiti-core==0.32.1.post3`, fork commit `7c938a59`
  (candidate-universe seams). Pins, docs and release checks updated.

## 2026-12-01 - Embedding and chat attempt fingerprints (#469 replay foundation, Phase 1)

- `graphiti_request_log.py`: chat entries carry an attempt ordinal and an outcome (`ok`,
  `invalid_response`); the combined digest is a sorted set over `(digest, ordinal)`. An attempt
  that ended without a response leaves the log incomplete unless an identical request follows.
  Digest version 4.
- Embeddings are fingerprinted at one choke point, `BreakerGuardedEmbedder.create` /
  `create_batch` (cache and network returns, vectors after the dimension cut);
  `embed_query` records only on its fallback branch. The twin gains
  `ingest_graphiti_embed_status`, `ingest_graphiti_embed_inputs_sha256` and
  `ingest_graphiti_embed_vectors_sha256`; the erasure tombstone drops them.
- The adapter retry loop and `OpenAIStyleChatBackend.create_chat_completion` (fact repair, merge
  judge, rehydration) record every attempt that returned a response.
- The ingest worker binds one request log around the whole extraction job, so post-publish
  calls are recorded. The anchored-time resolver and attach check skip their cache when a log is bound
  (two existing tests updated for that).
- Receipts stay `failed` or `unavailable`; nothing here is replayed yet.

## 2026-12-01 - v0.3.22: Fresh PyPI installs can call the model again (openai bounded below 3, #1108); polyglot Tree-sitter scanner for TS/JS, Kotlin/Java, Go, Rust and C/C++ (#1077); versioned ingest manifests and ingest-apply (#469)

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.22. No dependency changes in this commit.

## 2026-12-01 - Fresh installs resolve a working openai client (#1108)

- `pyproject.toml` declares `openai>=2.45,<3`. Nothing bounded it before, so `pip install
  archolith-menhir` took openai 3.x, whose httpx2 client rejects the httpx `CachingDNSTransport`
  with an `AssertionError` on every chat and embedding request. Found by the first-ten-minutes
  run on the Debian harness; the lock and dev environments were on 2.45.0, so CI never saw it.
- `tests/infrastructure/test_dns_cache.py` sends a request through the built client (fails on
  openai 3.61 with the original assert); `tests/test_production_dependency_pins.py` checks the
  bound.

## 2026-11-30 - Graphiti dependency fingerprints on the published twin (#469)

- `infrastructure/graphiti_request_log.py`: a per-`add_episode` log, bound through a context
  variable, of digests of the chat requests Graphiti makes. Also a digest of the ordered causal
  prefix. Digests only.
- `graphiti_llm_adapter.py`: each successful request is fingerprinted as sent. A fingerprint
  failure marks the log incomplete and never triggers an LLM retry.
- `publish_fence.py`: the link statement writes the causal-prefix and request fingerprints on the
  twin, and `READ_CONTEXT` previous-episode edges keep Graphiti's order as `position`. They were
  sorted before.
- `enrichment_steps.py` binds the log around the call; `memory_queries.py` erasure tombstones
  drop the new fields.
- The anchored-time resolver and attach check record into the same log (cache hits included);
  their timeouts and errors mark it incomplete. Digest version 2.
- `ingest-apply` recounts before trusting an APPLIED journal, and refuses when a re-restored
  copy needs the work again. Re-embeds go through `openai_calls`. Six read queries no longer opt
  into re-execution (CF-158 ratchet).
- View repair claims without an operation id (the consolidation scheduler) skip `ingest-apply`
  receipts, so only the approving run rebuilds them at its pinned `as_of`.
- `ingest-apply` binds the embedding dimension and stage versions into the SHA and the resume
  check, refuses a target whose embeddings `inputs_sha256` does not approve the resolved
  embedder, and refuses a graph whose store id differs from the source manifest's (now written
  by `ingest-export`). An unexpected error leaves the run INCOMPLETE and unleased.
- Request fingerprints digest the request as sent (after shaping, with extras, service tier and
  the endpoint), captured in `openai_calls`; digest version 3. The twin gains
  `ingest_graphiti_request_log_status`, so zero requests, an incomplete log and no log differ.
- `ingest-apply` renews its lease on pages without calls, during the recount and while
  producing receipts; a projections resume refuses when its receipts were purged.
- `ingest-apply --stage embeddings` sends one embeddings request per page instead of one per
  episode. The budget counts inputs and is journaled before each request; a failed request is
  retried one input at a time; writes stay conditioned per episode.
- Receipts stay `failed` or `unavailable`: the candidate universe and observation retention are
  still not captured, so the ingest hold stays.

## 2026-11-30 - `menhir ingest-apply --stage projections`: approved scalar View rebuild (#469)

- `services/ingest_apply_projections.py`: the dry run lists (kind, namespace, subject) targets and
  a manifest SHA over the snapshot, scope, pinned `--as-of`, fold settings and targets. Apply
  produces one `ViewProjectionRepair` receipt per target, keyed by the SHA, and drives the
  existing repair pass with `--max-rebuilds`. It is APPLIED when every approved receipt is
  complete. Model calls: none.
- `view_projection_repair.py` (infrastructure): subject listing, an idempotent receipt producer,
  status counts, and an optional `operation_id` filter on `claim_pending`.
- `view_projection_repair.py` (service): `run_pending` gains optional `operation_id` and `as_of`.
  The scheduler path is unchanged.
- `ingest_apply_runs.py`: `record_batch`.

## 2026-11-30 - `menhir ingest-apply`: approved stage-local re-embed of a restored snapshot (#469)

- `cli/ingest_apply.py`, `services/ingest_apply.py`: dry run prints the targets and a manifest
  SHA (snapshot identity, scope, model, input version, target uuids); `--apply` needs that SHA,
  an embed-call budget and `--offline-snapshot`. Refuses erasing or in-flight namespaces;
  excludes a namespace whose erasure starts mid-run. APPLIED only after a recount finds nothing
  left. Benchmark/offline only.
- `infrastructure/ingest_apply_runs.py`: `ingest_apply_runs` journal with an owner-token lease;
  calls are counted before they are made, and a resume must match the approved snapshot, scope
  and model.
- `episode_lifecycle.py`: `list_episodes_needing_reembed`, `reembed_scope_state`, and an optional
  vector-timestamp CAS (`expected_embedding_at`) on `set_episode_content_embedding`.
- `services/source_embedding_write.py`: one embed-and-write path shared by the scheduler repair,
  the backfill script and ingest-apply.

## 2026-11-29 - Remote MCP can list 11 tools and find the rest with search_tools

- `src/menhir/api/mcp_remote.py`: `TierFilteredFastMCP` gains tool-search mode. `tools/list`
  returns the 9 pinned tools plus `search_tools` (BM25 over name, description and parameter
  names, 10 compact results) and `call_tool`. The advertised catalog drops from about 70K to 16K
  characters for an operator client. Off by default; a client opts in with the
  `X-Menhir-Tool-Search: 1` header or `?tool_search=1`, or the server sets
  `MENHIR_REMOTE_TOOL_SEARCH=1`. Search and `call_tool` see only the caller's tier- and
  allowlist-filtered catalog, and the invocation gate still runs.
- `tests/test_remote_tool_search.py`: readonly never lists, finds or runs a higher-tier tool;
  `call_tool` refuses tools outside the allowlist and the synthetic names; the switch order;
  the pinned list matches the stdio gateway.
- `.env.example`, `.agent/endpoints.md`: document the switch.

## 2026-11-29 - A conformance check for separately installed projection extensions (#725)

- `examples/projection_conformance.py`: `verify_scoped_erasure` lets an extension author check,
  against a disposable graph, that two namespaces with the same record ID stay separate, that an
  update creates View history, and that erasure removes the record from current and historical
  Views while other records survive.
- `examples/pyproject.toml`, `examples/README.md`: the decision timeline example installs as its
  own package (`menhir-decision-timeline-example`), with instructions for running the check.
- `tests/test_decision_timeline_extension.py`: runs the check through Menhir's HTTP app from the
  source tree and, when the example is installed, from the installed package, then restarts and
  confirms the results persist.

## 2026-11-29 - Tests never overwrite the real project-index.json

- `tests/conftest.py`: an autouse `isolated_project_index` fixture points
  `scheduler_tasks._PROJECT_INDEX_PATH` at a temp file for every test. `test_beacon_provider`'s
  watcher test called `refresh_structure_graphs` unredirected and replaced the operator's
  `~/.claude/hooks/project-index.json` with a single temp "shop" entry.
- `tests/test_project_index_isolation.py`: fails if the fixture is removed.

## 2026-11-29 - Docs-only PRs skip the online and cross-platform test runs

- `.github/scripts/pr_scope.sh`: decides whether a PR is docs-only (every changed file under
  `docs/` or `.agent/`, or a top-level `*.md`). Pushes, manual runs, an empty diff and any error
  run everything.
- `.github/workflows/tests.yml`: `online-tests` and both `offline-tests (<os>, <py>)` jobs gate
  their steps on it, so their required checks still report. `lint` and the Ubuntu
  `offline-tests` job always run, since that job holds the tests that read real docs.
- `tests/test_ci_pr_scope.py`: pins the docs-only rules against real merge commits.

## 2026-11-28 - v0.3.21: Lean coding-agent loopback profile (MENHIR_LOOPBACK_PROFILE=lean), opt-in source-memory session window, and the Wave 1 fixes

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.21. No dependency changes in this commit.

## 2026-11-27 - Opt-in source-memory session window (#1057)

- With session spreading enabled, recall can add bounded same-session neighbors to the top source
  hit when the selected slots leave no room for same-session backfill. Anchors at either end can
  expand toward the populated side.
- The operator guide and environment example describe the disabled-by-default setting, additive
  result count, and separate neighbor snippet cap.

## 2026-11-27 - Read-only versioned ingest planning (#469)

- Review fixes (2026-11-29): a source-memory vector receipt carries the vector's write time, and
  the exporter credits it only while that matches `content_embedding_at`, so a pre-receipt
  release that replaces the vector no longer inherits the old receipt. The planner blocks reuse
  when coverage records zero evaluated units or when the receipt inventory withheld a namespace
  during an active erasure.
- Coverage evidence (2026-11-29): `ingest-export` reports observed source-memory vector coverage
  (complete, stale, unknown or failed per episode, withheld during an erasure). It uses the
  population predicates the embedding listing now shares. Coverage gains a `basis` label. A
  default-off setting, `MENHIR_PERSONAL_MEMORY_SCALAR_EVALUATION_RECEIPTS_ENABLED`, stamps user
  turns every scalar sample read in full, in the statement that advances the scalar cursor.
  Review fixes (2026-11-30): a vector counts as complete only for the configured embedder model
  (coverage is withheld when it is unresolved), and a turn the episode builder cut is never
  stamped. The receipt also digests the extraction settings, dropped exact duplicates are stamped
  through the copy that was read, and the export re-reads the erasure fence after its scans.
- Release compatibility gate (2026-11-29): `ingest-plan` checks stage and graph schema version
  changes against registered compatibility decisions and blocks unregistered ones. Declared stage
  versions are tested against the last release baseline. Unregistered embeddings or projections
  version changes, which used to suggest `reembed`/`rebuild`, now block. Review fixes
  (2026-11-30): a registered decision no longer hides an input change, upstream work or a Graphiti
  build change; the heaviest required action wins, and a stage is contained only when its own
  migration is the sole cause of work. `ingest-plan` blocks a target stage whose version differs
  from this build's. The release baseline moved to `tests/fixtures/ingest-stage-baseline.json`,
  and fingerprint tests pin the source capture and scalar projection behind their versions.
- Hardening (2026-11-29): embedding repair and the backfill script record the same vector
  receipt as the worker; the exporter keys namespaces like the erasure fence. Manifests reject
  whitespace-padded values, target coverage and loosely typed legacy fields, and CLI errors no
  longer echo supplied keys. Replay receipts bound identifier fields, look up the observation
  adapter by schema id, and report lookup failures as blocked.
- Fenced Graphiti publication records whether replay capture is unavailable or extraction
  collapsed. Snapshot exports count visible, same-namespace markers without claiming replay coverage.
- Added the typed Graphiti replay receipt and generated JSON Schema. Offline reuse checks require
  matching source, producer, and dependency evidence before releasing a validated observation.
- `menhir ingest-export` emits a planner-compatible manifest with aggregate receipt counts from
  explicitly scoped snapshot namespaces. It leaves stage compatibility unknown and withholds
  counts from namespaces with an active erasure fence.
- Queue creation records the source artifact version. The worker records the version and digest
  of the text used for a source-memory vector on the same fenced write as the vector. Erasure
  removes both receipts with the episode artifacts.
- `menhir ingest-plan` reads a snapshot manifest and reports recorded coverage. Supply a target
  contract to classify candidate reuse and migration work. The planner reports legacy coverage
  gaps and leaves graph state untouched.

## 2026-11-27 - Wave 1 fixes (#1041-#1047)

- Enrichment preflight (#876): the episode body is cut to the preflight token budget, so
  preflight checks the body that is sent, and intake checks the same budget. A blank error is
  retryable.
- Intake status (#880, #879): a project-scan queue timeout reports `OUTCOME_UNKNOWN`, and the scan
  passes an idempotency key, so an unchanged re-scan replays its episode instead of adding a
  duplicate. With no enrichment worker in the process, intake returns QUEUED for queue recovery
  and enqueues nothing; stale-lease recovery counts only what it enqueued.
- Embedding scripts (#967, #969, #970): source-embedding repair and the episode backfill redact
  before embedding, as ingest does. Vectors are cut to the configured dimension; a short vector is
  refused and reported. The dimension repair skips blank text, matches identity on write (a changed
  row is reported `stale`) and validates the relationship type.
- Context hook (#873): a stale memory always keeps its advisory. The formatter trims only between
  entries, the hook gives `build_context` the budget left after its lists, and TODOs the hook shows
  are not repeated. The wiki section is removed.
- Recall (#923, #922): stale labels cover every returned memory, not only the 200 most recently
  dirtied anchors. A failed observation or scalar-history lane rolls back and adds a note. Injected
  authority, observation and history views get up to half the reranker head, and leading authority
  views are kept through the result cut.
- Correlation and consolidation (#871, #872, #939, #919): one correlation scan loop, which stops
  once the node is merged away. `create_related_to_edge` reports only edges it created. The merge
  vetoes run off the event loop. A pair an operator unmerged is never merged again automatically.
  Paging no longer stops early, and audit rows follow the uuids actually changed.
- Publish to READY (#905, #906, #878): the publish records the extraction outcome, and an empty twin
  finalizes READY only when extraction really was empty. Finalize-from-link runs the post-publish
  steps on the stored text. A FAILED row with a completed link goes back to the worker; with no
  attempt left it needs `force_reset_failed_episode`. A failed fact repair is logged, not fatal.
- Cleanups in the same PRs: one chars-per-token ratio, one embed-input helper, removed dead hooks,
  aliases, Protocol members and the always-zero `reconciled` count.

## 2026-11-26 - Wave 1 follow-ups (#1013-#1018)

- Consolidation (#1008): a failed contradiction search no longer promotes the candidate
  unchecked; it waits for the next pass like a failed merge check. `merge_errors` is in the
  completion log, the consolidation event and the scheduler job result.
- Source-embedding repair (#1009): each exclusion records a failure event (with its failure
  count, so a re-exclusion after the cooldown is kept) and the run returns an `excluded` count.
- Embeddings and provenance (#1006): the startup report shows TypedAssertion dimensions
  without blocking on them, and preflight warns on a mismatch. The count-key cosine skips rows of
  another vector size. Provenance orders receipts by instant, in UTC, and a malformed stored time
  no longer fails the query.
- Failed-enrichment retry (#1007): unparked rows, then parked rows that gained a twin link, come
  before the daily recheck batch, so the recheck can't crowd out new candidates and a late twin
  link is finalized on the next tick.
- Derived rederive (#1005): a run that stops on an outage or has errors is recorded as failed
  (opt-in `job_failed`). A failed repair is requeued after seven days, at most three times. A
  fact rewritten while the embedder fails stays searchable and is re-embedded later; a fact the
  embedder keeps rejecting stops after three tries (`embed_failed`). Its failure events,
  including the attempts-exhausted event from #874, are no longer collapsed by the event
  store's duplicate check.
- Tests (#1010): three Windows-flaky tests no longer depend on wall-clock timing.

## 2026-11-26 - Wave 1 maintainability fixes (#998-#1004)

- `view_entropy` (#966): `max_views` must be an integer in 1..200 and `top_k` one in 1..50; other
  values get `invalid_argument` over MCP and HTTP 400 over REST.
- Merge eligibility (#888): the path-name regex is a query parameter, so Cypher no longer
  unescapes it. A name counts as a path only when it is path-shaped, such as `src/menhir/x`,
  `C:\Users\x`, `~/notes` or `main.py:42`; `Node.js`, `CI/CD` and `docs/plans` stay mergeable.
  The anchor-project veto fires only when both sides are anchored to different project sets.
- Observation search (#900): stale-dimension embeddings are skipped by a size guard instead of
  failing the scalar lane.
- Source-embedding repair (#921): an episode that fails three times is skipped for seven days,
  so it no longer blocks the episodes behind it. A probe after any error tells an outage from a
  bad episode, and an outage counts against no one.
- Lifecycle consolidation (#938): one failing merge no longer aborts the pass. The candidate is
  neither promoted nor TTL-deleted that pass, and the next pass decides it.
- Failed-enrichment retry (#925): rows that will never be retried are parked for their current
  failure, so they stop filling the window and writing a failure event every tick. A new
  failure re-admits a row, and parked rows are rechecked daily.
- Derived rederive (#874): an LLM outage, a config fault (unknown model, unimplemented backend)
  or a slow item no longer burns repair attempts. The item is deferred behind the queue.
  Exhausting attempts records a failure event, and one item's graph error no longer ends the
  batch.
- Follow-ups: #1005-#1010.

## 2026-11-26 - A namespace-scoped recall shows only that namespace's facts

- `memory_queries.fetch_temporal_facts` takes `namespace` again and scopes the fact edge with
  `tenant_scope_cypher`, as `timeline_facts` does; `recall_pipeline` passes the recall's namespace.
  Before, an entity admitted in one namespace showed facts written from another namespace's
  episodes (production had 195, from Graphiti dedupe across groups before Archolith/graphiti#38).
- `consolidation_queries.requeue_conflicts_for_llm_review` scopes with `tenant_scope_cypher`, so a
  node carrying only `group_id` is no longer treated as `default`.
- Tests: new `tests/test_scoped_fact_fetch_live.py` (both fail without this change). Changed
  `test_fetch_temporal_facts_has_no_namespace_parameter` (CF-279 removed an unused parameter; it
  is now used), the expected params/kwargs in `test_recall_temporal_facts.py`, and pruned
  `consolidation_queries.py` from the CF-127 baseline (no hand-written predicate left).

## 2026-11-26 - Docs: namespaces are not tenancy

- `README.md`: new "Namespaces are not tenancy" section under Security and privacy. A namespace
  organizes memory and scopes recall; it is not an access boundary, and Menhir has no tenant model.
- `domain/namespace.py`, `domain/retention.py`, `core/tenancy.py`: docstrings record the
  2026-11-15 owner decision and say that helpers named "tenant" mean namespace scope. No code changes.

## 2026-11-26 - v0.3.20: Menhir links and conflict groups stay inside one tenant

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.20. No dependency changes in this commit.

## 2026-11-26 - Menhir links and conflict groups stay inside one tenant

- `correlation_queries.py`: `create_related_to_edge` refuses a pair in different tenants, and
  merge bridges only the absorbed node's neighbours in the survivor's tenant.
- `consolidation_queries.py`: `bridge_and_delete` and `bridge_edges_for_nodes` bridge only
  neighbours in the removed node's tenant, with or without a namespace argument; `set_conflict`
  refuses a cross-tenant pair; the decay and session candidate queries report the tenant from
  `namespace` or `group_id`.
- `memory_queries.py`: `fetch_adjacency_pairs` scopes with `tenant_scope_cypher`.
- Tenant here is `canonical_tenant_cypher`: `coalesce(namespace, group_id, '')`, with `''` and
  `'default'` the same. Production held 581 cross-tenant Menhir links; one unscoped
  `resolve_conflict` on 2026-11-26 created 135 of them, which were deleted.

## 2026-11-26 - v0.3.19: Graphiti fork 0.32.1.post2: default-namespace dedupe and invalidation stay in the default group (Archolith/graphiti#38); the Graphiti differential check script

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.19. No dependency changes in this commit.

## 2026-11-26 - Graphiti fork 0.32.1.post2: default-group searches stay in the default group (Archolith/graphiti#38)

- `pyproject.toml`, `uv.lock`: `archolith-graphiti-core==0.32.1.post2`, fork commit `bcae80b8`. Pins, docs and release checks updated.

## 2026-11-26 - v0.3.18: Retire and restore memories (visibility only), retired entities follow their sources, the report-only retire judge, GitHub and GitLab tokens redacted whole (GHSA-ppqh-gffg-6j74), Graphiti fork 0.32.1.post1 (upstream v0.32.1), cross-encoder rerank as a batch oracle, Graphiti prompt names in LLM telemetry, and recall, projection and artifact fixes.

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.18. No dependency changes in this commit.

## 2026-11-26 - Backfill, corpus audit, and OAuth fixes

- Counted eligible embedding backfill rows across all dry-run pages and capped previews at five.
- Matched Git rename paths to tracked paths when a corpus scan starts below the repository root.
- Bypassed the default embedding cache for requests with explicit vector dimensions.
- Validated the required S256 challenge before OAuth consent and preserved registered callback query encoding.
- Reported which scope tiers are configured in OAuth operator preflight.
- Warned in OAuth preflight when a JWKS URL is malformed or uses an unsupported scheme.
- Documented how saga summaries count skipped and ownership outcomes.

## 2026-11-25 - Logging, timeline, telemetry and provider fixes

- Honored `MENHIR_LOG_LEVEL` in the shared logging entry point when callers omit a level.
- Documented the 200-event read cap and replay order in `infrastructure/audit_trail.py`.
- Serialized the duplicate check and insert in `infrastructure/telemetry/event_store_failures.py`.
- Carried the requested date window across next and previous cursors in timeline recall.
- Returned empty text for synchronous chat completions with no choices.
- Preserved newer circuit-breaker billing holds when an older probe settles.
- Resolved explicit Graphiti providers without parsing an unused chat provider fallback.
- Logged and handled SQLite startup failures when saving Recall Lab and Extraction Lab history.
- Preserved subsecond precision in server-generated stale-anchor verification receipts.
- Reported measured zero-millisecond lifecycle averages as zero.
- Kept the telemetry feature dashboard available when timestamps with and without offsets are mixed.
- Directed unmerge operators to the supported read-only `--inventory` option.
- Dropped malformed telemetry events without letting serialization errors escape into the caller.
- Serialized telemetry log counter updates and eviction across threads.
- Listed reversible merges beyond the first 100,000 committed journal operations.
- Bounded both stale-anchor diagnostic list endpoints while retaining zero-result requests.
- Honored legacy default namespaces in scalar activation and kept projection repairs scoped.
- Bounded recent SQLite telemetry reads to 500 rows.
- Reused one chat client when concurrent calls first reach the same cache key.
- Refused to mark a source unresolved when its audited state had changed.
- Confirmed saga writer ownership before dispatching the first guarded graph mutation.
- Indexed recent telemetry events by timestamp so SQLite can read them in order.
- Removed a quadratic scan when rebuilding mixed-hit embedding batches.
- Shared one lazily constructed synchronous chat client across concurrent callers.
- Validated normalized research derivation receipts and accepted a valid episode UUID when the index is null.
- Made implicit recall ratings claim distinct receipts under concurrent requests.
- Rejected conflicting LME repair modes and reported matched updates.
- Rolled back LME timestamp repairs when an episode changes after preflight and restored originally missing timestamps on revert.
- Preserved the occurrence time of telemetry events queued for a background writer.
- Scoped LME timestamp verification to the repair namespace and refused writes on control or repaired-row mismatches.
- Preserved argument boundaries when the OAuth smoke CLI starts a local server.
- Mapped LME session times by question and preserved hyphens in session IDs.
- Rolled back LME scalar timestamp changes when the number of matched rows differs from the plan.
- Refused ambiguous benchmark namespace suffixes and reported empty proposals for each affected comparison arm.
- Corrected the Auth0 diagnostic routes and surfaced malformed or failed responses.
- Rejected nonpositive PIDs as proof that a recorded writer stopped.
- Removed URI credentials from telemetry previews and kept serialization failures inside the affected recorders.
- Reported complete dirty-file and stale-anchor totals while keeping the diagnostic lists bounded.
- Closed the CIMD cache connection if SQLite schema setup fails.
- Guarded episode embedding backfills with the full content observed before the model call.
- Loaded Menhir's configured environment file in the unmerge CLI while preserving shell precedence.
- Failed the Auth0 smoke check on partial credentials or missing responses and reported optional skipped checks.
- Rejected duplicate OAuth permission scopes and non-finite OAuth settings at startup.
- Cleaned new OAuth display names and validated client registration metadata before storage.

## 2026-11-25 - Menhir fixes for recall, artifact tools, and telemetry

- Corrected the output descriptions in `mcp/tools/ops/list_artifacts.py` and `get_artifact.py`.
  Connected clients see them after reconnecting (#828).
- Used affinity matrix order to break recall explanation ties in `domain/intent_affinity.py` (#849).
- Included the oldest telemetry event and the applicable coverage note in the JSON from `cli/tool_usage.py` (#506).
- Chose the display name from the latest contributor in canonical order in `domain/scalar_history.py` (#856).
- Skipped the recent-memory lookup at zero and rejected negative limits in
  `mcp/tools/recall/recall_context_memories.py` (#836).
- Rejected missing and non-directory validation roots in `services/artifact_reconciliation_service.py`
  and `cli/artifacts.py` (#863).

## 2026-11-25 - Graphiti fork 0.32.1.post1: sync upstream graphiti v0.32.1 (Archolith/graphiti #35)

- `pyproject.toml`, `uv.lock`: `archolith-graphiti-core==0.32.1.post1`, fork commit `3f900b9e`. Pins, docs and release checks updated; no other locked package changed.
- Upstream adds opt-in concurrent ingestion, which the fork refuses whenever a Menhir hook, `new_episode_uuid` or `publish_fence` is in use, so Menhir's ingest path is unchanged. A record/replay run of the consumer-session acceptance test against 0.31.2.post4 and this version produced the same graph and report.

## 2026-11-25 - GitHub and GitLab tokens are redacted whole, not just their prefix (GHSA-ppqh-gffg-6j74)

- `domain/secret_scrub.py`: detect-secrets' GitHub and GitLab plugins capture only the token prefix (`ghp`, `glpat`), so `redact()` replaced the prefix and kept the body, in stored memory text and in every output guard built on it (recall, API responses, Explorer, hooks, backend payloads). A `glcbt-` token without its optional part was not found at all. Both plugins are replaced by full-token patterns that accept everything they did, and longer tokens.
- `tests/domain/test_secret_scrub_full_token.py`: each format is redacted whole; a census fails if an enabled plugin with a capture group has not been reviewed.
- Memories stored before this fix keep the token body until re-scrubbed or erased. `menhir secrets scan` counts them.

## 2026-11-25 - `menhir retire judge`: a report-only judge that suggests why a memory could be retired

Step 3 of the retire plan. It writes nothing to the graph and retires nothing; it prints or saves a JSON report for the operator to review.

- Nominates, without an LLM, memories that `retire_memory` would accept (both halves of an episode pair checked) and that show a signal: idle with few links, a passed target date, a replaced scalar value, a changed anchored file, or a recognised credential.
- A memory holding a credential is reported as `must_not_keep` and never sent to a model. Any preview, evidence text or reason that holds a credential is withheld whole, not partly redacted.
- Each other memory gets k samples (default 3) naming one category and citing evidence by handle; the model never sees uuids. A category needs 2/3 and must cite evidence; `irrelevant` needs every vote and is vetoed for decisions, preferences, incidents and PREFERENCE/IDENTITY memories. Anything else is `keep`.
- `--call-budget` never spends part of a memory's k; a chat quota exhaustion stops the run. `--nominate-only` makes no LLM call.

## 2026-11-25 - Resolve file-linked memory without guessing a project (#682)

- Skip ambiguous file references when writing links or adding file-linked recall candidates.
  Use indexed roots for absolute paths and cap new link pairs per enrichment pass.
- Parse full Git diff paths, including quoted names and root files. Use the same path resolver for file-context ranking.

## 2026-11-25 - An entity whose every source memory is retired is retired too

- `domain/recall_visibility.py`: `memory_retired_cypher` is the single definition of retired: the
  stored `memory_retired` marker, or, for an ordinary `:Entity`, at least one `:Episodic` mentions it
  and every one that does is retired. It is derived at read time, so restoring a source or a new
  memory mentioning the entity brings it back with no extra write. Views, flagged and
  retention-protected entities, and entities no episode mentions are never retired this way, so
  retiring sources still never hides a scalar View.
- `cypher.py` (ranked admission), `consolidation_queries.py` (decay, compression, TTL),
  `merge_eligibility.py` and `correlation_queries.py` (merge veto), `tool_event_repository.py`
  (stale anchors) and `flag_memory` read retired state only through the helper.
  `tests/test_memory_retired_reads.py` fails on any other raw read.
- `tests/test_memory_retire_live.py`: single-source and shared entities, a new mention un-hiding an
  entity, flagged and retention-protected entities staying visible, a scalar View staying visible,
  and decay, merge and flag refusing a derived-retired entity until a source is restored.

## 2026-11-25 - Keep corrupt projection work from blocking other targets (#403)

- Projection workers read only their own definition's dirty work. They quarantine corrupt generations while continuing to scan, and report unreadable work keys.
- Re-dirtying a quarantined target can restore its canonical target JSON and schedule a fresh generation.

## 2026-11-25 - Memories can be retired and restored; retired memories leave default recall but stay in history

- `mcp/tools/ingest/retire_memory.py`, `restore_memory.py` (operator tier): retiring is a visibility change
  only. It sets `memory_retired` (with `_at`, `_reason`, `_by`) on an `:Entity` or `:Episodic`, and on both
  halves of an episode pair; it never changes edges, typed assertions, scalar Views, counts or history.
  Restore clears it. Both are idempotent. Retire refuses Views, CANDIDATE memories, episodes still being
  processed, structural nodes, and flagged or retention-protected memories; `flag_memory` now refuses a
  retired memory, so a memory is never both flagged and retired.
- `domain/recall_visibility.py`: `default_recall_visibility_cypher(include_retired=False)`. Default recall,
  pins, listings, the source-memory lane, ranked admission (`_memory_admitted`), pending fallback, facts
  touching a retired memory and stale-anchor labels hide retired memories. `recall_history`,
  `recall_timeline` and the embedding backfill include them; history and timeline results carry
  `retired: true`. `tests/test_memory_retire_census.py` fails on any unclassified call site.
- `consolidation_queries.py`, `merge_eligibility.py`: decay, compression, TTL deletion and merging skip a
  retired memory (`MEMORY_RETIRED` veto). Operator erasure and delete still reach it.
- `tests/test_memory_retire_live.py`: round trip, refusals, every hidden and historical surface, the
  lifecycle freeze, erasure, and retiring a scalar View's sources through the tool.

## 2026-11-25 - Recall ranking strategies and live oracle inputs (#659, #579, #566)

- The cross-encoder rerank now runs as `CrossEncoderRerankOracle` (`services/rerank_oracle.py`)
  behind a new batch oracle contract (`BatchRetrievalOracle`); results carry the raw logit in
  `OracleResult.log_odds`. It runs once per recall, where the rerank ran before. Batch oracle
  timeouts/exceptions mark `failed=True` so `#571` coverage-gap reporting covers batch oracles too.
- New `MENHIR_RECALL_RANKING_STRATEGY` (and Recall Lab knob): `reranker_only` (default, unchanged
  behaviour), `oracle_only` (no rerank: rank floor + oracle residual blend) and `oracle_combined`
  (the oracle combiner orders the reranked head, with the logit as an uncapped `rerank` role;
  candidates past the rerank top N follow the head). Wardens gate every strategy. Without a rerank
  model every strategy runs as `oracle_only`.
- Combiner role weights (`oracle_weight_<role>`, Recall Lab only, default 1.0 = previous scores).
- A traced recall reports `trace.ranking`: per result the strategy, rerank logit, role logits,
  weights, contributions, combiner score and warden decision; Recall Lab shows them per row.
- A non-finite rerank logit now counts as unscored (the item takes the rank floor path).
- `infrastructure/memory_queries.py`, `domain/artifact_role.py`, `services/recall_support.py`,
  `services/recall_pipeline.py` (#579, #566): `fetch_candidate_provenance` projects tenant-scoped
  `:WorkArtifact` `ABOUT` lifecycle and type signals onto recallable `:Entity` candidates (marking
  `artifact_status="historical"` + `superseded_by` only when every linked WorkArtifact is
  `SUPERSEDED`, so `TemporalOracle`, `OracleAdmissionWarden`, and `memory_lifecycle_note` surface
  superseded plans across `recall_memories`, `recall_context_memories`, `build_context`, and REST).
  `_attach_frontier_metadata` now populates `files` and `anchors` from `anchor_paths` and
  `QueryContext.files` from `file_context`, activating `StructureOracle` and anchor-based
  `IntentOracle` role derivation.
- `api/routes_support.py`, `api/routes.py` (#566 CF-320): REST `RecallRequest` now accepts and
  forwards `file_context` and `file_context_project` to `backend.recall`.
- `domain/temporal.py`, `infrastructure/memory_queries.py`, `services/recall_support.py`,
  `services/retrieval_oracles.py` (#579 Items 2-3, #350-safe): `fetch_candidate_provenance`
  projects tenant-scoped `RELATES_TO` fact-edge temporal summaries (`fact_temporal`) dynamically
  onto recallable `:Entity` candidates via `derive_edge_temporal_projection`. Entities with mixed
  active and expired edges stay current (`#350` Cause 1); entities whose same-tenant fact edges
  are all belief-expired carry `all_facts_expired=True` (flagged `historical` under current intent
  and boosted under historical intent, never silently refused); active-edge world-validity bounds
  (`valid_at`/`invalid_at`) project only when every active edge carries them. `QueryContext.as_of_time`
  is now populated from `classify_temporal_intent(query).as_of` in both active and shadow frontier
  passes.

## 2026-11-25 - v0.3.17: separate off/propose/on switches for automatic merging and deletion (#978)

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.17. No dependency changes in this commit.
- Upgrade note: by default automatic merges become proposals and automatic deletion stops. Stop the old
  process before starting this version; 0.3.16 ignores the new switches.

## 2026-11-25 - Automatic merges and deletions each have an off switch (`MENHIR_AUTO_MERGE_MODE`, `MENHIR_AUTO_DELETE_MODE`)

- `config/settings_model.py`, `config/feature_flags.py`, `.env.example`: two modes, `off | propose | on`.
  `MENHIR_AUTO_MERGE_MODE` defaults to `propose` and `MENHIR_AUTO_DELETE_MODE` defaults to `off`, so
  an upgraded deployment no longer merges or deletes on its own until the owner sets `on`. An invalid
  or empty value stops startup; a setting that cannot be read later counts as `off`. The switches are
  read from the process environment: set them for every process and restart to change them.
- Deletion `on` has no LLM approval yet: expiry alone authorizes the delete.
- `services/auto_mutation_policy.py` (new): reads the mode at call time and fails closed. In
  `propose` the would-be action is recorded as a `merge_proposal` or `delete_proposal` row in
  `pending_actions` (uuids, numbers and a reason code only) and nothing is changed.
- `services/merge_coordinator.py`, `services/correlation_service.py`: merge is refused unless the mode is
  `on`, and re-checked inside the saga before the mutation. Replay of an interrupted merge that never
  reached the graph then closes it FAILED and releases the pair; one already applied still commits.
  The judge still runs, so contradictions are still queued; a confirmed duplicate is not.
- `services/delete_coordinator.py`, `services/lifecycle_decay.py`, `services/lifecycle_consolidation.py`,
  `infrastructure/episode_maintenance.py`: the TTL sweep, decay deletion and orphan-episode cleanup
  need delete mode `on`.
- Not affected: operator-requested erasure, `delete_entity`, candidate rejection, namespace delete,
  unmerge and rebuilds of derived data. A manual `recover_orphans` obeys the switch.
- `tests/test_auto_mutation_census.py` fails on any new ungated merge or delete path.
- Upgrade note: set `MENHIR_AUTO_MERGE_MODE=on` and `MENHIR_AUTO_DELETE_MODE=on` to keep the old behavior.

## 2026-11-24 - Remove dead dev scripts, unused recall imports, unreachable governance code, and deploy script duplication (#789, #792, #793, #794, #644, #660, #802, #803)

- #789: removed the dead doc-token benchmark script under `.agent/tools/` (whose scenario file and `.agent/user/` tree no longer exist) along with its `.agent/README.md` section, `user/` fallback paragraph, and `.agent/file-index.md` entry.
- #792: removed the superseded M2 functional audit probe under `.agent/audit/` (which printed unconditional `CONFIRMED` lines for fixed security findings).
- #793: removed the orphaned QuantState prototype script under `.agent/plans/backlog/` (whose companion plan is archived and fold logic is superseded by `domain/fold_algebra.py` and `domain/scalar_state_fold.py`).
- #794: updated `.agent/audit/` docs and prompt templates to document installing `cth.auditprobe` and running the `auditprobe` entry point with its supported `--type` values (`correctness`, `security`, `architecture`).
- #644: removed 19 unused imports from `services/recall_pipeline.py` while keeping the test-pinned `GRAPHITI_RRF_DUAL_METHOD_MAX` re-export.
- #660 (partial, zero-bench-impact slice): removed unreachable `services/memory_oracle_service.py`, `services/windowed_recall.py`, `WeightedOracleCombiner`, and unused `WardenLabel.UNCERTAIN`/`SUSPICIOUS_CHAIN`; documented `#566`/`#579`/`#659` on kept oracle/warden branches and corrected stale default-off comments in `recall_pipeline.py`, `config/settings_model.py`, and `recall_support.py`. Modules still imported by `archolith-bench` (`structure_temporal`, `exhaustion`/`ExhaustionWarden`, `BeliefScorer`) were intentionally kept.
- #802: removed the duplicate `remote_manifest_digest` call in `deploy/build_release_image.py`, validated `image_id`/`config_sha256` and hoisted `archive_config_for_manifest` before the evidence loop, reused `canonical_sha256`, and unified `EVIDENCE_SPECS`.
- #803: removed unused `ARCHIVE_SHA256`/`ARCHIVE_SIZE` computation and moved symlink checks (covering `$STATUS_DIR`, `${STATUS_DIR}/staging`, `$ARCHIVE_ROOT`, and `$RECEIPT_ROOT`) ahead of `mkdir -p` in `deploy/menhir-backup-local.sh`; collapsed the duplicated required-secret helpers (including OpenAI/Gemini provider branches) and replaced legacy `WORKSPACE_ROOT` with `MENHIR_STATE_DIR` in `deploy/Dockerfile`.
- Updated the release workflow test to allow a single pre-push registry lookup. Behavioral tests cover candidate verification and registry races.

## 2026-11-24 - A merge or unmerge no longer makes a memory easier to delete (#939, part 2)

- `infrastructure/correlation_queries.py`: a merge gives the survivor the higher live scope and clears its
  `ttl_expires`, after locking both nodes so a concurrent promotion is not overwritten. A restored node
  comes back without its old `ttl_expires`; the survivor's scope is not lowered by an unmerge.
- `domain/merge_eligibility.py`: only SESSION and PERSISTENT memories merge. CANDIDATE, missing and
  unknown scopes are refused (`UNMERGEABLE_SCOPE`).
- `infrastructure/consolidation_queries.py`, `infrastructure/memory_graph_adapter.py`,
  `services/delete_coordinator.py`: the TTL delete re-checks expiry in the delete statement.
- `infrastructure/graph_text_inventory.py`: registers the transient lock key.
- Not retroactive: survivors that already carry a `ttl_expires` keep it.

## 2026-11-24 - File events stay in their project; stale receipts are ordered by instant (#964, #965)

- `infrastructure/tool_event_repository.py`: an event from an indexed project no longer marks another
  project's files. An event from an unknown project marks files only when every match belongs to one
  project. Verification receipts are compared as instants and count no later than their server
  `created_at`; the receipt list is ordered by `created_at`. Files already marked are not cleared.
- `scripts/maintenance/report_stale_verifications.py`: same receipt rule.
- `docs/hook-center-tool-events.md`: describes both rules.

## 2026-11-24 - Conflict suppressions are no longer removed by age pruning (#959)

- `infrastructure/telemetry/lifecycle_store_stats.py`: `conflict_resolutions` is out of the retention
  tiers. Pruning it at 90 days re-opened conflict pairs that were already resolved and cut short a longer
  `conflict_cooldown_days`. Rows already pruned are not restored.
- `config/settings_model.py`: comment only.
- `docs/your-data.md`: conflict suppressions are not age-pruned and erasure does not reach them.

## 2026-11-24 - Release bump PRs run stdio-e2e

- `scripts/bump.py version --pr` opens the PR from `release/X.Y.Z` instead of `chore/release-X.Y.Z`.
  `tests.yml` runs `stdio-e2e` only on `release/*` pull requests, so the 0.3.13-0.3.15 bump PRs skipped it.
  `tests/test_bump.py` checks the branch against the prefix in `tests.yml`; the release runbook says so.

## 2026-11-24 - v0.3.15: request paths with control characters are refused (#944)

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.15. No dependency changes in this commit.

## 2026-11-24 - Request paths with control characters are refused (#944)

- `api/auth.py`: `BearerAuthMiddleware` answers 400 `invalid_path` to any HTTP or WebSocket request whose
  decoded path contains an ASCII control character (U+0000-U+001F, U+007F), in every auth mode. Route
  patterns end in `$`, which also matches before a trailing newline, so `/mcp-http%0A` was not recognised
  as protected by the auth gate but still reached the MCP route. The response does not echo the path.

## 2026-11-23 - v0.3.14: Agent Smith OAuth clients come from the client policy; conflict lifecycle and recall fixes

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.14. No dependency changes in this commit.
- Upgrade note (#761): Agent Smith OAuth identities (`/oauth/client-metadata/agent-smith.json?client=<key>`) are served only from client-policy entries with a `registration`; the built-in table is gone. A deployment that uses Agent Smith must add those registrations to its policy in the same upgrade.

## 2026-11-22 - A memory whose enrichment fails stays recallable; extraction and lab fixes (#662, #483, #265)

- #662: the source-memory lane (`search_episode_embeddings`) now returns FAILED episodes; only
  erase tombstones and episodes with a sealed erase marker are excluded. The embedding repair
  job lists READY and FAILED episodes (`settled_only`), an oversized episode is embedded before
  it is parked, and exhausted-lease parking writes no raw-capture copy. Legacy raw captures are
  hidden from ranked recall and from recent memories. Source-search readiness
  (`source_search_eligible`) uses the same predicate as recall, and a FAILED receipt no longer
  uses up a timeline-anchor slot. The FAILED warnings on `add_memory`, the operator warning and
  `get_memory_stats` now say the text is recallable but has no entities or facts.
- #483: a combined-extraction response that is not a JSON object raises
  `CombinedExtractionShapeError`, classified as an output-parse error for manual review, instead
  of a bare `TypeError`.
- #265: the extraction lab passes the edge expiry, invalidation and preserved-attribute hooks
  that ingest uses.

## 2026-11-22 - A scalar View from a not-yet-admitted turn is recallable (#311)

- `infrastructure/typed_assertion_write_repository.py`, `projection_coverage_repository.py`,
  `scalar_view_repository.py`: when a turn-anchored assertion's TurnEvidence has no admitting
  Episodic, its `episode_uuid` is the turn id instead of `''`. The folded View's receipt is then
  that turn, it gets a TurnEvidence `MENTIONS` edge, and recall's live-provenance check passes;
  before, the View had an empty receipt and stayed hidden. The turn is used only when it is
  usable View evidence (finalized, not quarantined): a turn captured before finalization existed
  keeps the empty receipt, because the write gate would refuse it and abort the entity's rebuild.
  A finalized admitting episode becomes the receipt; the write path resolves a non-finalized one
  back to its turn. `source_episode_uuid` still reports admitted episodes only.
- Live tests cover the turn-only View, finalized and non-finalized admitters, a View rebuilt
  after admission, and a legacy turn that must not abort the rebuild.

## 2026-11-22 - Retry a timed-out source-memory embedding (#409)

- Source-memory ingestion retries one embedding timeout before finishing enrichment. A
  subsequent failure leaves the receipt available for the source-embedding repair job.
- Regression tests cover a successful second attempt and a repeated timeout.
- The episode status response reports source-search readiness separately from graph
  enrichment (`source_search_status`: READY, PENDING, UNKNOWN or UNAVAILABLE). The stored
  vector is compared with the size the configured embedder produces, so an embedder smaller
  than 1024 dimensions reads READY; when that size is not known the status is UNKNOWN.
- A PENDING status carries `source_search_reason`, and the guidance names what changes it:
  `missing` (the repair job), `missing_in_flight` (the ingest step), `size_mismatch` or
  `model_mismatch` (a re-embed with `scripts/backfill_episode_embeddings.py`).

## 2026-11-22 - Conflicts needing attention appear as an operator warning, like FAILED saves

- `infrastructure/telemetry/operator_warnings_store.py`, `core/backend_runtime_admin_ops.py`,
  `mcp/formatters.py`, `mcp/tools/ops/acknowledge_warning.py`: a new `conflicts` operator warning.
  It is raised while any conflict group is confirmed and undecided, or has waited over 24 hours for
  LLM review. It shows on `add_memory`, `add_memory_and_track` and the session-start tools, and is
  listed in `get_memory_stats`. `acknowledge_warning(kind="conflicts")` silences it until a
  conflict is newly confirmed or newly stuck. Like `failed_episodes` it counts every silo and is
  hidden from namespace-pinned callers.
- `infrastructure/memory_queries.py`: `fetch_memory_overview` adds `unresolved_conflict_groups`,
  `stale_pending_conflict_groups` and `latest_conflict_attention_at`, read in the same overview
  call the FAILED warning already shares.
- `infrastructure/consolidation_queries.py`: members record `conflict_confirmed_at` when review
  confirms them or a PROMOTED pair routes them to `unresolved`, and `conflict_pending_since` when
  they enter review (including a requeue). Both are structural in `graph_text_inventory.py`.
  The conflict counts in the overview skip protected members, which no conflict tool can list or
  settle; pending age is measured from `conflict_pending_since`.
- `mcp/formatters.py`: the `add_memory` warning lines apply the caller's redaction on the client
  side, like the session-start surface.

## 2026-11-22 - Conflict lifecycle: pending conflicts are visible, review covers every member, enrichment queues conflicts (#651, #652, #654, #655)

- `domain/warden.py`, `domain/truth/labels.py`, `services/assertion_pipeline.py`: recall flags a
  `pending_llm_review` member as `possible_conflict` and an `auto-resolved` one as
  `unsettled_conflict`. Both are FLAG only, never refused (#651, #652). The 14-day auto-resolve job is
  kept; a confirmed contradiction it ages out stays visibly marked.
- `infrastructure/memory_queries.py`, `mcp/tools/ops/get_memory_stats.py`,
  `services/scheduler_tasks.py`: stats show the pending-conflict backlog and its oldest entry; the
  queue-health check warns when the oldest is over 24 hours old (#651).
- `infrastructure/consolidation_queries.py`: `set_conflict` no longer overwrites the status of
  members already in a group. A confirmed member stays `unresolved`, and members absorbed in a group
  merge keep their own status (#654).
- `services/lifecycle_conflicts.py`: LLM review compares each member in the reviewed status with the
  rest of its group, instead of members 0 and 1 standing in for the whole group. Confirmed members
  become `unresolved`; a member whose every pair is rejected leaves as `false_positive`, with those
  pairs suppressed, and a group left with one member dissolves. Pair verdicts are cached per run, and
  `limit` also caps LLM calls. New repository ops `set_conflict_member_status` and
  `remove_conflict_member` (compare-and-set; the removal write-locks the group with a transient
  `_conflict_group_lock` token) and `list_conflict_groups(include_all_members=True)` (#654).
- `services/enrichment_steps.py`, `services/lifecycle_consolidation.py`: conflict pairs found by
  correlation at enrichment are queued through the same path as consolidation
  (`record_conflict_pair`: cooldown, PROMOTED routing, `set_conflict`), one per node, instead of
  being counted and dropped (#655).
- The 14-day auto-resolve now skips a group that still holds a pending member; it goes through
  `auto_resolve_settled_conflict_group`, which re-checks under a group lock. Removal after review
  is refused if a member joined since the verdict. A node joining a group fresh gets a new
  `conflict_created_at`. Review drains the oldest groups first.

## 2026-11-22 - Startup requires every phase-one uniqueness constraint; L4 supersession refuses historical endpoints (#741, #742)

- `infrastructure/schema.py`, `infrastructure/memory_graph_adapter.py`, `core/bootstrap.py`,
  `core/runtime.py`: startup now requires all ten uniqueness constraints phase one creates, up from
  four: added `work_artifact_uuid_unique`, `artifact_source_uuid_unique`,
  `artifact_source_locator_unique`, `artifact_reconcile_cursor_repository_unique`,
  `metric_uuid_unique` and `turn_evidence_key_unique`. If one cannot be created, writer startup
  (and candidate-readonly startup) is refused, and the message counts the duplicated values that
  block each constraint. **Upgrade note:** an install whose graph holds duplicates for any of these
  refuses to start until they are repaired; installs that already have the constraints are
  unaffected.
- `infrastructure/artifact_repository.py`, `services/artifact_service.py`: L4
  `supersede_artifact` write-locks every node with either id, then refuses when any copy of either
  id is historical (no b->a after a->b, no overwrite of `superseded_by`). The service reports
  `refused` with a reason, separate from `not_found`, and treats a retry of an applied
  supersession as success. `graph_text_inventory.py`: the `_artifact_supersede_lock` token is
  structural.

## 2026-11-22 - Client tool allowlist on resource listings, named REST routes and the explorer (#657, #658)

- `api/mcp_remote.py`, `mcp/contracts.py`: `resources/list` and `resources/templates/list` show a
  restricted client only what it could read (governing tool, tier, pin). A query-auth caller is
  listed nothing, since every resource read refuses query auth. Resource reads keep their checks
  and messages; one helper, `tool_allowed_for_request`, now backs reads, listing and REST.
- `api/route_tools.py`, `api/routes.py`: each named `/api` route maps to the MCP tool it
  corresponds to. A client with a tool allowlist (`MENHIR_CLIENT_TOOLS` or a client policy) gets
  403 on a route whose tool it lacks, and on routes with no tool: the hook capture routes
  (turn-evidence, episode-admission, tool-events), phase3 run/status/reset and views. Health and
  ready stay open. An integration that sends a client name listed in `MENHIR_CLIENT_TOOLS` needs
  that list to include the tools behind the routes it calls (for example `build_context` for
  `/api/context`).
- `explorer/app.py`: the explorer refuses any client with a tool allowlist.

## 2026-11-22 - v0.3.13: Graphiti fork save fixes, breaker gaps closed, ranked source memories in build_context

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.13. No dependency changes in this commit.

## 2026-11-22 - Graphiti fork 0.31.2.post4: entity-edge save fixes (Archolith/graphiti #28-#30)

- `pyproject.toml`, `uv.lock`: `archolith-graphiti-core==0.31.2.post4`, fork commit `d94da8d7`. Pins, docs and release checks updated.

## 2026-11-22 - Phase 3 reports a billing refusal or open breaker as unavailable (#743)

- `POST /api/phase3/run` answers 503 (`phase 3 consolidation unavailable: <reason>`) when the
  pass stops on a billing refusal or an open breaker, instead of a 500 with a traceback. The
  namespace stays dirty, as before. Any other error is unchanged.
- The scheduler's job wrapper logs the same cases as one WARNING without a traceback and records
  the failure as `provider_unavailable` (retryable) rather than `scheduler_error`.
- Both use `provider_unavailable_reason` (circuit_breaker.py); `circuit_open_cause` moved there
  from graphiti_client.py, which keeps the old private name as an alias.

## 2026-11-22 - Breaker gaps after #638: sync clients, probe wait, reranker, degraded drill-downs (#639, #640, #641, #642)

- #639: the sync view embedder and the personal-memory sync chat take the Graphiti breaker for the
  same endpoint (`sync_client_breakers`; none when the base URLs differ). While it refuses, the
  embedder returns `None` and the chat raises `CircuitOpenError`, with no provider call. A billing
  refusal either one sees hard-opens that breaker: `report_quota_refusal_threadsafe` runs the
  hard-open on the breaker's loop under its lock, so a worker thread never writes breaker state.
- #640: `CircuitBreaker.call(wait_for_probe_s=...)` lets a call that arrives during a half-open
  probe wait for the probe's outcome (bounded) instead of failing at once. Every path that ends a
  probe, cancellation included, wakes the waiters. Only `create_batch` (ingest's concurrent
  batches) waits, up to the request timeout; recall and search embed through `create`, which
  still refuses at once so they fall back to keyword search.
- #641: Graphiti's cross-encoder is wrapped (`BreakerGuardedCrossEncoder`), so the `reranker`
  snapshot reports real calls. Menhir's searches use RRF today, so it stays closed in practice;
  snapshot keys are unchanged.
- #642: with the embed breaker open, `recall_history` returns no memories and a note ("semantic
  search off: ... ; recall_history needs embeddings ..."), and a timeline `query` returns the
  same note instead of raising. An ordinary embed error still raises. The source-memory and
  observation lanes log a breaker refusal at INFO without a traceback.

## 2026-11-21 - supersede_artifact refuses a terminal replacement (#678)

- `supersession_cypher` now also requires the replacing artifact to be non-terminal. Before, after
  A superseded B, B (SUPERSEDED) could supersede A and form a SUPERSEDES cycle; a DEFERRED artifact
  could also be named as a replacement.
- No cycle can form: every node in one is the old side of an earlier edge, so already SUPERSEDED,
  and no writer moves an artifact out of a terminal state. Online tests cover A->B then B->A, a
  three-node cycle, a DEFERRED replacement, a rejected `supersedes:` declaration, and B->A blocking
  on an uncommitted A->B that holds both locks, then refusing once it commits.
- A refusal caused by the replacement names it: reason `replacement_terminal`. Other refusals keep
  `type_mismatch_already_terminal_or_namespace_incompatible`.
- Chains must be recorded oldest first: once v3 supersedes v2, v2 can no longer supersede v1;
  supersede v1 with v3. Documented in `.agent/endpoints.md` and `artifact_authoring.md`.
- Not covered: an artifact can still be moved to DEFERRED after it replaced another (no cycle).

## 2026-11-21 - Sarcasm and unaffirmed third-party claims stay out of facts and scalar values (#283)

- Extraction (both self-endpoint instruction blocks in `graphiti_extraction_policy.py`): sarcasm and
  irony are not affirmative facts; store the meant sense or only the literal events. Negation,
  questions and hypotheticals were already covered by "Preserve negation".
- Typed scalars (`TYPED_SCALAR_SYSTEM_PROMPT`): emit only values the episode presents as true. No
  value from sarcasm, and none from another person's claim that the speaker does not affirm.
- Measured with `scripts/probe_nonveridical_extraction.py` (84 single-turn cases), 3 runs per arm on
  a 50-case subset, gpt-6-luna Flex. Fact leaks from sarcasm: 15 of 24 on main, 2 of 24 with the
  rules; no other category leaked on either arm. Missed true facts: 18 of 96 on main, 23 of 96 with
  the rules (mostly q-06 and rep-04). Scalars, one run: the sarcastic values and the contradicted
  third-party value are gone, and the sincere controls keep theirs.
- The prompts' examples are new, and `tests/test_nonveridical_extraction_guards.py` fails if any
  prompt quotes a 4-word run of the probe corpus.

## 2026-11-21 - Ranked source memories; build_context admits them one at a time (P7)

- Each `source_memories` entry carries a `rank` (1 = best match, by cosine; ties keep search
  order). The section stays oldest first on the wire and in the REST/MCP payloads; `rank` is
  additive and `None` where no ranking was computed (`recall_history`, older servers).
- `build_context` admits sources one at a time by rank within the budget left after the ranked
  items, skipping any that do not fit, instead of dropping the whole section when it does not fit.
  Admitted sources are shown oldest first. When every source fits, the output is byte-identical
  to before. Entries without a rank are admitted by cosine.
- Recall item ranking and the items' share of the `build_context` budget are unchanged.

## 2026-11-20 - Build ops on the backend client (P4a)

- `MemoryBackend`, `RuntimeProvider` and `BackendClient` gain `fetch_namespace_build_counts` and
  `list_failed_evidence_projections` (read tier), and `promote_namespace_scope` and
  `reset_namespace` (operator tier, recorded as destructive ops by the internal dispatch). Each
  takes a required `namespace` (blank raises ValueError), so the dispatch forces a pinned
  client's silo onto it.
- The Cypher lives in `infrastructure/build_report_queries.py`, fully parameterized. The count and
  failed-projection reads raise rather than return sentinels. `promote_namespace_scope` refuses
  the default namespace; `reset_namespace` is `POST /api/phase3/reset` as one call, with `force` passed to
  `delete_namespace`.

## 2026-11-20 - record_turn_evidence on the backend client (#717)

- `MemoryBackend`, `RuntimeProvider` and `BackendClient` gain `record_turn_evidence`, the same
  capture as `POST /api/turn-evidence` (same fields and defaults, idempotent on `turn_key` or
  `prompt_id`). A `BackendClient` caller can now record a turn and pass its `turn_id` to
  `queue_episode(turn_evidence_uuid=...)` without a separate REST call.
- The internal backend route dispatches it at agent tier, like the REST route, and forces a pinned
  client's namespace onto it. Recall and the REST route are unchanged.

## 2026-11-17 - Report truncated startup pins (#674)

- Bootstrap reads report the matching pin total and whether any pins were omitted. MCP
  returns up to 1,000 characters of original pin text and marks shortened items.
- `flag_memory` takes an optional `pin_priority` (0-100, MCP and REST). Startup pins are ordered
  by priority, then the workspace's own pins before general ones, then recency. Unflagging
  clears the priority. Unset pins rank 0, so existing order is unchanged until one is set.
- Each MCP pin carries `pin_scope` and `pin_priority`; `scope` and `type` keep their meaning.
- A workspace read reports `workspace_pin_count`, and `workspace_notice` when the key has no
  pins (often a mistyped key) or the count could not be taken (null, never zero).
- Connected MCP clients see the new `flag_memory` argument only after they reconnect.

## 2026-11-17 - Explicit recall limits can bypass the default rerank cap (#661)

- MCP and REST honor a supplied recall limit up to 50. Omitted limits keep their existing
  defaults, with a note when reranking cuts the result list to its configured cap.
- `recall_context_memories` treats a supplied `limit` the same way and returns the note as
  `relevant_note`. A client newer than its server retries a rejected explicit limit once
  without the flag and says the server may have capped the results.

## 2026-11-17 - Preserve the receipt when enrichment scheduling fails (#663)

- A saved memory keeps its episode ID and reports pending queue recovery. A companion evidence
  scheduling failure is logged separately from the memory's receipt.

## 2026-11-16 - One MCP error shape; no silent coercion; namespace checks and notes (#669, #670, #671)

- Every tool failure is a `CallToolResult` with `isError: true` and `structuredContent`
  `{"ok": false, "tool", "error": {"code", "message", "hint"?}}`. JSON tools put that envelope in
  the text; text tools put the message (refusals unprefixed, faults as `Error: ...`). Codes:
  `invalid_argument`, `not_found`, `outside_namespace`, `refused`, `conflict`, `not_indexed`,
  `disabled`, `write_failed`, `needs_decision`, `bootstrap_required`, `access_denied`,
  `unavailable`, `timeout`, `internal`. Tools raise `McpToolRefusal(message, code=, hint=)`
  instead of returning error strings or hand-built envelopes. Resources keep their shape (#669).
- A failed write says why: `Failed to store memory: <reason>` / `Failed to queue memory:
  <reason>` (`write_failed`). `IngestResult.error` carries the reason from every FAILED path.
- `add_todo` rejects an unknown priority and `list_todos` an unknown status, naming the valid set,
  instead of storing "normal" / listing "open". `list_todos` notes a clamped limit and
  `recall_history` echoes `limit_applied`. `recall_memories(limit<1)` is an error.
  `add_memory(type="TEMPORAL")` without `valid_at` is an error, not an ordinary memory.
  `query_structure` documents `documents` (#670).
- Every write that creates a graph group (`add_memory`, `add_memory_and_track`, `add_candidate`,
  `ingest_document`, `ingest_project`) checks the namespace at call time, after the client pin;
  surrounding whitespace is named. Empty `recall_memories`, `recall_context_memories`,
  `recall_history` and `recall_timeline` results under a namespace that holds no records carry
  a `namespace_note`, with the stored spelling a case or whitespace variant meant (never other
  namespaces for a pinned client). New backend op `get_namespace_status`.
  `list_namespace_memories` defaults to `""` like every other tool (#671).

## 2026-11-16 - Tests that import changed code are selected; rescans drop stale edges (#681, #680)

- Python imports are read with `ast`. Relative imports resolve; `from pkg import sub` links
  `pkg/sub.py` and the package `__init__.py` it executes; every name in `import a, b` is linked;
  a file `ast` cannot parse falls back to a line match that joins continued lines. Stacks are
  detected per directory (a `setup.py` or `requirements.txt` inside a package is not a project),
  so a monorepo with no root `pyproject.toml` gets import and call edges, and a sub-project's
  module names resolve only for importers inside it (#681).
- `blast_radius` / `affected_tests` select a test that imports the changed code directly, or
  through test helpers only, whatever its name; a `conftest.py` (now a test anywhere) selects
  its directory. Tests reached only through other source files stay in the transitive list.
  Duplicate-basename test links prefer the source the test imports, then the mirroring
  directory. `affected_tests` emits one shell-quoted command per stack root and runner
  (`pytest`, `npx vitest run`, `npx jest`, `go test`, `cargo test`, `./gradlew :sub:test` from
  the wrapper's directory, Maven); with no selection it suggests the changed files' own suite,
  and nothing for a language with no manifest. `test_commands` lists the commands (#681).
- A rescan deletes IMPORTS and TESTS edges between scanned files that the scan no longer
  derives, keyed by project identity; edges into files a capped scan dropped, and from files it
  could not read, are kept (#680).
- The per-function call cap counts distinct callees, not call sites.
- `blast_radius` walks reverse imports one hop per query instead of matching variable-length
  paths, which enumerated every path through import cycles: one call on menhir's own graph ran
  16+ minutes; the slowest is now about half a second.
- Scanner schema 12: every stored project is rewritten once on its next scan.

## 2026-11-15 - query_structure answers for the stored path and says what it cut (#679, #683)

- New `domain/structure_paths.py` maps caller spellings (`./a.py`, `src\a.py`, absolute paths
  under the project's recorded root, Git Bash `/c/...`) to the stored repo-relative form. The
  MCP tool and every `StructureGraphWriter` query (`blast_radius`, `affected_tests`, `imports`,
  `tests`, `symbols`, `files`, `context`) use it; the tool echoes each rewritten spelling. An
  absolute path outside the root is reported as not indexed. Before, `src\a.py` passed the
  coverage check but missed the traversal and printed "Affected tests: none found (project
  fully indexed)" (#679).
- `imports`, `tests` and `symbols` for an unknown file now answer "not indexed" (probed with the
  existing `context` query, so older backends need nothing new); an empty `files`/`symbols`
  prefix no longer claims "(project fully indexed)". `affected_tests` lists unindexed inputs
  even when other inputs found tests (#683).
- `blast_radius` reports when the 5-hop import limit cut the trace, when function callers
  (30) or related memories (10) were capped, and renders the open TODOs it already computed
  (#683). MCP clients see the new output text after they reconnect.

## 2026-11-15 - First run: `menhir up` stops without a model; the quick start says what it costs (#685-#688)

- `menhir up` exits 1 when the extraction or embedding row is a MISS instead of serving a server
  that cannot enrich anything; `--allow-degraded` serves anyway. `--check` and the end of
  `menhir setup` count those rows as blocking too (#688).
- README quick start: adding the operator key for the smoke test now also adds an agent key and
  warns that the keyless client gets 401 after the restart (#685). A new "What runs by default"
  section names the ~92 MB rerank download and the default-on anchored-time, scalar and counting
  LLM lanes, and Recall / Retrieval scoring describe the cross-encoder and its 7-result cap
  (#686). The keyless `/mcp-http` tool list is `core`+`curate`, not every tool.
- `.env.example` no longer says Tier 0 works as copied, drops the removed standalone explorer
  host/port, and labels the always-on retrieval lanes correctly; the Docker test stack uses
  `gpt-4o-mini` instead of `gpt-4.1-nano` (#687).

## 2026-11-14 - Hermes reads every namespace and writes only to its own

- `integrations/hermes/menhir/`: the `namespace` setting is replaced by `write_namespace` (default
  `hermes`, validated). Context and recall requests carry no namespace; approved writes always
  carry the write namespace, which also binds pending approvals and the idempotency key.
- The provider now matches Hermes v0.23.1's contract: the tool list no longer changes after
  `initialize()` (a write-enabled profile advertised `menhir_remember` with no route), the wizard's
  yes/no answers are accepted, and `timeout_seconds` is capped at 6 to stay under Hermes' 8-second
  prefetch join.
- Requests send `X-Menhir-Client-Name` from a new `client_name` setting; `menhir_status` reports
  the write namespace, client name and whether a token is configured.
- A refused approved write (HTTP 400/401/403/404/422), a 409 key conflict and a `failed` receipt
  each get their own notice instead of "resend to retry" or "accepted". The idempotency key now
  covers the session, so the same fact approved in two sessions cannot collide.
- `menhir_recall` now returns Menhir's `source_memories` section (raw stored statements) next to
  the ranked results. Menhir ranks a session-scope memory only for the session that wrote it, so
  without this a recent write was invisible from any later Hermes conversation. Found by running
  the provider against a live Menhir 0.3.11.

## 2026-11-13 - Hermes memory writes require a user confirmation turn

- `integrations/hermes/menhir/approval.py` and provider: `menhir_remember` now creates a
  profile-local, expiring proposal; a separate user-authored approval turn must match its random
  ID, original session and optional author ID before the adapter can call `/api/memory`.
  Rejections, bot turns and unknown or expired approvals cannot write; failed approved writes
  preserve the proposal for retry. Automatic turn and transcript syncing remain off.
- `integrations/hermes/menhir/privacy.py` and provider: credential-like content is skipped on
  automatic recall and refused on explicit tools. `menhir_status` checks `/api/ready` without
  revealing credentials; per-session context has a 45-second cache and a 30-second outage breaker.
- `tests/test_hermes_memory_provider.py` and `tests/test_hermes_memory_provider_http.py` exercise
  approval decisions, expiry, namespace/author isolation, retries and real loopback HTTP requests.
- `integrations/hermes/menhir/README.md`, `docs/post-install.md`, `docs/roadmap/` and
  `.agent/architecture.md` describe the two-step write and remaining live validation.

## 2026-11-13 - Hermes Agent can use Menhir as a memory provider

- `integrations/hermes/menhir/`: new standalone Hermes `MemoryProvider` with per-profile connection
  settings, scoped bearer token, bounded automatic context recall, `menhir_recall` and a disabled-by-
  default `menhir_remember` tool. No transcripts, tool outputs or session-end hooks are mirrored.
- `tests/test_hermes_memory_provider.py`: offline registration, safety, config isolation, request,
  read/write, idempotency, failure and no-sync contract tests.
- `docs/post-install.md`, `.agent/architecture.md` and `docs/roadmap/`: install guide and
  implementation boundary. Hermes must reload its provider after setup/config changes.

## 2026-11-15 - v0.3.12: resources follow the client allowlist and pin, billing breakers recover on their own

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.12. No dependency changes in this commit.

## 2026-11-14 - Billing refusals: the embed breaker guards every embed, recovers on its own, and is reported

- Graphiti now gets an embedder that runs every `create`/`create_batch` through the embed
  breaker (#630). Fused search, the cosine lane and ingest's entity embeddings stopped while it
  is open; search drops to BM25-only without logging the query or a traceback, including on the
  call that trips the breaker. Vectors already in the embedding cache are served before the
  breaker, so a cache hit is neither refused nor counted as a probe.
- While the embed breaker refuses, `add_episode` refuses before Graphiti's LLM extraction runs,
  so a requeued episode no longer pays for extraction on every attempt. The worker requeues it
  for the breaker's remaining cooldown.
- Each breaker tags the errors it raises. An outer breaker ignores another breaker's errors, so
  an embedder billing refusal inside `add_episode` opens the embed breaker, not the LLM one
  (#493). Only explicit `__cause__` chains count; a probe that hits another breaker's error
  restarts the normal cooldown. A billing refusal that lands while a probe runs keeps the
  billing hold and the probe slot.
- A billing hard-open probes after 5 minutes instead of an hour. A successful probe closes it;
  a probe that fails for another reason ends the billing hold and uses the normal cooldown
  (#492: no operator reset tool; recovery after a top-up takes up to 5 minutes).
- Recall's note says why semantic search is off, for example `semantic search off: embedding
  provider refused for billing (next probe in 4m); results are keyword-only` (#632).
- `/readyz` gives a token holder a `provider` block: `degraded` codes, the quota and auth
  summaries, and the breakers hard-open for billing (#631). `status` and the status code do not
  change; every deploy readiness check requires `status == "ready"`.

## 2026-11-14 - SESSION scope is a relevance scope, not access control

- Reverts the SESSION-row filter that #635 added to `memory://recent`, `scope`, `type` and
  `node`. It covered only those four resources: the context loaders, recall history and
  timeline, and the internal dispatch's memory reads return SESSION rows from any session. The
  session id is caller-chosen under static-key and loopback auth. It also hid a stdio client's
  own unconsolidated rows after a restart, because each process gets a new session id.
  `docs/your-data.md` now says SESSION is a relevance scope and that namespaces separate
  clients. The internal-dispatch restrictions from #635 stay.
- The internal dispatch counts a call to a deprecated operation as admitted only after the
  client restriction passes; a refused call is counted as refused. The admitted count gates
  removing `write_project_structure`.

## 2026-11-14 - SESSION rows stay with their session in resources; the internal dispatch refuses what it cannot scope

- `memory://recent`, `memory://scope/{scope}` and `memory://type/{type}` drop SESSION-scoped
  rows from other sessions, and `memory://node/{uuid}` reads one as not found. This is the
  rule recall applies. A caller with no session id sees no SESSION rows. The listings filter
  after the 10-row fetch, so they can return fewer than 10.
- `/api/internal/backend/{operation}`:
  - Refuses every operation to a client with a tool allowlist (client policy or
    `MENHIR_CLIENT_TOOLS`): it names backend operations, not tools, so it cannot apply one.
  - For a pinned client, keeps every operation that takes `namespace` (the pin is forced, as
    before) and the deployment-wide stats `get_memory_stats` shows. It refuses the rest, which
    address objects by uuid or read every silo; the tools that wrap them check ownership in
    the tool, which a direct call skipped.
  - Behaviour change: a pinned or allowlisted client running the stdio server against a
    remote backend loses those operations and should connect over MCP instead. Production
    does not mount this route.

## 2026-11-14 - MCP resources follow the client's tool allowlist and namespace pin

- Each MCP resource now names a governing tool, and a client may read it only if the client
  policy (or `MENHIR_CLIENT_TOOLS` without one) allows that tool. Resources also check client
  identity first, as tools do. `memory://recent`, `scope`, `search` and `type` follow
  `recall_memories`; `memory://node/{uuid}`, whose detail row carries processing state and
  session and user ids, follows `get_enrichment_status`; `system/metadata` and
  `system/dependency-health` follow `get_memory_stats` and now need operator tier, since they
  return infrastructure endpoints no tool returns; `system/lifecycle-trace` follows
  `get_episode_trace`; `system/processing-queue` follows `list_enrichment_queue`. Behaviour
  change: a client restricted to the `core` profile (including the keyless loopback default),
  or to a short `MENHIR_CLIENT_TOOLS` list, can no longer read `memory://node` or the
  `system/*` resources.
- A client pinned to a namespace is refused `system/lifecycle-trace` and
  `system/processing-queue`, which have no per-namespace filter, and gets `system/metadata`'s
  graph counts for its own namespace only. The lifecycle trace withholds tracebacks below
  operator tier, as `get_episode_trace` does.
- A production client policy that sets a non-empty `namespace` on a client now refuses to load.
  Nothing enforced that field; pinning is `MENHIR_CLIENT_NAMESPACES`.

## 2026-11-14 - Release gate: preflight in seconds, and `--tag` reuses a fresh check run (#606, #607)

- #606: `scripts/release.py` now runs `preflight` first. It checks only what the selected checks need: ruff for lint; an absolute `MENHIR_TEST_BEACON_PYTHON` that imports Beacon for offline and online (the online lane runs the Beacon E2E test); a reachable test Neo4j (3 s connect timeout) for online; `gh auth` for ci, image and `--tag`. It reports every problem at once with the command that fixes it, and the Beacon pin is read from `tests.yml`. A workstation missing them is refused in seconds, instead of after a 7-minute offline lane. Preflight checks that Beacon imports, not that it is at the pinned commit.
- #607: a full passing check-only run writes `.release-gate/<tag>.json`. `--tag` on the same tag, HEAD, interpreter, Beacon interpreter and test Neo4j URI, within two hours of the check run's start, reuses that receipt's offline and online results and reruns every other check, including tree, branch, ci and image. Any run that executes either slow lane deletes the receipt first, so a later failure is never covered by an earlier pass. No receipt is written if HEAD or the tree changed during the run. `--fresh` ignores the receipt, and a release deletes it. The tag now names the checked commit explicitly, instead of whatever HEAD is when it is created. `docs/runbooks/release.md` describes both.
- Tests: `tests/test_release_gate_preflight_receipt.py`.

## 2026-11-13 - v0.3.11: candidate review over MCP, tool catalog 4

- Ships every entry below back to v0.3.10. Deploy-relevant:
  - Tool catalog 4 (`list_candidates`, `review_candidate`, #431). A v3 policy pinned to catalog 3 withholds them until it is re-pinned. A v1 or v2 policy refuses to start until `scripts/update_client_policy.py` adds the two decisions.
  - Startup applies the evidence-lifecycle uniqueness constraints (#603). Duplicate fences are merged. A duplicate intent, tombstone or repair key refuses writer startup.
  - A keyless loopback agent gets core and curate, without `add_candidate` and `review_candidate` (#439). The explorer is off by default. Loopback servers refuse a non-loopback Host.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.11. No dependency changes in this commit.

## 2026-11-13 - Candidates can be reviewed over MCP: list_candidates and review_candidate (#431)

- #431: `add_candidate` staged claims that nothing on a production surface could list, approve
  or reject; only the explorer could, and production does not serve it. Two tools close that:
  - `list_candidates` (readonly, `curate`): candidates awaiting review, newest first, with
    their silo, evidence, content excerpt and notes, under a line marking the text untrusted.
  - `review_candidate(uuid, decision)` (operator, `curate`): `approve` or `reject`.
- A scoped caller cannot approve or reject another silo's candidate. The silo is checked in the
  write statement itself, and the candidate fetch, promote, reject and approve backend
  operations now declare `namespace`, so the internal dispatch forces a pinned client's silo
  onto them as it does for `list_candidates`. A candidate that exists in another silo is
  refused by name; a missing one reads as not found.
- Approval now embeds the candidate's name and writes `name_embedding`, the property vector
  recall reads, with the scope flip. Candidates are created without one. The embed is
  best-effort and bounded at 10 s, and the reply says when it failed. Tests cover the write,
  not a recall that returns the approved memory. A candidate with no summary gets its content
  as one. The reply says when the contradiction check merged the new memory into a
  near-duplicate, and a retry after a timed-out approval says it was already approved.
- Approve and reject lock the candidate before re-reading its scope. Without that, a reject
  queued behind an approve deleted the memory the approve had just made `PERSISTENT`.
- Tool catalog 4. A v3 client policy pinned to an older catalog withholds both tools until
  it is re-pinned (`scripts/update_client_policy.py --profile-catalog 4`). A v1 or v2 policy
  lists every tool, so it refuses at startup until the same script adds the two decisions
  (operators allowed, agent and readonly clients denied). `review_inbox` now points at these
  tools.
- The keyless local default leaves out `add_candidate` and `review_candidate`: approval turns
  unreviewed emitter text into recallable memory, and with both tools the agent that stages a
  claim could approve it itself. `MENHIR_LOOPBACK_PROFILE=operator` restores both; whether the
  default should include either is undecided.

## 2026-11-13 - A keyless local agent gets the core and curate tools, not every tool (#439, #431, #430)

- #439: with no keys configured, an agent connecting to a local install got the operator tier
  and every registered tool, including the scheduler, lease, orphan-recovery, client and
  namespace administration tools. Now a keyless agent gets the `core` and `curate` profiles.
  This applies to both ways an agent connects:
  - The stdio bridge, when it has no backend key, removes every other tool before it starts,
    so `search_tools` can't find them and `call_tool` can't reach them. It also binds the
    allowlist, so the tool gate refuses them too.
  - The backend's `/mcp` and `/mcp-http`, in auth mode none, bind the same allowlist, which
    filters `tools/list` and refuses calls.
- `MENHIR_LOOPBACK_PROFILE=operator` restores every tool. Any other value except `default`
  refuses to start. `/api/*` keeps the operator tier, so the CLI, hooks and explorer are
  unchanged. A keyed caller, and any request #560's guard refuses (a non-loopback Host, or a
  proxy forwarding header), is unaffected. This decides what an agent is offered; it is not a
  boundary against local processes, which can already read the state directory (CT-002).
- #431: the default leaves out `add_candidate`, because nothing on a production surface can
  list, approve or reject what it stages.
- #430: `recall_history`, `recall_timeline` and `get_scalar_view_items` are in `core`, so a
  keyless agent keeps them. `.agent/tasks-mcp.md` now says that a policy client gets them only
  by selecting `core`.
- The E2E harness sets `MENHIR_LOOPBACK_PROFILE=operator` for its lanes. E2E-1 runs the
  default and checks the fresh-install tool list.

## 2026-11-13 - An admission audit can't re-store an erased turn id; each verdict is its own record (#623, #622)

- #623: an admission audit lives in its own namespace, while the turn it names lives in the
  user's, and the turn's erasure locks only the user namespace's fence. An audit written just
  after the erasure committed could store the erased id again, and nothing retired it. The audit
  write now locks the turn's fence and its own fence, in sorted key order, and stores the id only
  if the turn is still live under a fence it holds. Otherwise it keeps the record without the id.
  So an audit either commits before the erasure, which then retires it and strips the id, or
  after it, without the id. This covers all three erasure paths: `purge_namespace`,
  `delete_memory_with_scalar_cascade` and `delete_namespace_with_scalar_cascade`. The fence-key
  rule is now `silo_key_cypher` in `domain/namespace.py`, also used by
  `erase_target_namespace_keys`. An audit that has to wait behind a long erasure is bounded by the
  30 s statement timeout; a timeout is not retried and is logged at WARNING, as before.
- #622: identical denials, most often "no turn_evidence_uuid provided", shared one signature, so
  repeats only refreshed a single node. Each `record_admission_audit` call now has a
  `verdict_id` (stored as `admission_verdict_id`), which is the signature, so every verdict is
  its own record. Retries of one call reuse the id. The signature no longer hashes the turn id.
  Repeated denials now add one node each.

## 2026-11-13 - The release image builds on ubuntu-26.04; a dry run gates every tag (#615, #613, #614)

- #615: on Docker 29's containerd image store, `docker image inspect` gives the manifest digest
  as the image ID, while Syft and Grype report the config digest, so the SBOM check refused every
  build on ubuntu-26.04. A report is now also accepted when it names the config of the manifest
  whose digest is the candidate's image ID, read from the sealed archive with the manifest's
  hash checked. A report naming any other image is still refused, and the refusal now names the
  expected ID, the candidate config and what the report named. Docker v2 manifests in the
  archive index are now read, not only OCI ones. A failed build logs `docker version` and the
  storage driver.
- `release-image.yml` takes a `runner` input (ubuntu-24.04 by default, ubuntu-26.04 allowed;
  any other value fails the first step) and, with `push` false, a `verify` job that reloads the
  sealed archive on a fresh runner and runs publish's pre-login check without logging in.
- #613: `release-image-dryrun.yml` runs that build and verify on both runners nightly, on PRs
  touching `deploy/`, the release workflows, `pyproject.toml` or `uv.lock`, and by hand. It never
  pushes or attests.
- #614: `scripts/release.py` has a tenth check, `image`: the newest scheduled or dispatched dry
  run on HEAD's SHA must be green with build and verify passed on both runners. With no run it
  prints the `gh workflow run` command and refuses; while one runs it waits. No flag skips it.

## 2026-11-13 - Concurrent admission denials no longer drop audit records; Windows flakes fixed (#604, #605)

- Since #600, intake runs in worker threads, so two admission denials for one subject could race
  on the shared audit view's compare-and-set, and the loser's record was dropped with a DEBUG
  log. A lost compare-and-set now raises `ViewWriteConflict` (still a `ValueError`). That covers
  the create path, the unchanged-signature refresh of a View with no contributors, and any
  zero-row write that declares no contributors, even when the diagnosis read fails. The
  provenance-refresh paths still raise a plain `ValueError`.
- The admission-audit writer retries a conflict with jittered backoff, up to 50 attempts or 10
  s. Before each retry it re-checks the denial's turn: an erasure of that turn retires audit
  views naming it and strips the id, so a retry writes the record without the erased id. Intake
  and the temporal path log a write that still fails at WARNING (session id or namespace, and
  the reason; not the user id). On a test Neo4j, four concurrent denials lost three records
  with no retry, and eight lost one in 1 of 5 runs with 5 attempts and no backoff; with this
  change all were kept. Unchanged: denials with identical fields (the same reason and turn id,
  or no turn id) still share one record, as they did when written one at a time.
- #605: none of the flakes is a product race. Sidecar compaction correctly skips an op committed
  in the same ~15.6 ms clock tick it starts in (Python 3.12 on Windows); the test now waits for
  the clock to pass the commit, and a new test pins the tie. The telemetry ordering test saw
  writes in order but a read that gave up its 5 s drain on a loaded runner, the documented
  stale-read fallback from #527; the test now allows 60 s. The erasure drain tests wait for the
  released writer before replaying. The redirect test's server reads the request body before
  answering (likely cause: Windows resets a socket closed with unread input). The lane-overlap
  test checks that each lane sees the other start, instead of a wall-clock budget.

## 2026-11-13 - The erasure fence has one node per namespace (#603, #602)

- The uniqueness constraint on `EvidenceNamespaceFence.namespace_key` was defined but never
  applied, so two first writers in a new namespace could each create a fence and lock different
  nodes: an erase seal and a publish could both proceed. On a test Neo4j, six concurrent first
  writers split the fence in 10 of 10 trials without the constraint.
- Startup now brings the four evidence-lifecycle constraints (fence, publication intent,
  tombstone, projection repair) online on every start, existing installs included, and refuses
  writers if they cannot come online. Duplicate fences are merged first: the survivor keeps the
  highest `erasure_epoch` and `generation` and every in-flight erase op, and the other copies are
  relabelled `EvidenceNamespaceFenceDuplicate` rather than deleted. Duplicate intent, tombstone or
  repair keys stop startup for operator review.
- Every sync statement that writes a fence now runs the on-event-loop guard in the Neo4j wrapper,
  so a writer can no longer miss it. The census test derives fence writers from the Cypher and
  follows them transitively instead of using a hand-written list, and publication-intent `begin`
  and `finalize_remote_outcome` now run off the loop.

## 2026-11-13 - The scalar gate keeps agreement when one sample reads a span twice (#564)

- With aligned spans, a group of overlapping claims where one sample appears twice is now split
  by claim kind, `(value_kind, unit)`, before it is given up. One sample reading
  "pre-approved for $350,000" as both a status and an amount no longer voids the other samples'
  agreement on the amount: 2/3 agreement commits instead of becoming three 1/3 vetoes.
- A kind that one sample still reads twice stays ungrouped, as before. The counting lane keeps
  its split by attribute.

## 2026-11-13 - Recall rerank uses ~90 MB less memory per process

- ONNX Runtime's Python wrapper kept its own copy of the model bytes (~90 MB) for the life of
  the session. The only reader of that copy is its silent CUDA-to-CPU fallback. The reranker now
  turns that fallback off and drops the copy. `MENHIR_RECALL_RERANK_DEVICE=cuda` already promised
  no CPU fallback, and now a CUDA failure keeps the floor for that call.
- Resident memory after scoring went from 282 MB to 194 MB per process (Windows, pinned MiniLM).
  This matters because every agent session's MCP process loads the model. Scoring speed is
  unchanged.
- The CPU memory arena stays on: turning it off saved only ~20 MB and made scoring ~20% slower.

## 2026-11-13 - Explorer is off by default

- `MENHIR_EXPLORER_ENABLED` now defaults to `false`, so `/explorer` is not mounted unless an
  operator turns it on. On a loopback bind the explorer answers without a credential, so leaving it
  on by default put an unauthenticated read and candidate-approval surface on every local install
  (config review M5 F1). Set `MENHIR_EXPLORER_ENABLED=true` to keep using it.

## 2026-11-13 - Loopback servers refuse requests addressed to other hosts (DNS rebinding)

- A web page whose hostname re-resolves to 127.0.0.1 could reach a loopback-bound server from
  the user's browser. It looked like a direct local caller: loopback peer, no forwarding header.
  That reached three credential-free grants: the explorer, the no-auth mode's operator tier on
  `/api` and `/mcp`, and the first-token bootstrap.
- All three now also require the `Host` header to be `localhost`, a loopback IP, or absent.
  Other requests fall through to normal authentication, or get a 401 in no-auth mode.
- Reverse-proxied and token-authenticated requests are unchanged. A local client that addresses
  the server by another name (for example the machine's hostname) needs a credential.

## 2026-11-12 - Saga journal tells the truth: failed merges close, stale writers are fenced, operators can resolve (#427, #404, #406)

- A saga write the server itself rolled back (`ClientError`, `TransientError`) now closes its row
  `FAILED` once a graph re-read shows the op's before-state, releasing the pair fence and no longer
  blocking a `live` boot. A dropped connection stays `PREPARED`: the write may have landed (#427).
  Erasure is excluded: it has no before-state proof.
- Every claim gets its own token (`<process token>-<32hex>`), and every journal mark requires it, so
  a stalled writer can no longer commit or fail a row that was taken over and re-claimed by its own
  process (#404 F-3, #406). New `graph_operation_claims` table and `commit_graph_work` column.
- A writer whose commit is refused after it mutated the graph re-fences the participants and moves
  the row to `NEEDS_REVIEW` when two owners may have applied it, or reports success when exactly one
  application is proven (#404). A replay refused mid-transition is `STALE` and blocks a live boot.
- `clear_needs_review` refuses `PREPARED` and stamps `operator:<name>`; attestation is bound to the
  owner token the operator inspected (#406).
- New `menhir saga list|show|attest|resolve|clear-review` operator commands; see
  `.agent/workflows/operations_runbook.md` for when attestation is true.
- Upgrade every process that shares a journal (server, workers, CLI) together. An older binary
  still makes tokenless marks, reports a stale replay as `LIVE_OWNER`, and can re-open a row to
  `PREPARED` without an owner, so the guarantees above hold only once no older process remains.

## 2026-11-12 - README: erasure known limitation matches what erasure now does

- `README.md` still said erasure leaves extracted entities and facts behind (#423) and that
  `default` cannot be cleared. The bullet now describes provenance-based cleanup and the two
  remaining gaps (unknown provenance, unverified re-derived paraphrases), and points to
  `list_namespace_memories` / `delete_memories` for `default` (#476). Wording follows
  `docs/your-data.md`.

## 2026-11-12 - v0.3.10: 0.3.9 with a release image (release workflows pinned to ubuntu-24.04)

- Ships everything in v0.3.9 (#476 delete by id, the erase fence, the fence-lock hang fixes). v0.3.9
  reached PyPI but has no release image, because its image build failed on ubuntu-26.04 runners.
  Deploy 0.3.10, not 0.3.9.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.10. No dependency changes in this commit.

## 2026-11-12 - Release workflows pinned to ubuntu-24.04

- `publish-pypi.yml`, `release-image.yml`: every job runs on `ubuntu-24.04`, not `ubuntu-latest`.
  `ubuntu-latest` moved to ubuntu-26.04, where the release image's Syft SBOM no longer matches the
  candidate image ID, so the v0.3.9 image build failed after PyPI had published. v0.3.9 has no
  release image; v0.3.10 ships the same code with one. Follow-ups: image dry-run before tagging
  and the image-ID check on newer runners.

## 2026-11-12 - v0.3.9: Delete default-namespace memories by id (#476); erasure fences in-flight enrichment; fence-lock hang fixes

- `delete_memories` (operator) erases up to 100 memory, TurnEvidence or typed-assertion ids per
  call through the same ownership guard and erase path as `delete_memory`. It previews by default,
  refuses the whole call on an invalid id or more than 100, keeps going past a failing id, and
  reports ids it had no time for as `not_run` after 90 s (#476).
- `list_namespace_memories` (operator, read-only) pages a namespace's erasable ids, keyset on id.
  `default` covers every stored spelling of it; Graphiti twins, structure rows, evidence
  projections, erased records, entities and artifacts are never listed (#476).
- `delete_namespace` still refuses `default` (including `' default '`) and points to the two tools.
  `delete_memory(id, namespace='default')` no longer refuses a memory stored with `namespace=''`.
- Tool catalog version 3. A v1/v2 client policy must decide both tools or startup fails; a v3
  policy pinned below 3 withholds them. `scripts/update_client_policy.py` updates a policy and
  prints its new digest.
- The erase fence (seal, erasure markers, publish fence on Graphiti fork 0.31.2.post3) from the
  2026-11-10 to 2026-11-12 entries below ships in this release.
- The fence-lock event-loop fixes (stdio E2E hang, shutdown hang #601) from the entry below ship in
  this release.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.9. No dependency changes in this commit.

## 2026-11-12 - Fence-lock writes no longer wait on the event loop (stdio E2E hang)

- The publish fence holds a namespace's `EvidenceNamespaceFence` inside Graphiti's async publish
  transaction, which only the event loop can commit. Sync writes that take the same lock ran on the
  loop, so a same-namespace publish could freeze the backend for good: an admitted `add_memory`
  (its evidence projection) hung the release PR #599 stdio E2E.
- `queue_episode_for_enrichment` now does all of its graph writes in one `asyncio.to_thread` hop;
  enqueueing stays on the loop. `stamp_and_finalize`'s fenced writes (stamp, retention, self-tier
  link) and the preflight raw capture also run on a worker thread.
- Every sync fence-lock writer logs `FENCE_LOCK_ON_EVENT_LOOP` (ERROR, with stack) if it runs on an
  event-loop thread, and an AST census test refuses an async function that calls one directly.
- `IngestService.shutdown` cancels the workers first and then releases their leases on a worker
  thread. The release writes the in-flight episode, which an open publish locks, so releasing on
  the loop first could hang a graceful stop during enrichment (#601).

## 2026-11-12 - Graphiti fork 0.31.2.post3: publish fence inside the add_episode publish transaction

- `pyproject.toml`, `uv.lock`: `archolith-graphiti-core==0.31.2.post3`, fork commit `420bebec`. Pins, docs and release checks updated.

## 2026-11-11 - Erasure rebuild, fence foundation: an erase fences in-flight enrichment

- An erase now seals before it deletes. One transaction locks the memory's namespace, records a
  permanent `ErasureMarker` for every id it will remove, and moves a per-namespace erasure epoch.
  It then reads the closure under that lock: the queue node, its twins (linked, reserved or
  back-linked), its turns and their projections. The seal is released after the delete whatever
  the outcome, and an orphaned seal is released on replay.
- Every claim reserves the uuid of the episode it will publish, and the publish links the queue
  node to it inside Graphiti's own save transaction (needs the fork's `publish_fence` hook,
  `archolith-graphiti-core` 0.31.2.post3, not yet released or pinned). A publish whose claim was
  reaped, whose memory was erased, or whose namespace saw an erase after it entered the ingest
  gate is rolled back and requeued without burning an attempt.
- Every queue-node write, the claim, the reaper and the retry scans skip a marked node. Projection
  and self-entity creation refuse while a namespace is erasing and stamp `created_epoch`; a
  typed assertion for an erased episode is not written.
- A claim that finds its queue node already linked finishes from the link instead of publishing
  again. The by-name reconcile, which could adopt another namespace's episode, is gone.
- Only the process holding the scheduler lease runs enrichment workers.
- An erase that meets an in-flight claim from a process without the fence replies
  `erased_incomplete` with `incomplete_reasons: ["unfenced_inflight"]`; every `erased_incomplete`
  reply now lists its reasons.

## 2026-11-10 - Erasure rebuild, first steps: strict targets, scoped merge-audit scrub, sidecar physical erasure

- `delete_memory` accepts only a canonical uuid. Anything else is refused as `invalid_target`
  before any lookup or purge, so a short id like `"e"` can no longer reach the sidecar purge.
- The merge-audit scrub runs inside the caller's namespace and matches exact uuid values in each
  entry's JSON instead of substrings. An entry that names the target but cannot be parsed now
  makes the erase report `erased_incomplete`.
- Every sidecar connection runs with `secure_delete`. An erased subject goes on a permanent
  denylist, and triggers drop later content writes for it, so a late failure or usage row cannot
  bring erased text back. The journal tables are never triggered.
- The purge reads subjects by subquery, so a namespace erase with tens of thousands of members
  no longer fails with "too many SQL variables".
- A new hourly `sidecar_compaction` job runs VACUUM and a TRUNCATE checkpoint, then stamps
  `sidecar_compacted_at` on the erasures it covered. Deleted text is gone from the database
  files only after it runs.
- New counterexample tests for the full rebuild (plan v2) are in place as strict expected
  failures and turn green as each later step lands.

## 2026-11-09 - Erasure removes what a memory derived (#423, #475, #476)

- Erasing a memory now also deletes the facts and entities derived only from it. Shared ones keep
  their other sources: the erased episode is stripped, the item's text (fact, summary, content)
  is blanked at erase time, and it is flagged `rederive_pending`. Recall shows a flagged entity
  by name only and withholds a flagged fact. A new `derived_rederive` job (every 15 min) rebuilds
  each item from its remaining sources, judging a fact by subject, relation and object, or deletes
  a fact they no longer support. With no LLM it skips and the item stays blank. Items with no
  recorded provenance are left alone and the erase reports `erased_incomplete` (#423).
- Entities an erasure may delete are fenced at PREPARE, so a merge holding one fails the erase
  instead of racing it. Replay deletes only the erased nodes and re-checks sharing first.
- Merge-audit entries holding erased content are tombstoned and the survivor is marked
  `merge_irreversible`; unmerge reports `snapshot_erased` (#423).
- Journal snapshots (`graph_operations.before_snapshot_json`, `last_error`) that hold an erased
  node are purged once the operation is terminal. A new `graph_operation_subjects` index, backfilled
  on start, finds them. Terminal ENTITY_DELETE and SESSION_TTL_DELETE snapshots are pruned after
  the diagnostic window. Erasure connections use SQLite `secure_delete` and truncate the WAL (#475).
- An erase that lands while enrichment is running no longer leaves the Graphiti twin and its
  derivatives behind: the worker links and erases them, and a 10-minute sweep recovers a crashed
  worker's twin only when exactly one same-namespace twin matches, an hour after the erase (#476).
  This needed the in-flight queue node to survive as a content-less tombstone, which it never did:
  the delete cascade's later UNION branch saw its own FAILED write and deleted the node, and an
  unfenced LLM-usage stamp could overwrite the erase marker. Both are fixed, erase detection now
  uses the erase-only `erased_at` stamp, and claim, retry and `force_reset_failed_episode` never
  requeue a tombstone.
- New E2E-21 lane (`tests/e2e/test_e2e_21_erasure.py`) proves this through the installed stack
  with real Graphiti extraction, including an erase timed mid-enrichment.
- `delete_namespace` also removes the namespace's TODOs and WorkArtifacts with their unshared
  locations, sources, open questions and declarations; dry runs report `by_label` and
  `not_covered`. The default namespace is still refused (#476; wiping it is #100).
- `delete_memory` says plainly when an erase did not run (`prepare_failed`) or is incomplete.
- Review fixes (PR #595), each first reproduced by a failing test:
  - A queue node is kept as a content-less tombstone while a twin it doesn't cover could exist:
    a repeat erase or replay no longer deletes an unlinked tombstone, and a twin linked after
    the erase resolved its targets is erased right after (the sweep retries on a crash). The
    tombstone no longer keeps the memory's attached `diff`.
  - The reconcile path compensates an erase that lands before `mark_episode_ready`.
  - Derived uuids found during the graph delete are recorded before the telemetry drain, so a
    drain timeout no longer loses them from the replay's purge.
  - When the target is already gone, a pinned caller or one naming a namespace touches only
    that namespace's facts.
  - A busy WAL checkpoint is read, briefly retried, and reported as `erased_incomplete`.
  - Re-derived facts get an embedding when an embedder is available, and a fact listing the
    same episode twice is re-derived instead of failing its compare-and-set forever.
  - E2E-21 adds four criteria for these (12 in all).

## 2026-11-09 - The rerank model cache persists by default (#567 follow-up)

- The container image kept the Hugging Face cache under `HOME=/tmp`, which a read-only
  deployment usually mounts as tmpfs, so every restart downloaded the ~92 MB rerank model again.
  The image now sets `HF_HOME=/srv/menhir/cache/huggingface`, an app-owned `VOLUME` that stays
  writable under a read-only root and survives restarts and Compose recreates. A bind or named
  volume at that path replaces it, and a named volume starts owned by the app user.
- The image also sets `HF_HUB_DISABLE_TELEMETRY=1`, which stops huggingface_hub's agent-registry
  fetch.
- `MENHIR_RECALL_RERANK_CACHE_DIR` (default empty = `HF_HOME`) sets the download cache for both
  the server's background fetch and the hooks' cached-copy lookup.
- Once the model is ready, the server warns if the cache sits on tmpfs.
- `deploy/docker-compose.full.yml` mounts a named volume for the cache.

## 2026-11-09 - v0.3.8: Similarity search uses Neo4j vector indexes (#574); recall rerank threads follow the CPU quota (#567)

- Every start creates four cosine vector indexes if they are missing (entity names, relationship
  facts, episodes, typed assertions), and similarity search reads candidates from them instead of
  scanning every row (#574). Results are rescored exactly and fall back to the scan while an index
  builds. On a 17k-entity test graph a search took ~55 ms instead of ~1 s. An upgrade builds the
  indexes in the background on its first start; unquantized, the two large ones hold about 100 MB
  of vectors each.
- `MENHIR_RECALL_RERANK_THREADS` (default 0 = auto) caps the reranker's ONNX thread pool at the
  container's CPU quota (#567). No change on hosts without a quota.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.8. No dependency changes in this commit.

## 2026-11-09 - Recall rerank threads follow the container's CPU quota (#567)

- New `MENHIR_RECALL_RERANK_THREADS` (default 0 = auto). Auto caps ONNX Runtime's intra-op pool
  at the cgroup CPU quota when that is below the visible cores, and uses one inter-op thread.
  On a 1-CPU container with 6 visible cores the uncapped pool was throttled by the quota: 50
  pairs took ~15 s instead of ~6 s, and the throttling stalled the rest of recall. With no
  quota, ONNX Runtime keeps its own default. A positive value sets the count directly.
- The thread count is logged in `recall rerank loaded` and `recall rerank ready`, and is part
  of the loaded-model cache key.
- `.env.example` documents the cost of `MENHIR_RECALL_RERANK_TOP_N` on small hosts (~120 ms per
  pair on a shared cloud vCPU): lower it, or give the container more CPU.

## 2026-11-09 - Similarity search uses Neo4j vector indexes (#574)

- Every start now creates four cosine vector indexes if they are missing: `Entity.name_embedding`,
  `RELATES_TO.fact_embedding`, `Episodic.content_embedding` and `TypedAssertion.name_embedding`.
  The dimension comes from the configured embedder, or from a stored embedding when the model is
  unknown. Indexes are created unquantized, so their scores are exact. An existing upgrade gets
  them on its next start; `candidate-readonly` mode still creates no schema.
- Graphiti's node and edge similarity search, and Menhir's source-memory and scalar-observation
  lanes, read candidates from an ONLINE index instead of computing cosine over every row. Each
  result is rescored exactly and keeps the same filters and `min_score`. It is used only when the
  candidates' scores show that no row outside them could rank in the top results, which holds up
  to the index's nearest-neighbour recall. Otherwise the search fetches more candidates, up to
  1024, then scans as before.
- The scan is still used while an index is missing, populating, or of another dimension, and for
  searches pinned to a few known rows (edge dedup's endpoint pair, `edge_uuids`, subject-scoped
  source memory). Index state is cached for 30 s, and a failed index call scans and re-reads it.
- Startup reports each index's state under `vector_indexes` and logs it. Index state is not part
  of schema readiness, so a large index building in the background never blocks writers.

## 2026-11-09 - Credentials are redacted from memory text on write and on recall (#577)

- New `MENHIR_SECRET_POLICY`: `redact` (default), `refuse` or `off`. Under `redact`, provider keys,
  JWTs, private-key headers and `password =`-style assignments in submitted memory text become
  `[REDACTED:<kind>]` at intake, before the idempotency digest, turn evidence, the queue node, the
  embedder and the extraction LLM. The TEMPORAL, todo, candidate, document and raw-capture writers
  scrub too. Recall redacts ranked results, their temporal facts and `source_memories`, and returns
  nothing if the scan fails. `off` keeps and returns credentials as given.
- `menhir secrets scan --namespace <ns>`: read-only count of stored credentials by memory type and
  kind; prints no values; exits 1 when it finds any.
- New dependency: `detect-secrets` 1.5.0 (no entropy detection).
- The same scrub covers every read: MCP tool and resource results, `/internal/backend`, all JSON
  `/api` responses, the CLI hook and the explorer. A failed scan withholds the output.
- Limits: defence in depth only. Facts the extraction LLM writes, plaintext stored earlier,
  non-JSON responses and the explorer's stored lab-run records are not covered.

## 2026-11-09 - v0.3.7: Approximate scalar claims on by default (#519), cross-encoder recall rerank with its security hardening, recall query telemetry, and telemetry and schema fixes

- Approximate scalar claims are on by default (#519). A hedged single number is stored as
  `approximate`: it never sets a View's value, and a newer one keeps the View advisory and is
  listed under it. Set `MENHIR_PERSONAL_MEMORY_SCALAR_APPROXIMATE_ENABLED=false` for the old
  behaviour.
- Recall reranks its top 50 candidates with a local ONNX cross-encoder, on by default, and caps
  the results at 7 when the rerank runs. A long-running server downloads the pinned model (~92 MB)
  from Hugging Face in the background on first start; until it loads, and offline, recall keeps
  the RRF floor. Opt out with `MENHIR_RECALL_RERANK_ENABLED=false`, or set
  `MENHIR_RECALL_RERANK_AUTO_DOWNLOAD=false` with `MENHIR_RECALL_RERANK_MODEL_DIR` for air-gapped
  installs. The tokenizer and model are digest-pinned on every load.
- New dependencies: `onnxruntime`, `tokenizers` and `huggingface-hub`.
- Opt-in recall query log (`MENHIR_TELEMETRY_RECORD_RECALL_QUERIES`, default off).
- Telemetry: the off-loop writer skips the per-commit fsync, and a read that may miss queued
  writes logs a warning. Two stores migrating one SQLite file at once no longer fail.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.7. No dependency changes in this commit.

## 2026-11-09 - Approximate scalar claims are on by default (#519)

- `MENHIR_PERSONAL_MEMORY_SCALAR_APPROXIMATE_ENABLED` now defaults to on. A hedged single number
  ("about 400,000", "close to 1300 now") is stored as an `approximate` claim instead of being
  dropped; it never sets a View's value, but a newer one keeps the View advisory and is listed
  under it. The scalar prompt changes accordingly. Set it to `false` for the old behaviour.
- Evidence: o500 items whose user turns hold a hedged number (26 of them, knowledge-update and
  single-session types), scalar lane rerun from the same base with the flag off and on: 22/26 vs
  24/26, no losses. The flag-attributable gain is the Instagram case that opened #519 (a View of
  1250 led; "close to 1300 now" was newer). The other gain had identical recall. Early read on a
  small set.
- Only new scalar consolidation writes approximate claims; hedged numbers already dropped are not
  backfilled.

## 2026-11-09 - Recall rerank hardening (security audit Low findings)

- The tokenizer is now digest-pinned on every load, including an explicit
  `MENHIR_RECALL_RERANK_MODEL_DIR`. Model and tokenizer are read once, checked, and built from
  those bytes, so a file swapped after the check is never loaded.
- A cached copy that fails its pin is downloaded again once at server start, instead of leaving
  recall on the RRF floor until someone clears the cache. A read error while checking a file now
  keeps the floor instead of breaking hook recall.
- `MENHIR_RECALL_RERANK_ENABLED=false` now gives recall no model dir anywhere, so Recall Lab
  arms and other tunings that default the rerank on stay off.
- Scoring runs one call at a time per process. Recall Lab caps `rerank_top_n` at 100. A
  runtime-init retry joins the running model fetch instead of starting another.
- The download sends User-Agent `menhir-recall-rerank` instead of huggingface_hub's default,
  which names the agent harness. ONNX Runtime telemetry events are turned off at load.
  `docs/your-data.md` lists the download under what leaves your machine.

## 2026-11-08 - A newer approximate value is listed under the advisory View (#519 phase 3)

- When a same-slot `approximate` claim is newer than a View, the View is now advisory and the
  verdict lists that claim: its "about N" value, the user's quote and its time. The View's value is
  never changed by it. Phase 1 taught the freshness gate this, but recall dropped approximate rows
  before the gate saw them, so it never fired outside unit tests.
- Context output adds one line per entry under the View, `newer, approximate: about N ("quote",
  time)`; the recall API verdict gains an optional `newer_approximate` list (empty by default).
  With nothing newer, output is unchanged.
- Occurrences that demote a View are not listed here; they behave as before. Approximate rows are
  read for this only, and never enter the ranked list or the fold.

## 2026-11-08 - Cross-encoder recall rerank (on by default, model downloads itself)

- `MENHIR_RECALL_RERANK_ENABLED` (default true) orders the first `MENHIR_RECALL_RERANK_TOP_N`
  (50) recall candidates with a local ONNX cross-encoder (ms-marco-MiniLM-L6-v2) instead of
  cutting them at the RRF rank floor. Candidates past the top N keep the floor. Wardens still
  gate the result; the oracle blend does not reorder it. Shown scores are sigmoid(logit).
- A reranked list skips the floor, so it would always fill the limit. `MENHIR_RECALL_RERANK_MAX_RESULTS`
  (7) caps the results returned when rerank ran. In an offline sweep, the top 7 keep the rerank's
  top-5 recall gain at about the old context size; score floors lost evidence.
- One install: `onnxruntime`, `tokenizers` and `huggingface-hub` are now normal dependencies. With
  no `MENHIR_RECALL_RERANK_MODEL_DIR`, a long-running server downloads the pinned model (~92 MB,
  `cross-encoder/ms-marco-MiniLM-L6-v2` @233902d2) into the Hugging Face cache in the background,
  checks the tokenizer and model digests, loads it, and then starts reranking. Boot never waits;
  until then, offline, or on any failure, recall keeps the RRF floor and the server logs why once.
  Hooks only use an already cached copy and never download. No Hugging Face token is sent.
- `MENHIR_RECALL_RERANK_AUTO_DOWNLOAD=false` turns the download off (air-gapped installs); set
  `MENHIR_RECALL_RERANK_MODEL_DIR` to a flat dir or a Hugging Face snapshot instead. Only a
  sha256-pinned model loads. `MENHIR_RECALL_RERANK_DEVICE` is `auto`, `cpu` or `cuda`; `cuda`
  never falls back to CPU. For CUDA, replace `onnxruntime` with `onnxruntime-gpu`.
- The server refuses to start if a model dir is set explicitly and cannot load. A failure at
  recall time keeps the floor for that call and says so in the note. Set
  `MENHIR_RECALL_RERANK_ENABLED=false` to opt out entirely.
- Recall Lab arms can toggle it (`enable_cross_encoder_rerank`, `rerank_top_n`,
  `rerank_max_results`).
- Evidence (`.agent/reviews/menhir-recall-rerank-ranking-stats-2026-11-08.md` in the workspace):
  LME distractor graph, 414 questions, answer accuracy 0.850 -> 0.872 with the cap, +7.2% input
  tokens; base LME graph IR support Hit@3 0.250 -> 0.410, answer accuracy unchanged (0.818 / 0.814,
  uncapped). Offline (tiny-model-surgery recall arm, #516): judged-only Recall@5 on the mix set
  0.555 -> 0.878. About 200 ms per recall on 12 CPU threads, 600 ms on 2, 44 ms on CUDA.
- `uv.lock` and `THIRD-PARTY-LICENSES.txt` gain the new packages. The manifest also picks up
  version drift already in the lock (jiter, joserfc, markupsafe, numpy, pydantic).

## 2026-11-08 - Approximate scalar claims (#519, default off)

- New setting `MENHIR_PERSONAL_MEMORY_SCALAR_APPROXIMATE_ENABLED` (default off). When on, a single
  number hedged only by an approximation cue ("about 400,000", "close to 1300", "nearly 50", "I think
  it's 50") is stored as an `approximate` claim instead of being dropped. It is listed in scalar
  history and shown as "about N"; it never sets or changes a View's value. Alternatives ("30 or 40"),
  ranges, hedged deltas, non-numeric values, tentative or contextual wording ("maybe 30", "5,
  sometimes 6") and vague quantities ("a few") are still dropped.
- The model never names `approximate`: it still emits `absolute` with the stated number and code
  relabels it from the quoted span, so all k samples agree. The scalar prompt changes only when the
  flag is on; with it off the prompt and every drop decision are unchanged.

## 2026-11-08 - Two stores migrating one SQLite file at once no longer fail

- Schema upgrades read a table's columns, then add the missing ones. Two stores doing that on the
  same file at once both saw a column missing, and the second `ALTER TABLE ... ADD COLUMN` failed
  with "duplicate column name" (seen in CI as a failed `delete_memory`). A shared
  `add_column_if_missing` now treats that error as success, at all four sites: the telemetry
  lineage columns, `llm_usage_events`, `lifecycle_events` and the operations journal.

## 2026-11-08 - Opt-in recall query log for recall research

- New setting `MENHIR_TELEMETRY_RECORD_RECALL_QUERIES` (default off). When on, each MCP recall
  (`recall_memories`, `recall_context_memories`) and `POST /api/recall` writes one row to a new
  telemetry table, `recall_query_log`: the query text and its SHA-256, the ordered result ids and
  scores, source memory ids, namespace, preset, limit, and the recall receipt token when there is
  one. `recall_receipts` stays content-free.
- With `MENHIR_PRIVACY_REDACT` on, only the hash is stored. Rows follow the 90-day diagnostic
  retention tier. Namespace erasure scrubs the query text; rows with no namespace only age out
  (`docs/your-data.md`).
- The write goes through the #527 off-loop writer, so it never opens SQLite on the event loop.

## 2026-11-08 - A telemetry read that may miss queued writes says so

- A telemetry read waits up to `MENHIR_TELEMETRY_BUSY_TIMEOUT_S` (5 s) for off-loop writes queued
  before it. When that wait times out, the read still runs but now logs a warning naming how many
  writes are still queued, instead of returning a possibly incomplete result silently.

## 2026-11-08 - v0.3.6: profile catalog 2, telemetry off the event loop, one operation table

- Profile catalog 2 puts `get_client_context` in `core`, so agent-tier clients receive it. A
  deployment opts in with `"profile_catalog": 2`; catalog 1 policies resolve as before.
- Telemetry writes no longer block the event loop (#527), and the token endpoint logs why it
  refused a request (#541).
- What each TypedAssertion operation means now lives in one table; an operation it does not know
  carries no value anywhere.
- #519: a span-aligned scalar no longer keeps a `current_`/`latest_` prefix its quote dropped.
  Readers understand an `approximate` operation; nothing writes one yet.
- v1 and v2 client policies still load. The v0.3.5 notes said this release would drop them; that
  moves to a later release.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.6. No dependency changes in this commit.

## 2026-11-08 - Readers for an approximate scalar operation (#519 phase 1)

- A hedged value ("I think I'm close to 1300") will be stored as `approximate`: it never sets or
  changes a View's value, is listed in scalar history as "about 1300", and keeps a View advisory
  when newer. Only readers ship here. The table entry has no writer lane, so a stored row loads
  but no parse path or scalar identity can produce one.
- `validate_value`: one finite number on a numeric kind (an integer for counts); ranges are
  refused.
- History lists it, also with counting off; the change check treats it as a value statement, so a
  lone hedge is not a change. The HISTORY_ENTRY listing includes it; provenance never does.
- Projection coverage: a known operation the fold never reads is `HISTORY_ONLY`, not an
  unaccounted write. An unknown operation is still reported.

## 2026-11-08 - Span alignment re-grounds a source-time attribute prefix (#519)

- Each k-sample proposal canonicalises its attribute against its own quote, so one quoting
  "current balance is 1300" kept `current_balance`. Span alignment then commits the common span
  "balance is 1300", and the kept prefix forked a `current_balance` slot beside `balance`. The
  gate now re-checks the name against the committed quote. Stored rows keep their names.

## 2026-11-08 - One table decides what each TypedAssertion operation means

- `menhir.domain.assertion_operations` holds every operation's meaning. The 61 places that
  compared operation names in Python and Cypher ask it instead. An operation it does not know
  sets, changes, ends and counts nothing, opens no fold slot or history entry, and is logged once.
- Known operations behave as before. The provenance and history listings now list the known
  operations instead of "everything except occurrences".
- `tests/test_assertion_operations.py` fails on any new literal operation comparison outside the
  table.

## 2026-11-08 - Profile catalog 2: `get_client_context` moves to core

- `get_client_context` is a readonly-tier, read-only tool that agents use at session start. Catalog
  1 filed it under `operate`, so agent-tier clients such as ChatGPT were refused it. Catalog 2 puts
  it in `core`.
- Policies pinned to `"profile_catalog": 1` resolve exactly as before. An agent policy still lacks
  it and logs it as withheld; an `operate` policy keeps it. A moved tool's earlier placements live
  in `EARLIER_PLACEMENTS` (`src/menhir/mcp/tool_profiles.py`), so a pinned policy never silently
  loses a tool.
- To pick it up, a deployment sets `"profile_catalog": 2` once it runs this build.

## 2026-11-08 - Token endpoint logs why it refused a request (#541)

- Every `/oauth/token` refusal now logs one WARNING (ERROR for a 500): the OAuth error code and
  description, grant type, the client's policy label (or the client ID as sent) and the requested
  scopes. Codes, refresh tokens and verifiers are never logged, and client-supplied fields are
  bounded and stripped of control characters. #533's opaque `-32603` was a `400` here that left
  only an access-log line.

## 2026-11-08 - Telemetry writes no longer block the event loop (#527)

- On an event-loop thread, `McpTelemetryStore` now hands its append-only observability writes
  (MCP, failure, episode-task, lifecycle event and action, LLM-usage rows) to one ordered writer
  thread (`src/menhir/infrastructure/telemetry/async_writer.py`). A locked telemetry database no
  longer stalls every coroutine for the busy timeout. A full queue writes synchronously; nothing
  is dropped.
- Memory revisions, merge audit and destructive-op records stay synchronous: recall and unmerge
  read them back.
- The store's connections wait for queued writes first, so reads see every earlier event in order.
- Erasure waits for queued writes before it purges and fails closed (stays PREPARED) if they don't
  land, so a row queued before an erase can't survive it.
- `track_mcp_call` awaits its row in a worker thread, so the row exists when the call returns.

## 2026-11-08 - v0.3.5: Client policy v3: tool profiles, a tier ceiling and deployment-owned product roles

- Client policy v3 grants tools by profile (`core`, `curate`, `operate`, `admin`) with a tier
  ceiling, and product roles belong to the deployment (#435). v1 and v2 policies still load;
  the next release drops them.
- Profile catalog 1: the first catalog. A v3 policy sets `"profile_catalog": 1`. Under v3,
  `list_clients` is an `admin` tool, so product clients no longer receive it.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.5. No dependency changes in this commit.

## 2026-11-08 - Client policy v3: tool profiles and deployment-owned product roles (#435)

- A version 3 client policy grants tools by profile: `core`, `curate`, `operate` and `admin`
  (`src/menhir/mcp/tool_profiles.py`), plus optional `allow` and `deny` lists. It resolves at load
  time to the same allowlist versions 1 and 2 spell out, so runtime enforcement is unchanged.
- Profile tools above a client's `maximum_tier` are left out and logged. An explicit `allow`
  above the tier fails the load. A v3 client's scopes must equal its tier's scopes.
- `profile_catalog` pins the catalog a policy was written for. Tools a later catalog adds are
  withheld and logged as a warning; a policy newer than the build fails the load. Catalog 1 is
  this release.
- `access_contract.products` is now the deployment's: any product names, roles `readonly`, `agent`
  or `operator` (v2: `agent` or `operator`). The fixed ChatGPT/Codex/Claude/OpenCode role table is
  gone. In v3 a product client never resolves an `admin` tool.
- Agent Smith client-metadata documents advertise the scopes the policy gives that client.
- Tier ranking lives in one place, `src/menhir/tiers.py`.
- `.agent/mcp-tools.yaml` lists the profiles, checked against the code by a test.
- Versions 1 and 2 still load. The next release drops them.
- New fixture `tests/fixtures/client-policy.v3.synthetic.json`; `.agent/endpoints.md` documents
  the policy.

## 2026-11-08 - v0.3.4: MCP initialize names the build; releases publish what they serve; policy refusals are MCP errors

- `serverInfo.version` carries the build commit as SemVer build metadata, and each GitHub release
  attaches `served-metadata.json` for a deploy to compare with `/readyz` (#498).
- A tool refused by the client policy or `MENHIR_CLIENT_TOOLS` returns an MCP error result (#503).
- A transient 402 stays transient after it is stored, so the retry poller requeues it.
- Compact recall over the stdio bridge leaves the source-memory limit to the server, and keeps
  the closest five source memories.
- A release re-run attaches `served-metadata.json` to an existing release that lacks it.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.3.4. No dependency changes in this commit.

## 2026-11-08 - v0.3.4 audit fixes: bridge recall keeps the closest sources; release record on re-runs

- Compact `recall_memories` over the stdio bridge trimmed the server's source memories to the first
  five, which are the oldest, since the server sends them oldest-first. It now keeps the five with
  the highest cosine, still in the server's order. (Regression from the bridge-limit change.)
- A release run that finds the GitHub release already there attaches `served-metadata.json` when it
  is missing, and fails if it cannot, instead of finishing green without the record a deploy checks.

## 2026-11-08 - MCP `initialize` names the build; releases publish what they serve

- A release image reports `serverInfo.version` as the version plus the first 12 characters of
  `MENHIR_RELEASE_COMMIT`, as SemVer build metadata (`0.3.3+43e693f6b821`), so a long-lived
  connection shows which build it was opened against (#498). It still parses as the plain version.
  Without a valid commit the version is unchanged.
- `docs/agent-usage.md`: compare it with `/readyz`'s `build.commit` to spot a pre-deploy connection.
- The release workflow runs the sealed image with no network to compute `served-metadata.json`
  (version, commit, and the MCP metadata digest for every snapshot mode), checks it against the tag,
  and attaches it to the GitHub release. `python -m menhir.mcp.served_metadata` prints the record.
  A deploy compares `/readyz` with it; the GitHub release is not created without it.

## 2026-11-08 - The served-metadata check reaches a Cloudflare-fronted server

- `scripts/release/check_served_metadata.py` sends `User-Agent: menhir-release-check`. Cloudflare
  answered 403 to urllib's default `Python-urllib/x.y`, so the check could not read production's
  `/readyz`.

## 2026-11-08 - Policy refusals are MCP errors; v0.3.3 audit follow-ups

- A tool refused by the client policy or `MENHIR_CLIENT_TOOLS` now returns an MCP error result
  (`isError=true`) with the same text as before, so a client reading only `isError` no longer
  takes it for a result (#503). Other gate refusals (tier, identity, query-string auth) are unchanged.
- A transient 402 is stored with a `provider_payment_throttled:` prefix, so the retry poller,
  which sees only the stored text, requeues it as the worker did. Before, a 402 whose only sign
  was a Retry-After hint was parked for manual review.
- Compact `recall_memories` over the stdio bridge no longer sends a source-memory limit read from
  the bridge's own environment. The server applies its own default, and the bridge trims to 5.
- Upgrade note for v0.3.3: startup requires the production client policy to decide
  `review_inbox` and `acknowledge_warning` for every client, and refuses a policy that does not,
  so update the policy first. A deploy check that matched the old refusal text ("restricted by
  MENHIR_CLIENT_TOOLS allowlist") must also accept "restricted by the server's client policy",
  or, from this change, `isError=true`.

## 2026-11-07 - v0.3.3: review inbox, token-gated /readyz build details, transient-402 backoff

- New read-only MCP tool `review_inbox`: what is waiting on a decision, in one call.
- `/readyz` shows the build block only to callers with a valid token; the release check script
  reads it with `MENHIR_READYZ_TOKEN` and refuses served text that is not plain.
- A 402 with a retry hint (OpenRouter's in-flight budget) backs off like a 429 instead of
  hard-opening the LLM breaker for an hour.
- Recall: `relevance_basis` names the tier as a rank score; source memories can be filtered by
  ingest source. Conflict detection drops dissimilar pairs before review.
- Tool refusals name the control that refused; `uv.lock` refreshed for Python 3.15 wheels.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`,
  `docs/model-governance.md`: version 0.3.3. No dependency changes in this commit.

## 2026-11-07 - Release gaps: refusals name their control, review_inbox labels, readyz check output

- A refused tool call names the control that refused it: the server's client policy, or
  `MENHIR_CLIENT_TOOLS`. A bound client policy now decides alone, and an empty one denies every
  tool in both the invocation gate and `tools/list` (the policy loader already rejects an empty
  one) (#503).
- `review_inbox` over the stdio bridge no longer heads an unscoped read "all namespaces": a pin
  there exists only server-side (#507). Its candidates line says the explorer is not served by
  production (#504).
- `scripts/release/check_served_metadata.py` refuses a served build field that is not plain text,
  with exit 2 and without printing it, and reports an output encoding error as exit 2 (#501).
- New test pins the auth middleware's 403 `client_policy_denied` response (#508).
- `docs/usability/README.md`: the usage row is done (#480); the served-metadata row points at #498 (#505).
- Still open: a denied call returns a text result with `isError=False` (#503). Changing that
  changes an existing test's assertion, so it waits for a decision.

## 2026-11-07 - A 402 with a retry hint backs off instead of opening the breaker for an hour

- Every HTTP 402 counted as billing (#482), so OpenRouter's `in_flight_budget_exhausted` 402, which
  carries a Retry-After and clears in seconds, hard-opened the LLM breaker for an hour and parked
  the enrichment. A 402 with a Retry-After (HTTP header, or OpenRouter's `metadata.headers`) or
  that reason is now throttling: backed off like a 429, counted toward the normal breaker
  threshold, and requeued. A bare 402, or one with a billing code, is still billing.
- `retry_after_seconds` also reads the hint from the error body, so the backoff waits as asked.
- No operator reset for a hard-opened breaker yet (#492): it needs a new operator tool.

## 2026-11-05 - Filter recall's source memories by ingest source

For agent-written memories (#168): a caller can ask for just the agent-writer items, ranked among themselves, instead of fetching 50 and filtering client-side.

- `POST /api/recall` takes `source_memory_sources` (1-20 exact `source` strings, stripped and de-duplicated; anything else is 422). The source-memory search keeps only episodes with one of those sources, before `source_memory_limit` is applied. It does not turn the section on: that is still `source_memory_limit` or the deployment default. Without the field, recall is unchanged and the kwarg is not passed down.
- `domain/recall.py`: `normalize_source_memory_sources`, shared by the request model and the backend runtime, since the internal backend route skips `RecallRequest`. Threaded through `backend_client_ops`, `backend_protocol`, `backend_runtime_data_ops`, `RecallService`, `run_recall`, `_build_source_memories`, `MemoryGraphAdapter` and `MemoryQueryRepository.search_episode_embeddings` (`n.source IN $sources`; an empty sequence matches nothing).
- Not on the `recall_memories` MCP tool.
- Tests (new): `tests/test_source_memory_source_filter.py`, including an online test showing the filter applies before LIMIT.

## 2026-11-05 - Conflict detection drops dissimilar pairs before review

- `classify_pair` now reads the pair's real name cosine and drops conflict and merge candidates
  below `CORRELATION_SIMILARITY_FLOOR` (0.40). The floor can only turn a route into `none`; a
  missing vector, a read error or a PROMOTED member keeps today's route. Each drop is recorded as
  `correlation_similarity_floor`. Routing above the floor still uses the RRF rank score, because
  cosine cannot tell a contradiction from a duplicate.
- The shared-episode veto is always on. A pair that one episode asserted together, with no shared
  attribute word, is dropped instead of queued. Known limit: a same-episode correction with no
  shared word ("Lisbon residence" / "Porto home") is dropped too.
- A floor or veto drop ends that node's contradiction scan, as a queued conflict does, so a drop
  never reaches hits the scan would not have classified. A dropped pair writes nothing to the
  graph: the node stays scannable and merge-eligible, and a rescan records the drop again.
- `list_conflicts` shows each member's scope and a note on how the group may have been created.
- `tests/fixtures/conflict_pairs.json` pins what 42 hand-written pairs do. The floor is fitted to
  those pairs, so the fixture records behaviour and does not measure accuracy.
  `scripts/build_conflict_fixture.py` refreshes its cosines.

## 2026-11-06 - Recall's `relevance_basis` says the tier is a rank score

`relevance_basis` changes from `legacy_rrf_threshold_unvalidated` to
`rank_score_threshold_not_similarity` on MCP and REST recall results. The tier has now been tested:
at least one `high` result came back for 98.5% of real LongMemEval questions and for 92.5% of null
questions (unanswerable, or swapped onto an unrelated namespace). The `relevance` key, its values, scores, ranking and the 0.15 floor are
unchanged. A client matching the old string must update it.

## 2026-11-07 - Lock refresh for Python 3.15 wheels

- `uv.lock`: jiter 0.19.0, markupsafe 3.0.4, numpy 2.5.4, pydantic 2.14.3, pydantic-core 2.50.4
  and typing-inspection 0.4.5. These releases have Python 3.15 wheels; the locked ones did not.
- PyYAML 6.0.3 still has no 3.15 wheel. The README says how to install on 3.15 anyway, and
  `requires-python` stays `>=3.12`.

## 2026-11-04 - `/readyz` shows build details only to callers with a valid token

- The public `/readyz` body keeps its status fields but no longer reports the version, commit or
  metadata digest. A caller sending a bearer token the MCP endpoint would accept gets the `build`
  block. Both bodies are `Cache-Control: no-store`. A bad token gets the public body, never an
  error, and does not change the readiness answer.
- `scripts/release/check_served_metadata.py` reads the token from `MENHIR_READYZ_TOKEN`, sends it
  only over HTTPS or directly to loopback, and does not follow redirects while holding it. It now
  treats any status other than 200 or 503 as an error instead of reading the body.

## 2026-11-04 - Warning lines stop suggesting a silence; candidate text is marked untrusted

- Operator warning lines no longer tell the reader how to silence them. `acknowledge_warning` is
  unchanged and still listed for operator clients.
- `review_inbox` marks the candidates section as unreviewed, untrusted text.

## 2026-11-04 - One read-only inbox of what is waiting on a decision

New MCP tool `review_inbox` (readonly tier, #437). It lists unresolved conflicts, failed
enrichments, candidates, stale TODOs and open artifact questions in one call, with the tool that
acts on each. Plans stuck in a lifecycle state and a start-session inbox line are not included yet.

- `src/menhir/mcp/tools/ops/review_inbox.py`: the tool. One failed or hung read shows as
  `unavailable (<ExceptionType>)` and the other sections still render.
- `list_candidates` gains an optional `namespace` at every backend layer. The internal backend
  dispatch now forces a pinned client's silo onto it, as it already did for the other four reads.
  Each candidate row now also reports its `namespace`. An unscoped call is unchanged.
- Agent-tier clients do not get the tool. A production client policy must decide `review_inbox`
  for every client, or startup refuses the policy.

## 2026-11-02 - Usability charter and guardrails

Documentation only. Sets who Menhir must work for and the rules that keep new work usable.

- `docs/usability/README.md`: audiences, nine principles, and which guardrails are enforced in code.
- `docs/usability/tool-design.md`: rules for MCP tool names, descriptions, arguments, output, errors,
  safety and lifecycle.
- `docs/usability/agent-facing-text.md`: rules for server instructions, tool descriptions, the AGENTS
  template and hook output, including when a change needs an agent evaluation.
- `docs/usability/first-run.md`: standards for the first-run journeys and the gaps against them
  (#429-#441).
- `docs/usability/documentation.md`: rules for docs, and which document owns each fact.
- `AGENTS.md`, `CONTRIBUTING.md`, `.github/pull_request_template.md`: point contributors and agents at
  the guides; the PR template gains a usability checklist.

## 2026-11-02 - One command prepares a version or fork bump

`scripts/bump.py` replaces the by-hand edits before a release. No runtime code changes.

- `scripts/bump.py`: `version` and `fork` subcommands update every file that states the version or
  pin, or write nothing if an expected line has moved. `uv lock --check` must pass, and `--pr` opens
  the pull request. Tagging stays in `scripts/release.py`.
- `tests/test_bump.py`: covers partial writes, restores, and CRLF files. It also fails if a new file
  names the current version or fork pin and the bump would miss it.
- `docs/runbooks/release.md`: step 2 and the fork pin procedure.

## 2026-11-02 - One tag publishes the whole release

A `v*` tag now publishes PyPI, the release image, the image's version tag and the GitHub release
in one run. Nothing is typed in by hand, and a stopped release can be finished by a re-run.

- `.github/workflows/publish-pypi.yml`: calls `release-image.yml`, verifies the attestation with
  the identity `menhirctl.ps1 upgrade` uses, tags the image `X.Y.Z`, then creates the GitHub
  release. The test gate is unchanged.
- `deploy/release_pipeline.py`, `deploy/release-python-base.txt`: derive the release inputs, skip
  finished stages, and refuse to move an image tag or upload over a different PyPI file set.
- `scripts/release.py`: wait up to three hours for the longer run.
- `docs/runbooks/release.md`: the new flow and how to finish a stopped release.

## 2026-11-02 - v0.3.2: retry replies cut off at the output limit

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`,
  `docs/model-governance.md`, `docs/post-install.md`: version 0.3.2. No dependency changes in this
  commit.
- Includes the truncation retry and fork 0.31.2.post2 (#424), the parallel `MENTIONS` retention fix
  (#422) and the release command error report (#420).

## 2026-11-02 - Retry LLM replies cut off at the output limit; Graphiti fork 0.31.2.post2

A reply cut off at the output token limit could be parsed into a nested fragment, so the retry with
a higher limit never ran, or the fragment was accepted. The fork now raises `OutputTruncatedError`
when the provider reports `finish_reason=length`, and Menhir treats that as truncation.

- `infrastructure/graphiti_llm_adapter.py`: `_looks_like_truncation` returns true for
  `OutputTruncatedError` at any reply length. The retry limits are unchanged: 4096, 8192, 16384,
  then 16384 with a request for a smaller extraction.
- `tests/test_graphiti_truncation_retry.py`: real-client tests for the escalation.
- `pyproject.toml`, `uv.lock`: `archolith-graphiti-core==0.31.2.post2`; pins, docs and release
  checks updated.

A prose-wrapped reply that is cut off, when the provider does not report `length`, can still parse
to a fragment.

## 2026-11-01 - v0.3.1: scalar values checked against their source (#411)

Hotfix on 0.3.0. A wrong value in five scalar kinds could become a current View if 2 of 3 model
samples agreed on it, because nothing compared it with what the user said.

- `services/typed_scalar_rules.py`: `parse_scalar_row` now drops a duration, frequency, weekday,
  status or boolean value the source does not state, or that the source negates, hedges or asks
  about. The clause is read from the source, so a short quote cannot leave a negation out. Status
  and true booleans are also dropped in the past tense or in a "who" clause. `expire` rows are
  exempt.
- `uv.lock`: `joserfc` 1.7.3 -> 1.7.7 (GHSA-jpxq-7h8p-2q76, GHSA-9pg5-8c7x-5hfx).
- `tests/test_scalar_source_grounding_411.py` (new). `tests/test_boolean_polarity_consistency.py`:
  three cases asserted `has_passport` from unrelated sentences and now name their own attribute.
- `docs/personal-memory-readiness.md`, `docs/post-install.md`, `README.md`: what the checks do and
  do not cover.
- `pyproject.toml`, `uv.lock`, `sbom.json`, `docs/governance.md`: version 0.3.1.

Values stored before 0.3.1 are not rechecked. The benchmark was not rerun for this hotfix, so the
Gate E results in #123 describe 0.3.0.

## 2026-11-01 - v0.3.0: release version for candidate 44933985 (#123)

The frozen MVP release candidate `44933985` (#123) gets its own version: 0.2.3 is already on PyPI.

- `pyproject.toml`, `uv.lock`: version 0.2.3 -> 0.3.0. No dependency changes.
- No source changes since `44933985`. Outside `src/`: offline tests also run on Windows/py3.12 and Ubuntu/py3.13, test fixes for those platforms, and community files (CONTRIBUTING, Code of Conduct, issue and PR templates). `docs/personal-memory-readiness.md` gained the scalar grounding known limitation (#412; post-MVP follow-up #411).
- `CHANGELOG-archive.md`: the oldest former current entry moved there (10-entry limit).
- Docs accuracy pass for the release: known limitations (#169, #417) and the Beacon deferral (#120) are stated; defaults, ports, retired settings, `menhir sync` upload behavior and runbook commands are corrected; `docs/roadmap/menhir-mvp-roadmap.md` is now a pointer to the release plan.

## 2026-10-31 - LLM clients resolve each host once (#409)

Under 500-way ingest every default-executor thread can be busy with sync Neo4j calls. asyncio resolves hostnames on that same pool, so each new OpenAI connection waited behind graph I/O and hit the SDK's 5 s connect timeout. Graphiti embeds failed with `APITimeoutError`, and source-memory embeds were skipped.

- `infrastructure/dns_cache.py` (new): an httpcore network backend that resolves each host once per 5 minutes on its own 2-thread pool. Concurrent lookups for a host share one call. It connects to the cached IPs in order, re-resolves after every address fails, and leaves IP literals alone. TLS still verifies the hostname, because httpcore passes it as `server_hostname`.
- Follow-up: each lookup runs on its own short-lived thread, in a copy of the caller's context, instead of a `ThreadPoolExecutor`, which the CF-79 ratchet bans. The thread is listed in `_KNOWN_RAW_THREADS`, and the lookup's `wait_for` is listed in `_TIMEOUTS_ALLOWED`. Neither makes a model call.
- `infrastructure/observability.py`: every client `build_async_openai_client` returns uses it. Remote clients get `openai.DefaultAsyncHttpxClient`, keeping the SDK's timeout, connection limits and redirects; the local-llama client keeps httpx defaults.
- Not fixed here: graph I/O itself still shares the default executor, and a plain `TimeoutError` from the 300 s episode deadline still parks the episode as `manual_review` (#409).
- Tests: new `tests/infrastructure/test_dns_cache.py`. Changed: `tests/test_observability.py` now expects remote clients to get an `http_client`.
- `CHANGELOG-archive.md`: the oldest former current entry moved there (10-entry limit).

## 2026-10-30 - Delta-audit remediation (CF-259..CF-306)

Fixes from the 2026-10-29 delta audit (`ca3f762f..0e078983`). The root findings register ("Delta audit 2026-10-29") carries each CF's status and commit, and lists the residuals. CF-277 is held for an owner decision, CF-285 is closed by design (dates stay UTC), and a new High finding, CF-307, is fixed (see LLM retry below).

Operator-visible changes:

- **Telemetry:** Graphiti fork PostHog telemetry is off by default. Menhir sets `GRAPHITI_TELEMETRY_ENABLED=false` at client construction unless the operator set it, and `GRAPHITI_TELEMETRY_ENABLED=true` turns it back on (CF-272).
- **Install:** the documented Neo4j floor is 5.26 (README, `docs/post-install.md`). `python-multipart` is declared. A missing or incomplete `graphiti_core` now fails with a message naming `archolith-graphiti-core==0.31.2.post1` (CF-297, CF-303..306).
- **Embedding model:** the episode embedding stamp now records the configured embedding model instead of `unknown`, so the source-memory model filter applies. Legacy `unknown` stamps still match; blank or missing stamps stay excluded. Changing the embedding model on an existing graph is not supported: recall skips vectors made by another model, and the scheduled repair job and the `--dry-run --require-complete` check do not see them. A model change needs a full re-embed or a fresh graph (CF-260).
- **Settings:** the flex request timeout is validated at settings load. A non-numeric, non-finite or non-positive value fails startup and names the env var, even when the flex tier is unused (CF-286). A retired flag explicitly set to false logs a startup warning (CF-301).
- **Redaction:** JWKS failure logs redact URLs fail-closed (CF-300). Recall Lab redaction is an allowlist on every route (CF-269).
- **LLM retry:** the outer LLM retry no longer retries provider 429s; the rate-limit layer owns them (CF-262). One bad anchored-time item drops only itself, not the episode (CF-263). A provider 429 that Graphiti rewraps as its own `RateLimitError` ("Rate limit exceeded", no "429" in the text) now requeues the episode like a raw 429, instead of parking it in `manual_review` for good. An `insufficient_quota` 429 still parks (CF-307). Errors that cannot succeed on retry now get one attempt: a 4xx other than 408/409 (bad request, auth, 402) and an unimplemented backend. Billing 429s (`billing_hard_limit_reached`, `credit_balance_*`, "exceeded your current quota") are treated as quota like `insufficient_quota`. Conflict review stops under a standing chat quota and leaves the remaining groups pending. 5xx, timeouts and throttle 429s still retry (CF-262).
- **Extraction on gpt-6:** the contained-edge prune is off for the gpt-6 profile, the only one that enabled it, so no shipped profile prunes. Token containment cannot tell whose fact an edge states, so the prune could delete a user's own fact and its node. gpt-6 extractions now keep restated sub-facts as redundant edges, and `contained_edges_pruned` stays 0. The code is kept; re-enabling it needs a meaning-based check (#402, CF-259).

Behaviour fixes:

- **Extraction:**
  - The contained-edge prune keeps a fact when the keeper cannot see its endpoint (CF-259, before it was switched off; see above).
  - Status reporters follow the verbatim-skip projection everywhere, including `list_enrichment_queue`, the explorer and READY counts (CF-261).
- **Counting and scalar state:**
  - The related pool is fetched per candidate (CF-264). The decide step now sends up to 50 related rows per candidate and 200 per page, up from 10 and 40, so a recurring happening counts up to 51 times instead of stopping at about 11. Decide prompts can be up to 5x longer. Known issue: past 50 related rows a candidate is still never counted (#405 mitigated; removing the cap is post-MVP Archolith/menhir#407).
  - An entity merge re-arms moved counted rows for re-decision (CF-265).
  - Rebuild failures stay owed, and rebuilds and coverage audits fold with the writer's parameters (CF-266, CF-267, CF-270, CF-290).
  - The LME repair script uses the runtime counting and history flags (CF-289).
  - A zero-row counted View clears stale `CONTRIBUTED_TO` edges (CF-291).
  - `purge_scalar_state_nodes` also removes history Views and `scalar:` read markers (CF-292).
  - Phase3 dirty signals read the live scalar cursor (CF-273).
- **Recall:**
  - `recall_timeline` query mode anchors past unanchorable hits (CF-268).
  - CLI hook recall honours scalar history like the backend (CF-278).
  - `fetch_temporal_facts` drops its unused `namespace` parameter (CF-279).
  - A failed recall cancels its source-memory task (CF-281).
  - Receipts name scalar Views by `view_name` (CF-282).
  - Typed-history `prev_offset` is clamped at 0 (CF-283).
  - `agent_quoted` matching ignores case, surrounding whitespace and `-`/`_` in Python and in the two scalar foundation queries (CF-287).
- **Graph-op journal:**
  - Transitions are owner-checked compare-and-set (CF-271).
  - A refused `mark_committed` now logs at ERROR and writes a failure event (`failure_stage="commit_refused_after_graph_work"`). Every caller commits only after its own graph work, so the graph may hold the after-state while the journal says FAILED. The journal state is not changed; escalating to NEEDS_REVIEW is #404 (CF-271 F2). That event now keeps the op id, kind and journal state; they had been redacted as unscoped telemetry. A writer whose op another owner already committed now gets `StaleTransitionError` instead of an idempotent success, which is tracked by a new nullable `resolved_by_token` column added on startup. A repeat commit by the same owner is still idempotent (CF-271 review F-1, F-2). Upgrade every process that shares a journal file: a commit made by an older process leaves the column empty, so it gets no different-owner check.
  - The committed-pairs scan pages by keyset on `(created_at, rowid)` (CF-275).
  - Telemetry SQLite connections close when their `with` block exits (CF-276).
- **Eval script:** `scripts/eval_anchored_time.py` routes the resolver like production, reserves budget before each call, and stops before scoring a set the cap cut short (CF-288).
- **By design, documented:** CF-274, CF-280, CF-294, CF-299. CF-284's premise was false: nothing calls `_belief_commit_context`.

Tests: each unit added counterexample tests; online tests ran against a throwaway Neo4j 5.26. Full offline suite: 12,234 passed, 914 skipped, 1 failed, 14 errors in 10m48s. The failure was `test_large_module_boundaries` (`telemetry/store.py` at 426 lines against its 425 cap, from the CF-269 comment), fixed in ee0e88d0 and rerun green. The 14 errors are `test_beacon_generation`, which requires `MENHIR_TEST_BEACON_PYTHON` and fails loudly when it is unset (an environment gate).

`CHANGELOG-archive.md`: the oldest dated entry moved there (10-entry limit).

## 2026-10-29 - Bucket-2 flags removed (belief gate, evidence anchor, pools); local-model routing settings

The three remaining default-off recall flags from #399 bucket 2 are removed; the code is kept on `archive/bucket2-flags-2026-10-29`. All six names are in `feature_flags.RETIRED`, and `tests/test_feature_flag_registry.py` checks each retirement. Default recall is unchanged.

- `FRONTIER_BELIEF_GATE` (quality delta 0, p95 +12.6%): deleted `domain/belief_evidence.py` and `services/change_log_provider.py`; removed CurrentnessWarden, `WardenContext.belief_score`, the ContradictionWarden conflict-set branch, and the frontier metadata's `anchor_paths`/`anchor_project` writes (no reader). `domain/git_staleness.py` keeps only `GitChange` and `_parse`.
- `FRONTIER_EVIDENCE_ANCHOR` (3 of 33,861 entities pass): removed EvidenceAnchorWarden, `WardenContext.support_profile`, the assertion pipeline's `evidence_anchor` kwarg, and SupportProfile / ReinforcementVerdict / assess_reinforcement. Its True fallbacks were unreachable in production. Recall Lab drops arm D.
- `FRONTIER_SOURCE_MEMORY_POOLS` (indistinguishable from no pools on AMA): deleted `domain/source_memory_pools.py`; removed `SourceMemory.pool_id`/`pool_anchor`, the pool branches in `recall_pipeline` and `context_builder`, and the `pools` parameter on MCP `recall_history`, `POST /recall/history` and the backend layers. Null `pool_id`/`pool_anchor` keys no longer appear; a REST request that still sends `pools` is accepted and ignored.
- `.env.example`, `.agent/default-off-features.md`, `.agent/endpoints.md` and `.agent/tasks-mcp.md` drop the removed names.
- Tests: the pools, belief-gate, git-staleness and evidence-anchor tests are deleted with their code; the warden chain pin is now `("scope", "oracle_admission", "contradiction")`.
- `CHANGELOG-archive.md`: the oldest dated entry moved there (10-entry limit).

New settings let the cost lanes run on a local OpenAI-compatible server (#399 item 3). With them unset, clients, base URLs, request bodies and the `make_sync_chat` call are unchanged.

- `MENHIR_ANCHORED_TIME_BASE_URL` / `MENHIR_ANCHORED_TIME_API_KEY`: a separate endpoint for the anchored-time resolver and attach check. It requires `MENHIR_ANCHORED_TIME_MODEL` while the resolver is on, so the ingest model name is never sent to another server.
- `MENHIR_ANCHORED_TIME_EXTRA_BODY` and `MENHIR_PERSONAL_MEMORY_CHAT_EXTRA_BODY`: JSON objects merged into those requests' `extra_body` (e.g. `{"chat_template_kwargs":{"enable_thinking":false}}`). The setting wins over model-profile extras and `disable_reasoning`. A value that is not a JSON object fails at settings load and names the env var.
- `MENHIR_PERSONAL_MEMORY_CHAT_TIMEOUT_S`: per-request timeout for the personal-memory chat (0, the default, keeps the 30 s `DEFAULT_REQUEST_TIMEOUT_S`). A local model at ~20 tok/s needs minutes per lane call.
- Tests: `tests/test_local_model_routing_settings.py`.

`.agent/workflows/run_and_test.md` gains the owner's standing benchmark rule: run as parallel as the system can handle within reason (every namespace of a staged fixture at once), and paid runs under $0.25 need no go-ahead when a cost monitor with a manual ceiling covers them.

`uv.lock` upgrades five dependencies with security fixes. The no-publish release image for 9abaa3d1 failed its vulnerability policy on authlib GHSA-6v38-4h7w-rj9h (Critical, published 2026-10-27) and on CPython 3.12.14 in the pinned base (CVE-2026-19445, Critical).

- authlib 1.7.2 to 1.9.1 (also GHSA-8m4g, GHSA-7vr2 High); fastmcp and fastmcp-slim 3.4.4 to 3.4.11 (GHSA-7xgj-8392-5q4r); opentelemetry-api 1.43.0 to 1.45.2 (CVE-2026-114603); dnspython 2.8.0 to 2.9.1 (GHSA-45c3, High). `pyproject.toml` ranges are unchanged.
- Release image base: `python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159` (Debian 13.7, Python 3.12.16, no Critical findings). Its High findings are 14 Debian OS-package CVEs that Debian marks won't-fix.

Enrichment status of a verbatim-skipped episode follows its evidence projection. A client episode whose text its turn's projection extracts is set READY (`verbatim_skipped`) without extraction while that projection may still be PENDING or ENRICHING, so `get_enrichment_status(wait=True)` could return READY before anything was extracted (E2E `test_e2e_09_scalar_binding_repair` failed on Windows at 9abaa3d1).

- `domain/verbatim_skip_status.py`: `effective_processing_row` reports such a client as the projection's progress while the projection is unfinished, READY with the projection's enriched episode and touch counts once it is READY, and PENDING (`verbatim_skip_projection_lost`) while a FAILED or deleted projection waits for `reenable_verbatim_skips`.
- `fetch_episode_processing` also returns `extraction_skipped_for` and `skip_projection`; its raw state is unchanged, so lease fences, enqueue/requeue checks and `force_release_lease` still see the client's own row.
- Status and wait readers use the effective row: `get_enrichment_status`, `watch_enrichment` and `add_memory_and_track` (MCP wait loop), `get_episode_trace`, `wait_for_episode_processing` (REST `POST /memory?wait=true`, `ingest_episode`) and recall's pending-episode wait. `list_enrichment_queue`, the explorer and READY counts still list the client row as READY.
- Tests: `tests/test_verbatim_skip_status.py`; `tests/test_verbatim_skip_live.py` gains the status read against Neo4j.

`deploy/build_release_image.py --mode verify` works on a Docker host with the containerd image store (Docker 29 default). There `docker image inspect` reports the manifest digest as the image ID and renders the config without the classic store's empty legacy fields, so a correct bundle failed with "loaded image ID does not match validation identity" (E2E-6 container lane, 7030e78f). A loaded ID that is not the recorded config digest is now accepted only when it is the digest of a manifest in the archive's OCI index whose config is the recorded image ID, with the manifest blob hash-checked. Its loaded config must then equal the archive's hash-checked config blob. The classic path still requires the recorded config hash. Tests: `tests/test_build_release_image.py`.

## 2026-10-29 - Anchored-time render removed

`MENHIR_ANCHORED_TIME_RENDER` (default off) showed each fact's persisted anchored-time contract as its event time in recall, context and timeline. Paired A/B on a resolver-on graph of 211 LongMemEval items (78 knowledge-update, 133 temporal-reasoning): off 198/211, on 198/211, flips +4/-4, with render text in 169 contexts (#400). It is removed; the code is kept on `archive/anchored-time-render-2026-10-29`. The anchored-time resolver and its `time_*` edge properties are unchanged.

- Deleted `domain/event_time.py`. `TemporalFact.event_time`, `TimelineFact.event_time` and the matching REST response fields are gone; with the flag off they were always unset and never emitted.
- `infrastructure/cypher.py`: `FACT_TEMPORAL_FIELDS` no longer projects the nine `time_*` contract columns, which only the renderer read.
- `infrastructure/memory_queries.py`, `memory_graph_adapter.py`, `services/timeline_service.py`, `core/backend_runtime_data_ops.py`: the timeline `event_time` parameter is gone; the query is the former flag-off text.
- `services/recall_policies.py`, `recall_pipeline.py`, `context_builder.py`, `mcp/formatters.py`, `explorer/recall_lab.py`: the render branches are gone; flag-off output is unchanged.
- Settings: `anchored_time_render_enabled` and `RetrievalTuning.enable_anchored_time_render` removed; both names are in `feature_flags.RETIRED`. `.env.example` and `.agent/default-off-features.md` drop the flag.
- Tests: deleted `tests/test_anchored_time_render.py`, `test_anchored_time_render_review.py`, `test_anchored_time_render_review_r2.py`, and the render cases in `test_anchored_time_state_start.py` and `test_anchored_time_attach_hook.py`. `tests/test_feature_flag_registry.py` checks the retirement.
- `CHANGELOG-archive.md`: the oldest dated entry moved there (10-entry limit).

## 2026-10-28 - Context todos are scoped to the caller's namespace and appear again

`build_context` adds up to 3 keyword-matched open todos ("Related open TODOs"). That search never ran: it passed a Cypher parameter named `query`, which collides with `session.run(query, **params)` in `Neo4jClient.execute`, and the raised TypeError was swallowed, so the section was always empty. It also had no namespace filter, so once fixed it would have shown other namespaces' todos (#401).

- `infrastructure/todo_repository.py`: `search_by_query` takes `namespace` and keeps only the caller's namespace plus the default bucket (`None` stays unrestricted), the rule `list_todos` and `get_todo` use. The filter runs in Python like `todo_supersession`'s, so there is no new hand-written tenancy predicate (CF-127 ratchet). Scoped searches read up to 200 matches before filtering. The search parameter is renamed `query_text`.
- `infrastructure/memory_graph_adapter.py`: `list_todos_matching_query` forwards `namespace`.
- `services/context_builder.py`: `build_context` passes its `namespace` to the todo search. REST `/api/context`, the MCP `build_context` tool and the hook now show matching todos.
- `core/backend_runtime_admin_ops.py`: `close_todo` and `delete_todo` call `_require_own_todo`, as supersede/resolve/reopen/link already did. Through `/api/internal/backend/{op}` a client pinned to one namespace could close or delete another namespace's todo by uuid (the MCP `close_todo` tool already checked; the internal ops did not). Unpinned callers are unchanged. Test: new `tests/core/test_todo_close_delete_ownership.py`.
- Tests: new `tests/test_context_todo_namespace_live.py` (online: namespaces A, B and default; scoped to A shows A and default, never B). `tests/test_todo.py`: namespace scoping tests, and the existing parameter test asserts `query_text` and no `query` key. `tests/test_context_builder.py`: the namespace reaches the todo search.
- `CHANGELOG-archive.md`: the oldest dated entry moved there (10-entry limit).

## 2026-10-26 - Episodes over ~8 KB can be written again

Neo4j cannot index a property value over about 8 KB, and `episodic_content_idx` (a RANGE index on `:Episodic(content)`, added 2026-08-18) made every longer episode fail to write; an LME build died on a 9,838-byte episode. Nothing seeks that index any more (its content prefix scan is gone, and text search uses Graphiti's FULLTEXT `episode_content`).

- `infrastructure/schema.py`: the index is no longer created; `RETIRED_INDEXES` lists it and `get_retired_index_queries()` drops it (`DROP INDEX ... IF EXISTS`).
- `infrastructure/memory_graph_adapter.py`: `retire_obsolete_indexes()` runs those drops and returns failures.
- `core/bootstrap.py`: `prepare_memory_runtime` runs the drops on every writer start, before the readiness gate, because phase-one bootstrap is skipped on any install whose required indexes are online (every existing graph). A failed drop is logged and reported as `retired_index_failures`; startup continues. Candidate-readonly startup does not drop.
- Tests: new `tests/test_retired_content_index.py` (unit, plus an online test that reproduces the failed write with the old index and passes after the drop). `tests/test_degraded_startup.py`: its fake adapter gains the new method.
- `CHANGELOG-archive.md`: the oldest dated entry moved there (10-entry limit).

## 2026-10-25 - Fact said time drops the Neo4j zone id; freshness A/B numbers corrected

- `services/recall_policies.py`: `said_at` drops a trailing zone id (`2023-11-30T20:25:00Z[UTC]` -> `2023-11-30T20:25:00Z`), as `domain/event_time.py` does for event times. Test: `tests/test_fact_said_time.py`.
- `CHANGELOG.md`: the freshness gate entry quoted 0.746 for both fixes, measured with the first, broader gate; as shipped it is 0.738 (re-measured).
- `CHANGELOG-archive.md`: the oldest dated entry moved there (10-entry limit).

## 2026-10-25 - View freshness gate and fact statement time, both on by default

o500 (#168): a View kept leading with a stale value when the newer statement was a same-slot occurrence the fold ignores, and fact lines carried only event time, so a later statement about an earlier event read as older. Recall-only o500 A/B (one run per arm): both off 0.712, said time 0.738 (+0.026, paired 95% CI +0.002 to +0.048). A first gate version also demoted on newer statements in other slots of the same subject; E2E-17 showed this is wrong (a newer book count demoted the coin count), and on o500 only 1 of its 15 demotions changed an answer (a win, from a same-slot occurrence), so the shipped gate keeps only the same-slot rule. Re-measured as shipped: gate alone 0.714, gate and said time 0.738; the gate fired once in 500 questions (that win, no losses).

- `MENHIR_PERSONAL_MEMORY_SCALAR_VIEW_FRESHNESS_GATE` (new, on; requires scalar view authority): `domain/scalar_view_freshness.py` (new) finds occurrences in the verdict's exact slot with a later `valid_at`. `services/recall_pipeline.py`: a current (not counted) View or expiry verdict with one is advisory instead of leading; `has_foundation` is unchanged and the audit records `stale_by`. Hits kept out of the ranked list still count; occurrences reach recall only with the counting lane on.
- `MENHIR_FRONTIER_FACT_SAID_TIME` (new, on): fact queries (`infrastructure/cypher.py`, `infrastructure/memory_queries.py`) read the edge `reference_time` as `said_at`; with the flag on, `TemporalFact.said_at`, the API item (`api/routes_support.py`, `mcp/formatters.py`) and the context line (`services/context_builder.py`: `<happened> | said <date> | <fact>`) carry it.
- `domain/retrieval_tuning.py`, `config/settings_model.py`, `config/feature_flags.py`, `.env.example`: the two settings; the shipped settings default on, the `RetrievalTuningConfig` engine defaults stay off.
- `docs/agreement-settings.md`, `tests/test_shipped_agreement_profile.py`: the freshness gate in the shipped profile.
- Tests: new `tests/test_scalar_view_freshness.py`, `tests/test_fact_said_time.py`.
- `CHANGELOG-archive.md`: the oldest dated entry moved there (10-entry limit).

## 2026-10-25 - Scalar verdict gate on by default; observation recall gated by default

On o500 the scalar lane lost to lanes-off (0.618 vs 0.686): off-topic verdicts and raw observation quotes took the slots of answer-bearing memories (#168). With both changes, counted-rw scores 0.694 (lanes-off 0.686; parity, not yet a significant gain).

- `config/settings_model.py`: `MENHIR_PERSONAL_MEMORY_SCALAR_VERDICT_MIN_SIMILARITY` defaults to 0.675 (raw cosine 0.35, #300's bench value), was 0 (off).
- `MENHIR_PERSONAL_MEMORY_SCALAR_OBSERVATION_RECALL` (new; `gated` default, `all`, `off`): which raw observations enter the ranked list. `gated` keeps those at or above the verdict gate; `all` is the old behavior; `off` keeps none. Slots still feed the authority and history lanes, and a skipped observation still resolves the query subject (G17).
- `domain/retrieval_tuning.py`, `services/recall_pipeline.py`: the mode, validated to the three values.
- `.env.example`, `docs/agreement-settings.md`, `tests/test_shipped_agreement_profile.py`: the new default and setting. `tests/test_scalar_verdict_min_similarity.py`: default assertion. `tests/test_scalar_observation_recall.py` (new).
- `CHANGELOG-archive.md`: the oldest dated entry moved there (10-entry limit).

## 2026-10-24 - Agent episodes cannot supersede user-stated facts; Graphiti fork 0.31.2.post1

For agent-written memories (#168, plan `menhir-agent-memory-writer-plan-2026-10-23` P1).

- `pyproject.toml`, `uv.lock`: `archolith-graphiti-core==0.31.2.post1` (upstream Graphiti 0.31.2 plus the fork's hooks, including the new `EdgeInvalidationHook`); pins, docs and release checks updated.
- `infrastructure/graphiti_edge_invalidation.py` (new), `infrastructure/graphiti_client.py`: `MenhirEdgeInvalidationHook` is always installed. Information whose source is not in `GATE_APPROVED_HUMAN_SOURCES` never expires or truncates a stored edge whose stored `r.source` is human; the authority is the cause edge's source (its stored source, else this call's `source_description`, bound per `add_episode` call in a ContextVar). A human cause may still supersede anything. Lookup errors keep the edge (fail closed). Startup refuses a fork without the seam.
- `r.source` now survives duplicate resolution: `source` is always in `preserved_edge_attributes`. Before, a paraphrased restatement cleared the stored edge's attributes and the full-replace save dropped `r.source`, so stamping gave the edge to the restating source.
- A kept contradiction is written after a successful `add_episode` as an `:EdgeInvalidationConflict` record (`status: 'unresolved'`, one per kept/cause edge pair; a repeat bumps `seen_count` and never reopens a resolved record). Entity nodes and the entity conflict groups are untouched. These records are not yet listed by `list_conflicts`.
- Known gap (fork): an edge whose own window is inverted or empty is expired by its own end without asking the hook.
- Tests (new): `tests/test_edge_invalidation_guard.py`, `tests/test_edge_invalidation_guard_online.py`, `tests/test_edge_source_preserved_live.py`. Changed for 0.31.2: test doubles that now receive `query_vector` / `identity_properties` / `max_tokens`, the preserved-attributes expectation in `tests/test_anchored_time_restatement.py`, the restated-attributes assertion in `tests/test_anchored_time_expiry_live.py`, the timeout allow-list, and the `ScoredMemory` field set (adds `provenance`, missed in #375).
- `CHANGELOG-archive.md`: the oldest former current entry moved there (10-entry limit).

## 2026-10-23 - Recall results say who said them; scalar view authority defaults on

For agent-written memories (#168, plan `menhir-agent-memory-writer-plan-2026-10-23` P1b and P2).

- `domain/recall_provenance.py` (new), `domain/recall.py`, `infrastructure/memory_queries.py`, `infrastructure/memory_graph_adapter.py`, `services/recall_pipeline.py`: each Entity, fact-edge and pending-episode result carries `provenance` (`said_by` user / agent / mixed / unknown, `sources`, `first_seen_at`, up to 5 `turn_evidence_ids`). One batched, namespace-scoped query per recall (`fetch_result_provenance`) classifies every contributing episode by its source against `GATE_APPROVED_HUMAN_SOURCES`; best-effort, so a failure leaves it unset. View, history and observation items, nodes with no contributing episode, and verb-facet facts appended later carry none.
- `mcp/formatters.py`, `services/context_builder.py`, `api/routes.py`, `api/routes_support.py`: non-user items get a label (`agent-recorded`, `user + agent`, `provenance unknown`) and the MCP `provenance` key; output for user-stated items and items without provenance is unchanged. The same rule applies to REST `/recall`, `recall_context_memories` and `memory://search`. The receipt source wins over Graphiti's placeholder `message` source; hub-entity turn ids are bounded to the earliest 5 episodes with a 10s query timeout.
- Tests (new): `tests/test_recall_provenance.py`, `tests/test_recall_provenance_pipeline.py`, `tests/test_recall_provenance_rendering.py`, `tests/test_result_provenance_online.py` (online).

- `config/settings_model.py`, `config/feature_flags.py`, `.env.example`: `personal_memory_scalar_view_authority_enabled` defaults to `true` (owner decision 2026-10-23, #168). `config/authority_gates.py` still applies it only while `personal_memory_scalar_state_enabled` is on, and the lane stays off by default, so a default install behaves as before; a deployment that turns the lane on now gets View authority without a second flag. Collapse, echo-drop and observation-dedup stay off. Opt out with `MENHIR_PERSONAL_MEMORY_SCALAR_VIEW_AUTHORITY_ENABLED=false`.
- `docs/agreement-settings.md`, `docs/personal-memory-readiness.md`, `src/menhir/domain/retrieval_tuning.py`, `.agent/default-off-features.md`, `.agent/plans/menhir-scalar-default-enablement-plan.md`: defaults and notes updated. `RecallService`'s own dataclass default stays `False`; bootstrap passes the effective gate.
- Tests: new upgrade test in `tests/test_release_config_upgrade.py` (unset versus pinned) and a default-wiring test in `tests/test_authority_requires_lane.py`. Changed: `DEFAULT_ON` in `tests/test_release_config_upgrade.py` and the shipped value in `tests/test_shipped_agreement_profile.py`.
- `CHANGELOG-archive.md`: the oldest former current entry moved there (10-entry limit).

## 2026-10-22 - Idempotent episode submit; enrichment leases renew up to a 3-hour ceiling

For resumable LME ingest (#168). A client that retries a submit after a timeout no longer creates a duplicate episode, and long enrichment no longer loses its lease at 900 s.

- Idempotent submit (`domain/ingest.py`, `services/ingest_intake.py`, `infrastructure/episode_lifecycle.py`, `infrastructure/schema.py`, `api/routes.py`, `api/routes_support.py`, `core/backend_*`):
  - `POST /memory` accepts an optional `idempotency_key` (1-256 chars), scoped to the normalized namespace.
  - The episode stores a digest of the key plus a request digest: content, diff, source, flagged, bootstrap scope, occurred_at, role, turn evidence and user statement. Session and user are excluded because the route mints a fresh session when the caller names none.
  - New uniqueness constraint `episodic_ingest_key_unique`.
  - Same key and same request: returns the first episode with `idempotent_replay=true` and its current `processing_state`, and writes nothing.
  - Same key with a different request: returns 409, or 400 over the internal `/backend` dispatch.
  - A lost create race re-reads the winner.
  - Without a key, behavior is unchanged.
- Lease renewal (`services/ingest_worker.py`, `infrastructure/episode_stamping.py`, `services/ingest_service.py`):
  - The 5 s processing heartbeat now extends `processing_lease_expires_at` by the lease length while the claim is younger than `max_enrichment_seconds` (10800).
  - Renewal is fenced on ENRICHING, the owner and the claim instant.
  - The heartbeat loop stops when the fence reports the attempt lost, and survives transient driver errors.
  - The worker bounds the enrichment body with the same ceiling. Exceeding it raises `EnrichmentDeadlineExceeded` (`enrichment_deadline_exceeded`, manual review).
- Ownership fences (`infrastructure/episode_lifecycle.py`, `services/enrichment_steps.py`): `mark_episode_ready` and `mark_episode_failed` also match the claim instant when it is given, so a stale attempt from the same process cannot finish a newer claim.
- `infrastructure/memory_queries.py`: deleting an unfinished episode also removes its ingest key and request digest.
- Tests:
  - New: `tests/test_idempotent_episode_submit.py`, `tests/test_heartbeat_lease_renewal.py` and `tests/test_attempt_ownership_fences.py`, each with a `_live` variant.
  - Changed test stubs (signature only, adding `claim_started_at`): `tests/conftest.py`, `tests/test_services_pipeline.py`, `tests/test_verbatim_skip_worker.py`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-21 - Lazy scalar and event schema activation survives concurrent first use

In the LME pilot, 3 of 30 concurrent first `POST /api/phase3/run` calls on a fresh graph returned 500 with `Neo.ClientError.Schema.EquivalentSchemaRuleAlreadyExists`. Neo4j 5 raises it when two transactions create the same rule at once, even with `IF NOT EXISTS`.

- `infrastructure/schema_ddl.py` (new):
  - `execute_schema_statement` treats only `EquivalentSchemaRuleAlreadyExists` as success. Name or schema conflicts and every other error still raise.
  - `await_schema_online` waits, bounded at 60 s per rule, for the named rules to come ONLINE. A timeout propagates.
- `infrastructure/typed_assertion_reconciliation.py` (`activate_scalar_state`), `infrastructure/typed_event_repository.py` (`activate`):
  - Run their DDL through the helper.
  - Then wait only for the rules they created. Otherwise a caller that lost the race could see the winner's index still POPULATING and fail the scalar ONLINE check.
  - Unrelated indexes are not awaited.
- Tests: new `tests/infrastructure/test_lazy_schema_activation_race.py`.
  - Offline: the fake-driver race, the codes that are re-raised, and the await order and timeout.
  - Online: 16 concurrent `ensure_scalar_state_activated` plus 16 event activations on a fresh schema, 3 rounds. It fails without the fix.
- Changed test: `test_activate_runs_idempotent_ddl` in `tests/test_typed_event_repository.py` now separates the `CALL db.awaitIndex` waits from the DDL statements it checks.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-21 - POST /api/phase3/run reports lanes that failed

In the LME pilot a counting namespace failed inside the pass (a provider 500), yet the request returned 200 with nothing marking it failed, so the bench recorded it as done.

- `api/routes_support.py`, `api/routes_handlers.py`: `Phase3RunResponse` gains `ok` (false when any lane failed closed for the namespace) and `failed_lanes` (lane, namespace, failed count). The status stays 200 and the existing counters are unchanged.
- `services/lane_outcomes.py`: new `failed_lanes()` reads each lane's failed counter; the scalar lane now has one.
- `services/scalar_consolidation.py`: when scalar-state activation is refused, `scalar_namespaces_failed` counts the scalar targets. Before, the lane was skipped with only a log warning, the same way the event lane already reports its activation refusal.
- Tests: new `tests/test_phase3_run_lane_failure.py`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-21 - E2E work root is always absolute; dev group installs build

- `tests/e2e/conftest.py`, `tests/e2e/_harness/config.py`: `MENHIR_E2E_WORK_ROOT` is resolved to an absolute path. A relative root broke E2E-20's upgrade step, where pip runs from another cwd and could not find the candidate wheel.
- `pyproject.toml`, `uv.lock`: the `dev` group adds `build` (the wheel frontend E2E-19/20 use; CI already installs it), so `uv sync` is enough for a local E2E run. The relock also adds platform markers to `secretstorage`'s dependencies.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-21 - Default the inferred self tier to enforce

- `config/settings_model.py`, `config/feature_flags.py`, `.env.example`: `inferred_self_mode` defaults to `enforce` (owner decision for #343). Installs that leave it unset, fresh or upgraded, bind what agent-written memories say about the user to the inferred self (`user-inferred`) instead of a new "user" node, and recall reads both self tiers; pin `off` to opt out. An unrecognized value still falls back to `off`.
- `cli/bootstrap.py`: the hook CLI's `RecallService` now receives the mode, so hook-injected context reads the same tiers as backend recall (it ignored the inferred tier before).
- Existing "user" forks created before the upgrade stay where they are; `scripts/report_self_forks.py` lists them and consolidation stays blocked.
- E2E-19 runs `two_tier_self` on the shipped defaults; its opt-out step also pins `MENHIR_INFERRED_SELF_MODE=off`.
- `.agent/default-off-features.md`: the mode moves to a "graduated to default-on" section.
- Tests: new upgrade test in `tests/test_release_config_upgrade.py` for unset versus pinned modes. Changed: `tests/e2e/test_e2e_19_fresh_install.py` (default-on expectations and opt-out pin).
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-14 - Scan release archives from private output directories

- `deploy/build_release_image.py`: bind only the public image archive into each scanner, keeping private parent directories and sibling artifacts inaccessible.
- `tests/test_build_release_image.py`: require the archive-only read-only bind for both Syft and Grype.
- `.agent/reviews/menhir-release-container-audit-2026-10-14.md`, `.agent/plans/menhir-168-phase0-baseline-contract.md`: record the real unpublished image/fork checks, scanner reproduction, upstream-base scan refusal and remaining #168/#123 gates. Runtime defaults are unchanged.

## 2026-10-21 - Make OAuth JWKS-fetch 503s diagnosable

- Ported from 0847c6e on `refactor/file-size-refactor`. Diagnostics only; no auth outcome changes.
- `api/oauth.py`: a failed JWKS fetch logs `OAuth JWKS fetch failed` with the failure kind, the message (JWKS URI redacted to scheme://host/path), elapsed seconds, timeout, `force_refresh` and whether keys were cached; a payload with no `keys` list logs as `MalformedJWKS`. Process-wide `JWKS_REFRESH_STATS` counts failures.
- `api/auth.py`: an OAuth `server_error` 503 logs the request id the client receives, the path, the detail and the cause's type.
- `api/production_routes.py`: `/readyz` adds an `oauth_jwks` block (`refresh_failures`, `last_failure_at`, `last_failure_kind`), per process and never affecting readiness.
- `docs/runbooks/oauth-remote-mcp-checklist.md`: failure-mode row for the 503. The original `deploy/RUNBOOK.md` section was deployment-specific, and that file no longer lives in this repo.
- Tests: new `tests/test_oauth_jwks_diagnostics.py`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-13 - Assess Anthropic Scion as prior art for revision intelligence

- `docs/research/prior-art/anthropic-scion-source-control-comparison.md`: dated comparison of Anthropic's proprietary Scion, its open-source status, Git-compatible alternatives, Menhir overlap and risks; no VCS replacement proposed.
- `.agent/plans/backlog/menhir-scion-exploration-2026-10-13.md`: proposed gated inventory, benchmark and limited-spike plan for Git revision metadata and content-addressed sync, with proof obligations and stop conditions.
- `docs/research/prior-art/README.md`, `docs/research/README.md`, `.agent/plans/backlog/README.md`: route the research and plan in canonical indexes.
- `CHANGELOG-archive.md`: retain the oldest dated current entry.

## 2026-09-24 - explicit staging is a Beacon guardrail

The rule was only in `.agent/maintenance.md` and the startup list, so agents working from Beacon
missed it: in the Beacon agent-task evaluation, two plans for archiving a Menhir plan proposed
`git add -A -- <paths>`.

- `AGENTS.md`: a new `<!-- beacon:guardrail id=explicit-staging severity=medium -->` bullet, "Stage
  files explicitly by path; never `git add .` or `git add -A`. Leave unrelated changes unstaged.",
  after the existing implementation rules (no existing line moves). Checked locally: `beacon build`
  serves it as the guardrail `explicit-staging`.
- `CHANGELOG-archive.md`: the oldest 2026-09-17 entry moved there (10-entry limit).

## 2026-10-21 - Split 27 oversized modules that main has not changed since the file-size branch

- Ports part of `refactor/file-size-refactor` (2802ebb): only the 27 originals whose pre-split text is identical to main's. Each keeps its name and re-exports what moved, so no import site changes; moved code lives in 87 new sibling modules. 16 `src/menhir` modules (`api/oauth_authorize`, `cli`, `core/runtime_preflight`, `domain/{artifact_reconciliation,projection_coverage,scalar_dependency_evidence}`, `explorer/{extraction_lab,recall_packet_prototype}`, `infrastructure/{evidence_publication_intents,graph_operations,projection_lifecycle_repository}`, `infrastructure/telemetry/{event_store,lifecycle_store,recall_store}`, `snapshot/{protocol,receive}`), 6 services (`correlation_service`, `deterministic_scalar_extractor`, `metric_write_coordinator`, `research_scalar_isolated_adapter`, `saga_reconcile_dispatcher`, `structural_scalar_composer`) and 5 scripts.
- Every top-level definition of main's originals appears unchanged (AST-equal) in the split, except class bodies that became mixin bases (each method unchanged), `__all__` additions, and lookups routed through the original module so existing monkeypatch seams still apply. Extracted Cypher constants equal the original inline queries.
- Fixes two defects in the branch's split: `EvidencePublicationIntentRepository` regains `@dataclass(frozen=True)` (its constructor was lost), and `telemetry/recall_store.py` keeps its module `logger`.
- Not ported: the 75 other split targets (changed on main since, or no longer present); they need a fresh split.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-21 - Two-tier self identity: an inferred user tier behind MENHIR_INFERRED_SELF_MODE

- New setting `MENHIR_INFERRED_SELF_MODE` (`off` default, `observe`, `enforce`; unrecognized falls back to `off`). With `enforce`, an episode that cannot reach the anchored speaker marker (agent-written memories, agent-quoted user statements) is offered a Menhir-allocated `MenhirInferredUser_` marker, and what the model attaches to it lands on one inferred self per namespace (`user-inferred`, `entity_role=inferred_self`, `self_tier=inferred`, never `is_self`) instead of a new ordinary "user" node (#343). `observe` records what would have been offered and binds nothing.
- `domain/self_identity.py`, `infrastructure/self_binding.py`, `infrastructure/graphiti_extraction_policy.py`: inferred uuid, envelope and offer gate; `bind_inferred_self` with full rollback; one marker per prompt, never alongside the anchored marker; foreign or duplicate markers are quarantined; a marker prefix already present in the episode text withdraws the offer. Under `enforce`, an `agent_quoted` evidence projection no longer binds to the anchored self (with the mode `off` that path is unchanged).
- `infrastructure/graphiti_resolution_policy.py`, `infrastructure/correlation_queries.py`, `domain/merge_eligibility.py`, `infrastructure/episode_lifecycle.py`: the inferred node is never a dedup candidate, never merges in either direction, and is not reported as a self fork. `link_self_tiers` draws a fact-less `INFERRED_VIEW_OF` edge from the anchored self to the inferred self.
- Recall (`services/recall_pipeline.py`, `services/recall_policies.py`, `mcp/formatters.py`): with the mode on, first-person queries admit the inferred self to the View gate (event-history authority stays anchored-only), self entities carry `self_tier`, and an inferred fact whose near-duplicate is visible on the anchored self is dropped from that result, with the anchored fact marked `corroborated`.
- Ingest (`services/ingest_worker.py`, `services/ingest_queue.py`, `infrastructure/episode_lifecycle.py`, `infrastructure/schema.py`): under `enforce`, a client episode whose text is exactly its single admitted turn's text finishes READY without extraction while that turn's projection is not FAILED (`extraction_skipped_for`); if the projection fails or is deleted, lease recovery (on every pass, whatever the mode) and the projection's own failure path return the client to PENDING, once (`verbatim_skip_revoked`). New index `episodic_extraction_skipped_for_idx`.
- `scripts/report_self_forks.py`: read-only per-fork review report (facts, source episodes) and an approval manifest template, all unapproved. Folding approved forks into the inferred tier stays blocked until a journaled consolidation tool exists.
- E2E-19 gains `two_tier_self` on a backend opted into `enforce`; the deterministic provider answers the inferred marker for one agent-written fixture sentence.
- `.agent/default-off-features.md`: lists the new mode.
- Tests: new `tests/test_inferred_self_tier.py`, `tests/test_inferred_self_tier_live.py`, `tests/test_inferred_self_recall.py`, `tests/test_verbatim_skip_worker.py`, `tests/test_verbatim_skip_live.py`, `tests/test_report_self_forks_live.py`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-21 - Fresh-install and checkout-config E2E lanes; state-dir .env fallback

- `env_file.py`: `resolve_env_file` falls back to `state_dir()/.env` after `ENV_FILE` and `./.env`, so a wheel install configured by `menhir setup` reads its settings from any cwd (`menhir serve` and the stdio bridge included). `docs/post-install.md` states the order.
- `tests/e2e/_harness/features.py`: every flag default comes from `menhir.config.feature_flags.FEATURES` by env var, and the Warden gate, contradiction interrupt and source memories are registered. `mvp_default` now matches shipped defaults, so explorer, the experience counter and detailed revisions run on there.
- New lane E2E-19 (`tests/e2e/test_e2e_19_fresh_install.py`, harness `tests/e2e/_harness/fresh_install.py`, #168 item 59): a fresh wheel install on shipped defaults (temp HOME, no `ENV_FILE`, no benchmark mode or flags) through setup, `menhir up`, the README client, ingest, Warden-gated recall, correction, restart, opt-out and restore, and canonical-self binding: an admitted first-person user turn binds to the canonical self node under the default `enforce` (fact rewritten to `user`, no speaker marker left) and does not under `off`. The deterministic provider (`tests/e2e/_harness/providers.py`) answers the speaker marker for that fixture sentence only; `MENHIR_E2E_CHAT_BASE_URL`/`MENHIR_E2E_CHAT_MODEL` send chat to a real model for a manual pass.
- New lane E2E-20 (`tests/e2e/test_e2e_20_checkout_config.py`, #168 item 60): `setup --repo` copies `.env.example` with every flag commented, the template's documented defaults equal the code's, checkout and state-dir configs resolve to the same settings, and an upgrade from the v0.2.3 release wheel (downloaded, digest pinned) keeps the `.env` byte-identical through a setup rerun, apart from setup filling blank local URL/model keys with their defaults, while unset flags take the new defaults and pinned ones hold.
- `.env.example`: `MENHIR_PERSONAL_MEMORY_CONSOLIDATION_AUDIT_ENABLED` gets its own commented default (`false`). Its only mention was wrapped prose that read as a commented `=true.` default, which E2E-20 caught.
- `tests/e2e/_harness/ci_evidence_gate.py`: both lanes are required.
- Tests: new `tests/test_env_file_state_dir_fallback.py`. Changed: `test_resolve_env_file_prefers_ENV_FILE_then_cwd` in `tests/test_env_file_and_neo4j_probe.py` pins an empty `MENHIR_STATE_DIR` so a developer's `~/.menhir/.env` cannot satisfy its None case.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-20 - Turn the Warden gate and its contradiction guard on by default

- `config/settings_model.py`, `config/feature_flags.py`, `domain/retrieval_tuning.py`, `.env.example`: `frontier_warden_gate` and `frontier_contradiction_interrupt` default true (#173). Installs that leave them unset, fresh or upgraded, get scope and Oracle admission and the contradiction interrupt on recall; set either to false to opt out.
- The belief gate stays opt-in. It marks an Entity superseded when any of its fact edges expired; with git, test or log evidence that scores as a conflict, and the contradiction guard then refuses the entity under the current lens, including for history questions the Warden's lens reads as current. Follow-up: #350.
- The evidence anchor stays opt-in, and `RetrievalTuningConfig.enable_evidence_anchor` now defaults false to match the setting (it was true). It reads provenance from the client label, so it refuses ordinary conversation; reimplementation is #349.
- `explorer/recall_lab.py`: `RecallLabTuning` follows the new defaults; arms D-H pin their guards explicitly so their meaning does not change (D stays the strict profile with the anchor on).
- Verifier sync is not a Warden and stays opt-in.
- `.agent/default-off-features.md`: the two settings move to a "graduated to default-on" section; the belief-gate row records why it stays opt-in; the evidence-anchor row cites #349.
- Tests: `tests/test_settings.py`, `tests/test_release_config_upgrade.py` and `tests/test_recall_service.py` assert the new defaults; new tests that each Warden default opts out through its env var, and that default recall keeps a git-backed entity with one expired fact edge (the belief gate refuses it). Tests that relied on the old defaults now pin them explicitly: `tests/test_recall_service.py`, `tests/test_warden_execution_status.py` (which also checks that default recall is `applied` without the anchor), `tests/test_warden_verifier_interactions.py` and `tests/test_git_staleness_recall_e2e.py`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-20 - Default canonical-self binding to enforce

- `config/settings_model.py`, `config/feature_flags.py`, `.env.example`: `canonical_self_binding_mode` defaults to `enforce` (owner decision for #169). Installs that leave it unset, fresh or upgraded, now bind declared user subjects to the canonical self; pin `off` to opt out. An unrecognized value still falls back to `off`.
- Existing same-named "user" forks are left in place and logged as `SELF_FORKS_REQUIRE_MIGRATION`; there is still no consolidation tool. Turning `enforce` back to `off` is safe while no consolidation has run.
- Known cost: agent-written memories that repeat user facts store them on a separate "user" entity, so recall can return both (#343).
- `.agent/workflows/canonical-self-migration-runbook.md`, `.agent/default-off-features.md`: record the new default; the runbook's activation canary applies to the first deploy that picks it up.
- Tests: `tests/test_self_binding.py` and `tests/test_release_config_upgrade.py` assert the new default; new upgrade test for unset versus pinned modes.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-20 - Turn Oracle ranking and the intent lens on and remove their flags

- `domain/retrieval_tuning.py`: `enable_oracle_ranking` and `enable_intent_lens` default true. They stay per-request knobs for Recall Lab comparisons; there is no deployment flag.
- `config/settings_model.py`, `config/feature_flags.py`, `.env.example`: remove `frontier_oracle_ranking` / `MENHIR_FRONTIER_ORACLE_RANKING` and `frontier_intent_lens` / `MENHIR_FRONTIER_INTENT_LENS`; both are listed in `RETIRED`. A deployment that still sets them gets the new default.
- `services/assertion_pipeline.py`: score ties keep the caller's order instead of candidate-id order, so an oracle outage (every oracle neutral) leaves recall order unchanged.
- `services/recall_pipeline.py`: the frontier only writes the Warden receipt when a guard is configured, so default recall still reports `disabled` with no notice. With only the contradiction or currentness guard configured, the receipt now reads `computed_not_applied` (the chain runs because Oracle ranking does).
- `explorer/recall_lab.py`: the Production arm follows the new default; the facet-only arm turns Oracle ranking and the intent lens off explicitly.
- Tests: `tests/test_settings.py`, `tests/test_release_config_upgrade.py`, `tests/test_warden_safety_matrix.py`, `tests/test_recall_service.py` and `tests/e2e/_harness/features.py` updated for the new default; new tests for default recall's Warden receipt and for tie order.
- Evidence and follow-ups: #172; remaining AMA checks in #345; diversity gate stays opt-in (#344).
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-18 - Keep scalar View text out of the shared keyword index

- Scalar Views (`scalar_state`, `scalar_history`) are `:Entity` nodes, so their text sat in Graphiti's `node_name_and_summary` full-text index. Lucene weighs terms across the whole index, so every View version shifted the keyword ranks of ordinary entities in every namespace. In the LME counting A/B the 4R count pass added 16 of them and pushed a summary entity from keyword rank 5 to 7, below the 0.15 similarity floor, and the answer went from 5 to 4.
- `infrastructure/view_models.py`: new `ViewKind.keyword_indexed` (default true); false for `ScalarStateKind` and `ScalarHistoryKind`.
- `infrastructure/view_write_repository.py`: for those kinds `record()` writes the surface into `view_name` / `view_summary` and leaves `name` / `summary` empty, on create and on the authoritative refresh. `content` keeps the summary (it is not indexed). Other kinds are written as before.
- Readers return the moved text: `MEMORY_RETURN_FIELDS` and `ENTITY_METADATA_FIELDS` (`infrastructure/cypher.py`), `fetch_current_scalar_view_for_slot` (the name the authority lane renders), `list_views`, and the explorer's live scalar-state query.
- `infrastructure/schema.py`: scalar activation moves indexed text on existing scalar Views (pre-change nodes, or an older writer during a rolling deploy) into `view_name` / `view_summary`. Idempotent; newer text wins.
- Recall no longer finds scalar Views through keyword search. In the A/B outputs it never had: they reached answers only through the authority lane. Each View still counts toward its namespace's `group_id` term, which shifts every score in that namespace equally and leaves ranks alone.
- Tests: new `tests/test_scalar_view_keyword_index_live.py` (online; fails on the old writer). `tests/test_scalar_state_view.py`: two assertions moved from `name` to `view_name`, because they pinned where the surface is stored.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-15 - Add a counting lane that records single happenings after the scalar phase

- New flag `personal_memory_counting_enabled` (`MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED`), default off, requires scalar state. Plumbed through `config/feature_flags.py`, `config/settings_model.py`, `core/runtime.py`, `services/maintenance_scheduler.py`, `api/routes_handlers.py`, `api/routes_support.py` and `.env.example`.
- `services/counting_consolidation.py` (new): runs in `scheduler_tasks.consolidate_personal_memory` right after the scalar phase, sharing its call counter and budget, so counting goes without when the budget runs out. It stores `occurrence` claims only, with its own prompt and claim ordinal 1, so a counting claim never shares a head with a scalar claim on the same span. Each page's prompt lists the scalar claims already stored for those turns ("already captured"). Off: no calls, no counting watermark, no `counting_*` result keys or audit fields.
- `infrastructure/turn_evidence_repository.py` + adapter: own `:CountingConsolidationWatermark` cursor whose loader only returns turns at or before the scalar cursor for the scalar version in effect; no scalar cursor or another scalar version pauses counting. New bounded `scalar_claims_for_turns`. The label is added to every watermark wipe (namespace delete, merge/unmerge resets, scalar purge).
- `services/typed_scalar_rules.py`: lane parameters on `extract_typed_scalars_once` / `parse_scalar_row` (defaults keep the scalar lane unchanged); occurrence rows parsed with an importance; a planned, hypothetical or negated clause is dropped as `occurrence_not_happened`; the gate takes the majority importance among agreeing samples, ties to the higher level.
- `services/typed_scalar_service.py`: `perceive_and_persist` forwards the lane parameters. `typed_assertion_repair_repository.py` / `typed_scalar_persistence.py`: pending-binding repair keeps `importance`.
- `services/scalar_state_service.py`: a counted View (no anchor) now gets provenance edges: its occurrences as `CONTRIBUTED_TO`, absorbed ones as `SUPERSEDED_ANCHOR`. Stated Views are unchanged. Counted Views stay advisory in recall.
- Tests: new `tests/test_counting_extraction.py`, `tests/test_counting_consolidation.py`, `tests/test_counting_cursor_live.py` (online).
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-15 - Store single happenings as scalar occurrences and count them where no total was stated

- `domain/typed_assertion.py`: new operation `occurrence` (one happening on a `count` or `money` slot; value a positive integer or a positive amount) with an `importance` of `tracked`, `notable` or `routine`, kept out of every identity key. `OPERATIONS` is unchanged, so the scalar parser still drops an occurrence row; stored assertions validate against the new `ASSERTION_OPERATIONS`.
- `domain/scalar_state_fold.py`: a slot with no stated absolute folds its occurrences into a lower-bound value with `basis="counted"`. It materializes only when an applied occurrence is `tracked` or `notable` (else abstains `routine_only`). An occurrence from a turn that also gave the slot a delta is absorbed, so "three more times" is not counted twice. A slot with a stated absolute is unchanged: occurrences are neither contributors nor superseded anchors.
- `infrastructure/typed_assertion_models.py`, `typed_assertion_repair_repository.py`, `typed_assertion_write_repository.py`, `projection_coverage_repository.py`: persist and read `importance` (null for every non-occurrence, so existing nodes are written as before).
- `services/scalar_state_service.py`: a counted View's audit carries `scalar_basis`; stated Views' audit is unchanged.
- Nothing writes occurrences yet; the counting lane that will is a separate, flagged change (#170).
- Tests: new `tests/test_scalar_occurrence_fold.py`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-15 - Default the OpenAI chat model to gpt-6-luna

- `config/settings_model.py`: `openai_chat_model` defaults to `gpt-6-luna` (was `gpt-4o-mini`). It resolves to the existing gpt-6 profile (reasoning request shaping, extraction precision block, contained-edge pruning), the model the LongMemEval builds already run. Only OpenAI deployments with `OPENAI_CHAT_MODEL` unset or blank change; `chat_provider` still defaults to `local`.
- `cli/setup.py` reads that default, so `menhir setup --provider openai` now fills a blank chat model with `gpt-6-luna`; `.env.example` ships it too, with the Flex tier hint and the gpt-4o-mini floor. Existing `.env` values are never overwritten.
- Standard rates per 1M tokens: $0.10 in / $0.01 cached / $0.50 out (gpt-4o-mini: $0.15 / $0.075 / $0.60); Flex (`MENHIR_OPENAI_SERVICE_TIER=flex`) is half. It spends reasoning tokens, billed as output.
- Docs: `docs/post-install.md`, `docs/model-governance.md`.
- Tests: changed because they pinned the old default: the `openai` row of `test_provider_defaults_fill_blanks_without_overwriting_choices_or_opt_outs` and the openai branch of `test_provider_defaults_create_fresh_state_env` in `tests/test_cli_setup.py`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-15 - Say which kind of provider error a failed or retried LLM call hit

- `infrastructure/openai_rate_limit.py`: the 429 backoff warning names the kind (`flex_capacity` for Flex `resource_unavailable`, `rate_limit`, or `quota`) with the provider code and type, the retry hint and the request id. New `provider_error_code` builds a content-free label (`RateLimitError:429:resource_unavailable`, `APITimeoutError`), walking Graphiti's rewrap; provider fields are kept only in an identifier shape, and message text is never included. Neither helper raises.
- `infrastructure/observability.py`, `infrastructure/telemetry/recorders.py`, `infrastructure/telemetry/llm_usage_store.py`: a failed call's usage event carries that label into a new `llm_usage_events.error_code` column (added to existing sidecars on open); `error` stays redacted. The store drops a value outside the label shape. `fetch_llm_usage_summary` adds `failed_by_error_code`.
- `infrastructure/telemetry/erasure_inventory.py`: `error_code` is listed as non-content.
- Tests: new `tests/infrastructure/test_provider_error_detail.py`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-12 - Write an anchored time only when it dates the fact's own start

- `infrastructure/anchored_time.py`: new `state_start_guard`, run after `clause_guard`. A "since" phrase is temporal only with "ever since" or a perfect (have/has/had plus a participle, not "'ve got" or an -ed adjective before its noun) right after the subject of the one clause it attaches to: for a leading since-clause, the first clause after its comma that is not a side clause (", as I've said"), up to and/but/so/or/yet/plus or a dash; for a trailing "since", the last non-subordinate comma clause before it, from its last coordinator or subordinator. A temporal "since" dates only that clause: when the clause shares no word with the fact, the item keeps its basis and is not written (`state_start`); otherwise it means "because" and the item is dropped (guard `causal_since`), for every kind. A state takes a time only when the text marks its start (temporal "since", "for" + amount + unit running up to now, or start/begin in the expression's own coordinate clause, which shares a word with the fact; a fronted time takes the next clause only when it opens its comma clause, and a back-reference such as "it all started" is not enough); otherwise the item keeps its basis, so facts anchored on it still place, and `plan_overlay` does not write it (outcome `state_start`, checked before `graphiti_inside_window`). A state whose window reaches past the speech date is never written either (same outcome). Every whole-word occurrence of a repeated expression is judged, the strictest wins, up to 8 (past that, conservative); matching folds case and curly apostrophes without shifting positions. Sentence bounds are computed once per turn. Graphiti's own dates are unchanged. Accepted misses: coordinated objects ("I started yoga and meditation") or predicates before a trailing since ("more rested and focused since"), no-comma leading since-clauses, a comma right before a trailing since, "since March" with no perfect, a perfect after other words ("I think I've ..."), "it all started", states started this week, paraphrased facts.
- `domain/event_time.py`: a `state_start` row never renders the borrowed expression or a Graphiti date inside (or a day off) the borrowed window; it shows Graphiti's own date outside it, else "event time unknown".
- `infrastructure/graphiti_extraction_policy.py`, `scripts/eval_anchored_time.py`: run the guard on the production path and in the offline eval; `guard_drops` lists both guards' indices.
- Offline over the 22 frozen and gate runs: wrong writes 4 -> 0 (K04.3, G17.1, G28.0 x2) and no correct fact lost (writes 140 -> 138 after round 5: R26.0's "it all started" write, which Graphiti's date already scores correct); R29.2 is blocked on any speech date, not only within the year rule's 31 days. Chosen after seeing these runs, so not blind.
- Tests: new `tests/test_anchored_time_state_start.py`. Changed because they pinned changed behavior: the `heldout2:frozen` row of `PINNED_O2` in `tests/test_anchored_time_replay.py` (false dates 2/76 -> 0/76, overridden 11 -> 9, kept inside 13 -> 12) and the `heldout3:frozen` row (kept inside 16 -> 15).
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-11 - Finish the speaker-role follow-ups from the #272 review

- `domain/turn_role.py`: turn evidence from another namespace no longer proves an episode's speaker; namespaces compare through `normalize_namespace`, as the claim query's `subject_endpoint_eligible` does (review F6).
- `mcp/tools/ingest/add_memory.py`, `mcp/tools/ingest/add_memory_and_track.py`, `services/ingest_intake.py`: MCP `add_memory` and `add_memory_and_track` take the same optional `role` as `POST /api/memory`, refused before any write when it is not an exact speaker; `ingest_episode` forwards `role` (review F11). TEMPORAL direct writes check it but do not use it (no extraction).
- `scripts/backfill_admitted_on.py`: the admission join links only captured user turns (never `agent_quoted`) to episodes whose declared `turn_role` is absent or `user`, on raw text or the legacy `'user: ' + t.text`, so a backfilled edge can never prove `user` for an episode declared otherwise (review R1/R2 of #273). `scripts/freeze_scalar_samples.py` and `scripts/probe_scalar_extraction.py` read user `:TurnEvidence` with the scheduler's query and no prefix strip; `scripts/measure_absence_band.py` and `scripts/replay_fold_flags.py` keep reading the legacy prefixed LME corpus their frozen captures index into, now labelled as such. The suburbs smokes send raw text with `role="user"` (review F9).
- Stale docstrings about the removed Episodic fallback and prefixed assistant turns are corrected (review F10).
- Docs: `.agent/endpoints.md` and `docs/agent-usage.md` list the MCP `role`.
- Tests: new `tests/mcp/test_add_memory_role.py` and `tests/test_backfill_admitted_on_live.py` (online); F6, F11 and legacy-strip cases added to `tests/test_turn_role_resolution.py`, `tests/test_turn_role_wiring.py`, `tests/test_turn_role_ingest.py` and `tests/test_freeze_scalar_samples.py`. Changed because they pinned changed behavior: `test_extraction_passes_proven_evidence_role` (now supplies the turn's namespace), `test_tracked_write_signature_does_not_grow_permissions_or_invent_options` (expects `role`), and in `test_freeze_scalar_samples.py` the `_Session` helper, `test_graph_turn_evidence_source_matches_scheduler_and_uses_exact_namespace`, `test_graph_missing_exact_namespace_fails_closed` and `test_graph_duplicate_namespace_selection_fails_closed`; `test_graph_legacy_source_matches_scheduler_and_uses_exact_namespace` is replaced by `test_graph_source_is_turn_evidence_only_and_keeps_raw_text`.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-11 - Take the speaker role from structured data, never from episode text

- `domain/turn_role.py`: `resolve_turn_role` takes an episode's speaker from its single `ADMITTED_ON` turn when the content equals that turn's text (surrounding whitespace ignored) and the turn is not `agent_quoted`, else from the declared `turn_role`, else `unknown` (#271).
- `api/routes_support.py`, `api/routes.py`, `core/backend_*.py`, `services/ingest_intake.py`, `infrastructure/memory_graph_adapter.py`, `infrastructure/episode_lifecycle.py`: optional `role` on `POST /api/memory`, persisted ON CREATE as `Episodic.turn_role` and returned by the claim query with the turn's `source_kind`; roles match exactly on every transport, and an invalid one is a 422 (400 through the bridge).
- `infrastructure/graphiti_extraction_policy.py`, `infrastructure/anchored_time.py`, `services/enrichment_steps.py`: the anchored-time user gate, the assistant echo/self-label policy and self-like endpoint retention read the receipt's `turn_role`; `_episode_role`, `strip_user_prefix` and the titled-list prefix split are removed, and a titled list whose title is a speaker or self label is refused.
- `infrastructure/memory_graph_adapter.py`, `infrastructure/personal_memory_queries.py`, `services/scheduler_tasks.py`, `services/correction_resolver.py`: personal-memory consolidation reads `:TurnEvidence` only; the `user:`-prefixed Episodic fallback and its two strips are removed.
- Not compatible with graphs whose episodes carry their role only as a text prefix: those episodes now resolve to `unknown`. Rebuild them, or send `role` for extraction; counter consolidation needs user `:TurnEvidence` and ignores `role`.
- Tests: new `tests/test_turn_role_*.py`; prefix-encoding fixtures updated to structured roles in the anchored-time, closure, high-wave1, titled-list, cf193 and turn-evidence tests; `test_strip_user_prefix_removes_only_the_leading_role` removed with its helper.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-05 - Apply configured Warden profiles to context recall

- `tests/test_consumer_session_e2e.py`: `_ingest_project` takes a graph-issued structure scan generation before the walk, as `scan_and_write_project` does, so the `needs_llm` session test no longer fails on the write fence with `StaleStructureScan`. Test-only.
- `infrastructure/memory_queries.py`: `timeline_anchor` accepts a receipt (queue-node) uuid and resolves it to its Graphiti episode only through a visible, non-FAILED queue node in the caller's namespace; Graphiti uuids still anchor directly. Query mode and `around=<receipt>` no longer fail with "unknown or hidden memory" for live memories.
- `services/timeline_service.py`: the query-mode seed search applies the current embedding-model filter (#220), so stale-model vectors cannot pick the anchor.
- `tests/test_recall_timeline_receipt_anchor.py`, `tests/test_recall_timeline.py`: disposable-graph coverage for receipt/episode anchors, hidden/FAILED/pending receipts, cross-silo receipts, subject threads and the model filter; offline query-shape checks.

- `config/feature_flags.py`: add a 98-entry metadata inventory for boolean/mode settings, legacy settings readers and environment controls, with aliases, scoped prerequisites, observation markers and version requirements. Enforce inventory/default/binding/documentation consistency with AST and mutation controls; backfill 38 commented template entries without changing runtime behavior or defaults.
- `.env.example`, `docs/post-install.md`, `.agent/default-off-features.md`: document bounded campaign controls, correct event-history variable names and explain upgrade precedence, explicit opt-outs and persisted-data limits; verify setup/template upgrades across 20 switches without changing defaults.
- `src/menhir/cli/setup.py`: fill missing or blank provider model/URL settings from existing defaults in wheel and checkout setup (#193), preserving custom values, secrets and explicit feature opt-outs; add idempotence regression coverage.
- `tests/test_warden_verifier_interactions.py`: validate Warden/verifier isolation and combination over changed, unchanged, unavailable and persisted-review sources with sync-disabled restart; report warnings, refusals and register evidence separately across 128 recall/context decisions. Reuse existing offline stores and document remaining qualification in the existing owner/index; production behavior/defaults unchanged.
- `domain/warden.py`, `services/assertion_pipeline.py`: pass recorded unresolved conflict groups to the optional contradiction guard; refuse current assertions and label historical recall without changing ranking or defaults. Expand real-producer tests and the offline matrix to 108 decisions, including resolved conflicts and unchanged retained scores; update the existing owner/index and option contract.
- `tests/test_warden_safety_matrix.py`: compare three Warden profiles across seven offline recall controls and independent optional guard runs; report harmful returns separately from warnings, useful refusals and unknown provenance in JUnit JSON. Document measured fixture limits in the existing verifier owner/index; no policy or default changes.
- `domain/recall.py`, `services/recall_service.py`, `services/recall_pipeline.py`, `services/recall_support.py`: distinguish configured versus applied Warden checks, pending bypasses and metadata failures; expose detailed receipts only on request.
- `core/backend_protocol.py`, `core/backend_runtime_data_ops.py`, `core/backend_client_ops.py`, `api/routes.py`, `api/routes_support.py`, `mcp/tools/recall/`: carry `include_warden_status=false` across canonical recall/context boundaries; preserve brief incomplete-check notices.
- `services/context_builder.py`, `explorer/recall_lab.py`, `explorer/static/recall-lab.js`: budget optional diagnostics and mandatory notices with context; show execution receipts in Recall Lab details.
- `tests/test_warden_execution_status.py`, `tests/test_api_routes.py`, `tests/test_backend_roundtrip.py`, `tests/test_recall_lab.py`: cover visibility, fallback/error/metadata paths, concurrency, context budgets and protocol forwarding; update owner/index and data/API/default-off docs.
- Verifier sync preserves last successful register evidence while recording separate probe attempts; incomplete or unconfirmed register links cannot claim a new success.
- Ranked recall, compact/full MCP, REST and context expose same-namespace register observations, successful verification times and latest probe statuses, without changing ranking or defaults.
- Freshness regression coverage includes restart, unavailable/failed probes, missing first success, duplicate links, atomic context budgets and disposable graph projections; update the existing #173 owner and reference docs.
- `src/menhir/infrastructure/verifier_repository.py`, `src/menhir/services/verifier_sync.py`: scope bindings/register writes and review traversals by namespace; reject invalid observations and avoid writes after a failed register read.
- `src/menhir/domain/recall.py`, `src/menhir/infrastructure/cypher.py`, `src/menhir/services/recall_pipeline.py`, `src/menhir/services/scoring_service.py`: carry existing verifier review flags through ranked recall without changing content or scores.
- `src/menhir/services/context_builder.py`, `src/menhir/mcp/formatters.py`, `src/menhir/api/routes.py`, `src/menhir/api/routes_support.py`: preserve review warnings in context, compact/full MCP and REST.
- `tests/test_verifier_currentness.py`, `tests/test_verifier_sync.py`, `tests/test_context_builder.py`, `tests/test_scoring_service.py`, `tests/test_api_routes.py`: add drift/restart, malformed-source, budget, protocol and disposable graph namespace controls.
- `tests/test_milestone_three_contract.py`: extend the strict optional-field contract and assert inert defaults for review metadata.
- `.agent/plans/backlog/graph-verifiers.md`, `.agent/plans/backlog/README.md`, `.agent/data_models.md`, `.agent/endpoints.md`, `.agent/default-off-features.md`: reconcile the stale unwired-consumer claim and document the bounded advisory contract and remaining qualification.

- `src/menhir/services/context_builder.py`, `src/menhir/core/bootstrap.py`, `src/menhir/cli/bootstrap.py`: pass the configured retrieval profile through runtime and direct-hook context recall, including Warden admission settings.
- `tests/test_context_builder.py`, `tests/test_services_pipeline.py`: cover strict and conversational profiles, superseded and unknown-support controls, disabled-gate compatibility, and both production constructors.
- `.agent/default-off-features.md`: explain strict versus conversational profiles and the limits of the scored-candidate gate; no defaults change.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-10-04 - Report Phase-3 lane completion for benchmark acceptance

- `src/menhir/api/routes_handlers.py`, `src/menhir/api/routes_support.py`: report both counter gates, scalar-only model calls, and whether evidence remains beyond the event watermark.
- `src/menhir/services/scheduler_tasks.py`: attribute scalar calls before the shared event phase.
- `tests/test_api_routes.py`, `tests/test_consolidate_personal_memory.py`: cover counter gates, event completion and partial processing, and scalar call attribution.
- `.agent/endpoints.md`: document the additive response fields.

## 2026-09-30 - Keep merge lineage out of Graphiti prompts

- `src/menhir/infrastructure/graphiti_llm_adapter.py`: the provider wrapper removes `merge_audit`, `merged_from` and `last_merge_op_id` from tagged JSON blocks before a Graphiti request is sent. The fork serializes entity attributes into its dedup and summary contexts, so the merge audit trail rode along and grew with every merge (64% of the dedup candidate block in AMA runs; one 131k-char NodeResolutions prompt). In a 60-call replay, dropping it matched the control consensus as often as a fresh control run and cut dedup input about 79%. Prompts without lineage are sent unchanged.
- `tests/infrastructure/test_merge_lineage_prompt_policy.py`: renders the real fork dedup and summary prompts with lineage-carrying nodes; only lineage is removed and the rest of the prompt is byte-identical.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-29 - Give verdict LLM calls room to answer on reasoning models

- `src/menhir/infrastructure/llm.py`: the identity judge, contradiction check and shadow tie-break use a shared `_VERDICT_MAX_TOKENS` (1024) instead of 64/64/128. On reasoning models `max_tokens` also covers hidden reasoning, so most identity-judge calls ended empty and became `None` votes that route merges to conflict (#203). `_chat_text` now warns when a completion comes back empty, naming the operation and budget.
- `tests/infrastructure/test_verdict_budget_203.py`: a simulated reasoning model that answers only above a reasoning budget, the empty-completion warning, and the unchanged fail-safe `None` for a real empty answer.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-29 - Read multi-word numbers whole in scalar counts and frequencies

- `src/menhir/services/typed_scalar_rules.py`: counts read thirteen to nineteen, the tens, and tens compounds ("twenty-five", "twenty five") as one number, so "twenty-five postcards" is 25, not 5. A count, range bound or frequency count joined to another number word, digit or scale word ("two hundred", "2 thousand") now gives no value instead of a piece of the number, and a frequency with a multi-word number before "every" no longer defaults to a count of 1 (#200).
- `tests/test_scalar_compound_number_words.py`: compound, scaled, range, delta and frequency cases, plus unchanged single-word readings.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-29 - Default the scalar agreement gate to lenient

- `src/menhir/config/settings_model.py`: `personal_memory_scalar_threshold` defaults to `2/3` and attribute/scope/subject reconciliation to on; scalar state itself stays off.
- `src/menhir/services/maintenance_scheduler.py`, `scheduler_tasks.py`, `scalar_consolidation.py`, `typed_scalar_service.py`: align the same knobs' fallback defaults.
- `.env.example`: document the new defaults and that the gain is not yet re-measured on current Menhir.
- `tests/test_scalar_lenient_defaults.py`: defaults, overrides and the k=3 two-vote commit; `tests/test_scalar_threshold_setting.py`, `tests/test_gate_relaxations.py`: update the pinned old defaults.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-29 - Read scalar input only from TurnEvidence

- `src/menhir/infrastructure/memory_graph_adapter.py`, `src/menhir/infrastructure/personal_memory_queries.py`: the typed-scalar lane always discovers and loads work from `:TurnEvidence`; the legacy `user:`-prefix Episodic selectors are removed (#95). The shared scalar cursor writer stays.
- `src/menhir/services/scalar_consolidation.py`: warn once per process when scalar consolidation runs with no user-role evidence, naming `add_memory(user_statement=...)` and TurnEvidence hooks.
- `tests/test_scalar_discovery_evidence_only.py`: evidence-only discovery and the warning; `tests/test_scalar_consolidation_cursor.py`: drop the two tests of the removed selectors.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-29 - Accept agent-quoted user statements for scalar perception

- `src/menhir/mcp/tools/ingest/add_memory.py`, `src/menhir/core/backend_*.py`, `src/menhir/api/routes.py`, `src/menhir/api/routes_support.py`: new optional `user_statement` (verbatim user words) on `add_memory`, exclusive with `turn_evidence_uuid`, carried through MCP, in-process and REST and sent only when set. `add_memory_and_track` keeps its MVP signature.
- `src/menhir/services/ingest_intake.py`: record it as `:TurnEvidence` with `source_kind='agent_quoted'` and link it provenance-only; failures never fail the ingest.
- `src/menhir/domain/truth/admission_gate.py`, `src/menhir/infrastructure/scalar_view_repository.py`, `src/menhir/infrastructure/turn_evidence_repository.py`: agent-quoted evidence never grants user tier, never counts as user foundation, and never feeds the counter or event lanes; the scalar lane keeps it.
- `tests/test_agent_quoted_evidence.py`, `tests/test_api_routes.py`: gate, foundation, lane, intake and REST coverage.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-29 - Require money and measurement quotes to state their value

- `src/menhir/services/typed_scalar_rules.py`: a model-supplied money or measurement value drops with `value_not_in_span` unless its grounded quote states it as digits (thousands separators, decimals, k/million scale) or English number words; the check runs last so earlier drop reasons are unchanged, and counts, durations, frequencies and clock times keep their span-derived values (#89).
- `tests/test_scalar_value_in_quote.py`: stated and missing money forms, measurement, scaled amounts, and unchanged count correction and multi-number abstention.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-29 - Treat equal Decimal amounts as one scalar value

- `src/menhir/domain/typed_assertion.py`: canonical numeric form for voting and identity strips insignificant Decimal scale and signs zero (10, 10.0, 10.00 -> "10"; -0.00 -> "0"), without float (#152).
- `src/menhir/infrastructure/typed_assertion_repair_repository.py`: stored `value_json` keeps the exact Decimal scale ("1200.50") instead of the canonical form.
- `tests/test_scalar_decimal_equality.py`: gate, assertion-key and normalization regressions; `tests/test_money_currency_canonicalization.py`, `tests/test_typed_assertion_repository.py`: update the pinned normalized strings.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Restore default-silo scalar owner lookup

- `src/menhir/infrastructure/episode_lifecycle.py`: use the shared tenant-scope
  predicate for exact fallback entity lookup, including both persisted default
  namespace spellings while keeping named tenants scoped.
- `tests/test_episode_lifecycle.py`: cover default and named namespace query
  parameters and a disposable-graph regression for current, legacy, named,
  and derived-View entities.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Schedule scalar-only personal memory

- `src/menhir/core/runtime.py`, `src/menhir/services/maintenance_scheduler.py`:
  create the chat dependency and register the shared background job when scalar
  state alone is enabled, while keeping counter and event lanes independent.
- `tests/test_settings_event_history_runtime.py`, `tests/test_api_routes.py`:
  cover all eight lane combinations, the unavailable-provider case, and scalar
  parity with API-triggered consolidation.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Ground scalar clock times with dotted meridiems

- `src/menhir/services/typed_scalar_rules.py`: normalize dotted AM/PM source
  times correctly and refuse unsupported suffixes instead of accepting a bare
  time prefix that could overwrite a correct model value.
- `tests/test_typed_scalar_perception.py`: cover source spelling, noon and
  midnight, malformed times, and full-row grounding.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Refuse ambiguous scalar subject fallback

- `src/menhir/services/typed_scalar_rules.py`: distinguish absent, ambiguous,
  invalid, and unique subject matches so a conflicting local owner cannot fall
  through to a looser spelling or namespace lookup.
- `tests/test_typed_scalar_self_binding.py`,
  `tests/test_typed_scalar_bind_persist.py`: cover exact and variant ambiguity,
  blank UUIDs, both namespace forms, persisted advisories, and repair.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Reconcile MVP preflight evidence before RC freeze

- `.agent/plans/menhir-local-stdio-mvp-release-2026-09-16.md`: record the completed issue inventory, five-item Oracle harness preflight, and merged Opus fixes while keeping exact-RC gates open.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Preserve MVP release evidence and clarify stdio setup

- `README.md`, `docs/post-install.md`, `.env.example`: show the running-backend requirement and client environment for the supported local stdio path.
- `tests/e2e/conftest.py`, `tests/e2e/README.md`, `tests/test_e2e_work_root.py`: keep local E2E evidence outside pytest's session scratch directory and document where to inspect it.
- `.github/workflows/release-image.yml`, `tests/test_release_image_workflow.py`: fail validation when the in-image Graphiti fork probe fails before evidence upload.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Keep pytest scratch local and report cleanup failures

- `pytest.ini`, `tests/conftest.py`, `tests/_temp_cleanup.py`: use pytest's public temporary-path fixtures outside the Git checkout, close CLI log handlers in the scratch tree, remove it with Windows read-only-file handling, and surface residue as a test failure.
- `tests/infrastructure/test_git_log.py`, `tests/test_audit_trail.py`, `tests/test_consolidation_audit.py`, `tests/test_consumer_session_e2e.py`, `tests/test_telemetry_stats.py`: move test scratch databases and Git repositories under pytest-owned temporary paths and restore the session test's telemetry setting.
- `tests/test_mcp_server.py`, `tests/test_mcp_telemetry.py`, `tests/test_services_pipeline.py`: report manual scratch cleanup failures instead of silently ignoring them, and close the inspected SQLite connection.
- `tests/test_temp_hygiene.py`: catch direct scratch-directory bypasses and hidden cleanup failures, and keep pytest paths outside the repository for non-repository tests.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Reconcile local-main MVP safety fixes

- `src/menhir/infrastructure/episode_lifecycle.py`, `src/menhir/infrastructure/memory_graph_adapter.py`, `src/menhir/services/enrichment_steps.py`, `src/menhir/services/ingest_worker.py`: fold transient retry refunds into the claim-fenced episode transition so stale workers cannot refund a newer claim.
- `src/menhir/infrastructure/consolidation_queries.py`, `src/menhir/core/backend_client_ops.py`, `src/menhir/core/backend_protocol.py`, `src/menhir/core/backend_runtime_admin_ops.py`, `src/menhir/mcp/tools/conflict/resolve_conflict.py`: keep conflict reads, writes, readback, and edge bridging inside the requested namespace; return conflict member UUIDs in stable order.
- `src/menhir/services/ingest_limits.py`, `src/menhir/services/ingest_intake.py`, `src/menhir/api/routes_support.py`, `src/menhir/services/enrichment_steps.py`, `src/menhir/core/backend_runtime_admin_ops.py`: share memory text and diff limits across local intake, direct temporal writes, and the API.
- `tests/conftest.py`, `tests/services/test_ingest_write_bounds.py`, `tests/test_api_routes.py`, `tests/test_backend_roundtrip.py`, `tests/test_circuit_breaker.py`, `tests/test_conflict_namespace_scope.py`, `tests/test_episode_lifecycle.py`, `tests/test_high_wave1_remediation.py`, `tests/test_mcp_server.py`, `tests/test_memory_graph_adapter_methods.py`, `tests/test_transient_exhausted_recovery_live.py`, `tests/test_transient_refund_online.py`: cover write boundaries, mixed-group namespace isolation, deterministic results, and stale-claim retry accounting.
- `tests/e2e/test_e2e_08_isolation_adversarial.py`: recognize the shared validator's explicit oversized-diff refusal in the stdio acceptance criterion.
- `.agent/plans/menhir-local-main-safety-reconciliation-2026-09-28.md`, `.agent/plans/README.md`, `.agent/architecture.md`, `.agent/data_models.md`, `.agent/endpoints.md`: record the reconciliation scope and updated contracts.

## 2026-09-28 - Harden post-release audit boundaries before MVP RC

- `.github/workflows/tests.yml`, `tests/e2e/conftest.py`, `tests/e2e/_harness/ci_evidence_gate.py`, `tests/test_e2e_ci_gate.py`: fail wheel-build errors and reject missing, skipped, or unproven installed-wheel acceptance in CI.
- `src/menhir/services/beacon_compat.py`, `tests/test_beacon_compat.py`: isolate Beacon subprocess imports from repository-controlled modules while preserving the installed Beacon contract.
- `src/menhir/snapshot/upload_client.py`, `src/menhir/cli/sync.py`, `tests/snapshot/test_upload_client_offline.py`, `tests/snapshot/test_upload_security.py`: refuse unsafe operator-key transports and redirects before disclosure.
- `src/menhir/infrastructure/graphiti_llm_adapter.py`, `tests/test_graphiti_combined_extraction_patch.py`, `tests/test_graphiti_fork_contract.py`, `docs/post-install.md`: restore JSON-object relationship aliases and explain mixed Graphiti installation repair.
- `.agent/plans/menhir-post-v023-audit-remediation-2026-09-28.md`, `.agent/plans/README.md`, `.agent/plans/menhir-local-stdio-mvp-release-2026-09-16.md`: keep the follow-up work and RC gate explicit.

## 2026-09-28 - Close the local-stdio MVP Gate B audit

- `.agent/reviews/menhir-local-stdio-mvp-release-audit-2026-09-27.md`: close Gate B against merged main after exact-commit CI, Ubuntu stdio criteria, Windows strict E2E, and no-publish Graphiti image receipts; keep RC freeze and final release separate.
- `.agent/plans/menhir-local-stdio-mvp-release-2026-09-16.md`: record Gate B and pre-freeze Gate C completion, exact evidence, and the remaining named-RC work.
- `.agent/archive/plans/menhir-gate-b-remediation-2026-09-28.md`, `.agent/plans/README.md`: mark the completed remediation plan IMPLEMENTED, archive it, and remove it from active execution routing.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Prove denied scans and sealed Graphiti container preflight

- `src/menhir/core/backend_runtime_data_ops.py`: report failed project traversal to stdio callers as a clear refusal while preserving the existing index.
- `tests/infrastructure/test_gateb_structure_publication_online.py`: keep the graph-preservation regression aligned with the caller-visible refusal.
- `tests/e2e/test_e2e_08_isolation_adversarial.py`: deny a real directory listing on Windows or POSIX and compare the indexed graph before and after a rejected rescan.
- `tests/e2e/test_e2e_06_graphiti_fork.py`: verify and probe a no-publish release image artifact from the same clean commit; retain explicit PENDING evidence when no bundle is supplied.
- `tests/e2e/README.md`: document both platform and container evidence paths.
- `.agent/reviews/menhir-local-stdio-mvp-release-audit-2026-09-27.md`: reconcile merged correctness fixes and exact-commit evidence without declaring RC release approval.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Let isolated scanners read the release image archive

- `deploy/build_release_image.py`: make the saved public-source image archive readable to non-root scanners and give Syft enough temporary space to unpack its layers during no-publish validation.
- `.github/workflows/release-image.yml`: surface a failed builder's final diagnostic as a job annotation and verify the fork version, upstream absence, and native hook wiring inside the no-publish candidate image.
- `tests/test_build_release_image.py`: reproduce Docker's restrictive archive mode, verify the scanner-readable mode on POSIX, and pin Syft's temporary-space budget.
- `tests/test_release_image_workflow.py`: keep the offline container fork probe in the validation job before artifact upload.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Close Gate B structure, artifact, and TODO correctness gaps

- `src/menhir/infrastructure/project_scanner.py`: refuse unreadable traversal, stat, and source reads before publication; bump the scanner fingerprint schema.
- `src/menhir/infrastructure/structure_write_fence.py`: issue graph-backed scan generations and lock each project during transactional publication.
- `src/menhir/infrastructure/structure_queries.py`: publish scan metadata last, preserve unseen legacy symbols on capped scans, and scope fingerprint reads and binding refreshes to project identity.
- `src/menhir/infrastructure/memory_graph_adapter.py`: validate the latest scan generation and publish structure, binding refreshes, and document writes under the project transaction lock.
- `src/menhir/core/backend_runtime_data_ops.py`: mint scan generations before manual and detached symbol scans and carry them into skipped binding refreshes.
- `src/menhir/core/backend_shared.py`: preserve scan generations through serialized payloads and reject missing or inconsistent coverage counts before publication.
- `src/menhir/services/scheduler_tasks.py`: settle identity and mint the generation before watcher traversal; report scan and binding failures.
- `src/menhir/services/scheduler_protocols.py`: describe the watcher scan-generation and binding-refresh methods.
- `src/menhir/domain/work_artifact.py`: require a replacement for `SUPERSEDED` and validate known lifecycle states.
- `src/menhir/infrastructure/work_artifact_repository.py`: lock artifact updates and compare observed lifecycle state before applying transitions or supersession, including legacy null namespaces.
- `src/menhir/services/artifact_reconciliation_service.py`: leave unresolved source declarations in place when a superseded registration has no replacement.
- `src/menhir/mcp/tools/ops/transition_artifact.py`: explain stale transitions and the dedicated supersession operation.
- `src/menhir/infrastructure/todo_repository.py`: link unique visible files, persist each chosen project and canonical path, and return linked and unresolved locations.
- `src/menhir/mcp/tools/ops/add_todo.py`: report linked files and unresolved location reasons.
- `src/menhir/mcp/tools/ops/get_todo.py`: display every linked file on a TODO read.
- `src/menhir/mcp/tools/recall/query_structure.py`: qualify empty symbols, dependencies, documents, and affected-test answers by index coverage.
- `tests/test_project_scanner.py`: traversal, stat, and required-read refusal regressions.
- `tests/test_query_structure_tool.py`: complete, partial, and legacy-unknown negative-answer regressions.
- `tests/test_structure_watcher.py`, `tests/test_beacon_provider.py`, and `tests/infrastructure/test_cf257_detached_write_identity.py`: cover the new watcher and detached-write ordering contract.
- `tests/infrastructure/test_cf257_stale_claim.py`, `tests/test_high_wave1_remediation.py`, and `tests/test_high_wave5_explorer_domain.py`: keep the existing identity, rescan, and unscoped-transition regressions aligned with the new token and lifecycle compare-and-set boundaries.
- `tests/infrastructure/test_gateb_structure_publication_online.py`: real-Neo4j stale-scan, rollback, same-project serialization, capped legacy-symbol, cross-identity refresh, and injected-traversal regressions.
- `tests/test_work_artifact.py`, `tests/test_artifact_tools.py`, `tests/test_artifact_source_reconciliation_io.py`, and `tests/test_cf48_domain_owns_artifact_predicates.py`: artifact lifecycle and unresolved-import regressions.
- `tests/test_work_artifact_online.py`: real-Neo4j artifact transition, supersession, and rollback races.
- `tests/test_todo.py` and `tests/test_todo_file_link_online.py`: unique, ambiguous, multi-location, namespace, and restart link regressions.
- `tests/e2e/test_e2e_08_isolation_adversarial.py`: distinguish namespace-delete caps from a real structural scan cap and check preservation of an indexed file.
- `tests/e2e/test_e2e_04_workartifacts.py` and `tests/e2e/_harness/artifact_corpus.py`: verify a legacy superseded source without a replacement stays unregistered and byte-identical while valid artifacts reconcile.
- `tests/e2e/README.md`: explain the two separate cap criteria.
- `.agent/data_models.md`, `.agent/endpoints.md`, and `.agent/workflows/artifact_authoring.md`: document scan ordering, TODO resolution, and replacement-backed supersession.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-28 - Plan Gate B correctness remediation

- `.agent/plans/menhir-gate-b-remediation-2026-09-28.md`: define bounded fixes and
  regression evidence for supported-path structure, WorkArtifact, and TODO audit
  findings, including concurrency, legacy-state, and rollback decisions.
- `.agent/plans/README.md`: route the proposed work package under the approved
  local-stdio MVP release plan.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-27 - Separate operator deployment from public Menhir

- Move the operator host configuration, production runbooks, release receipts,
  staging/promotion scripts, migration pipeline, and offline tests into the
  private `Archolith/menhir-deploy` repository. Preserve their relative paths
  for offline verification with a pinned public Menhir checkout.
- Keep the public package, local self-host instructions, sealed image builder,
  and disposable Docker checks. Correct the Docker guide so it no longer
  claims a plain clone can build the release image.
- Replace production-policy fixtures in public security tests with a synthetic
  policy. Keep runtime checks public and add a boundary check against re-adding
  operator files. Earlier public Git history still contains operator details;
  no history rewrite, host rotation, deployment, or release occurred.

## 2026-09-27 - Record local-stdio MVP platform and configuration decision

- `.agent/plans/menhir-local-stdio-mvp-release-2026-09-16.md`: approve Windows 11
  AMD64 and Ubuntu Linux AMD64 as the primary MVP platforms; record the stdio,
  backend, Neo4j, provider, benchmark-model, default-off feature, and public
  Graphiti fork contract. Keep Oracle preflight, container validation, RC freeze,
  and frozen-RC evidence open.
- `CHANGELOG-archive.md`: retain the oldest former current entry.

## 2026-09-27 - Add packaged Graphiti fork stdio acceptance path

- `tests/e2e/test_e2e_06_graphiti_fork.py`: verify the public fork wheel hash,
  installed source bytes, absence of upstream Graphiti, native hook wiring, and
  deterministic ingest/recall through the installed Menhir stdio path.
- `tests/e2e/beacon_post_mvp_scenarios.py`,
  `tests/e2e/test_e2e_08_isolation_adversarial.py`, `.github/workflows/tests.yml`:
  remove deferred Beacon from MVP execution and verify a missing fork makes both
  package integrity and Menhir's runtime check fail explicitly in a disposable install.
- `tests/e2e/README.md`, `.agent/plans/README.md`, the approved MVP plan, and the
  MVP release audit: distinguish the candidate-wheel result from the later
  release-container gate and keep that gate explicitly PENDING in E2E evidence.

## 2026-09-27 - Start independent local-stdio MVP release audit

- `.agent/reviews/menhir-local-stdio-mvp-release-audit-2026-09-27.md`: record the
  supported-path evidence map and the outstanding packaged-Graphiti E2E and
  release-container validation blockers without claiming Gate B closure.

## 2026-09-27 - Prepare public Graphiti fork package for Menhir MVP

- Require `archolith-graphiti-core==0.30.2.post1` so normal installs can use a
  public wheel rather than a VCS checkout while retaining the native fork hooks.
- Lock the published PyPI wheel and source hashes from fork tag `v0.30.2.post1`;
  verify a fresh Menhir wheel install resolves the public fork without upstream Graphiti.
- Simplify the release image to consume the locked, hashed fork wheel directly.
- Make the fork package and its cold-install compatibility an explicit MVP gate;
  defer Beacon generation and consumption from this release.
- `graphiti_client.py`, `graphiti_llm_adapter.py`: retain DeepSeek's JSON-object
  fallback with its schema prompt, and accept the fork's typed-attribute extraction
  flag while preserving its preamble across retries.
- `tests/test_graphiti_client.py`: cover provider requests and the fork's typed
  node-attribute path through Menhir's adapter.

## 2026-09-26 - Reconcile native Graphiti fork with current Menhir

- `pyproject.toml`, `uv.lock`: pin the public Archolith Graphiti 0.30.2 maintenance
  commit `6b907b93fed32cb979093327608a4fd897b39751` and preserve locked registry dependencies.
- Recover the unfinished Phase F migration onto published main: replace all 17 runtime
  patch installers with native fork hooks and Menhir-owned extraction, resolution and
  LLM policy adapters. Keep subsequent ingestion, retention and recall fixes.
- `graphiti_client.py`, `graphiti_resolution_policy.py`: flush telemetry inside its
  request task on success, failure and cancellation; count empty candidate searches.
- `graphiti_llm_adapter.py`: preserve namespace and operation metadata across retries.
- Release wheelhouse: derive the immutable fork requirement from package metadata,
  pin/hash the additional build backend closure, and build without isolated dependency
  resolution. Docker remains an offline wheel consumer.
- Migrated contract tests and added dependency, request-context, task-boundary and
  immutable-build-pin regressions. Feature defaults and deployed configuration stay as-is.
- Fork baseline is now 0.30.2. Default-on readiness (#169 and siblings) still requires
  outstanding source-grounding fixes and current graph/model quality evidence; this
  integration does not itself qualify a feature for default enablement.

## 2026-09-26 - remaining MVP audit fixes for recall and decay (#154, #144)

- `recall_pipeline.py`: acquire applicable independent sources before deciding recall is empty;
  assemble standalone edge candidates before fallback, retain pending results and search-failure attribution,
  and avoid metadata/adjacency round trips for an empty node pool.
- `consolidation_queries.py`, `memory_graph_adapter.py`, `lifecycle_decay.py`: rotate bounded decay
  batches by persistent least-recent selection, mark selected rows before processing, and log selection
  separately from successful work. Preserve access/age/retention/policy gates and deletion disarm.
- `test_recall_service.py`: empty/filtered/failed/pending semantic pools, file visibility/session guards,
  enabled observation-only and standalone edge lanes, plus actual scoped file-to-recall Neo4j acquisition.
- `test_lifecycle_service.py`: actual 501-record skipped-batch/restart regression, marker order for both
  phases, unchanged access/freshness, direct/source retention, and marker-failure refusal.
- `.agent/memory-policy.md`, `.agent/data_models.md`: define independent acquisition and the scheduling-only
  selection marker, finite-set fairness and restart/rollout limits. No production writes or migration.
- `CHANGELOG-archive.md`: move the oldest entry to keep ten.

## 2026-09-26 - chronological memory reads tolerate legacy timestamp storage (#145)

- Normalize native dates and valid legacy ISO text before database ordering and limits in recent,
  flagged, scope, and type reads; invalid access falls back to creation, unknown dates sort last,
  and equal instants use a stable UUID tie-break without losing fractional precision.
- Stamp native memory timestamps in TEMPORAL, candidate, L4, TODO-reminder mirrors, and View refreshes;
  retain candidate/artifact creation receipts when storage types change.
- Use guarded timestamp conversion for decay and session age predicates; unknown ages cannot
  justify destructive decay. Document writer coverage, manual backfill precautions, and scoring limits.
- Disposable Neo4j regressions cover actual reads/touches, bounded startup selection, writer receipts,
  lifecycle protection, offsets, invalid calendar values, native/local dates, and nanosecond ties.
- Archive the oldest changelog entry to keep ten. No automatic migration or production data changes.

## 2026-09-26 - generic reads preserve completion and artifact supersession (#143)

- Preserve stored status, artifact status, and replacement identifiers through graph projections,
  recall scoring, MCP/resource serializers, REST recall, and startup context.
- Label completed obligations and historical artifacts while keeping original content searchable;
  retain labels through context budgets, clipped timelines, and pinned hook summaries.
- Preserve distinct lifecycle states during context deduplication. Ordinary records retain their
  existing presentation; dedicated reminder lists still include only open reminders.
- Regressions cover compact/full recall, startup and REST reads, resources, clipping/budgets,
  ordinary/unknown state controls, and actual completion/supersession writers on disposable Neo4j.
- Document the read policy and optional result fields. No database migration or production activation.

## 2026-09-26 - semantic recall preserves conversation admission (#148)

- `backend_runtime_data_ops.py`: forward the effective request/process session into recall.
- `backend_client.py` and `service_access.py`: carry the writer's conversation identity through
  the stdio HTTP bridge; regressions exercise actual auth middleware across operation paths.
- `recall_support.py` and `recall_pipeline.py`: share ordinary/pending SESSION admission,
  filter before waiting, recheck refreshed source ownership before pending/READY projection,
  and require explicit policy inputs at all three pending-result assembly paths.
- `episode_lifecycle.py` and `memory_graph_adapter.py`: filter pending sources before the
  bounded query limit and carry owner stamps, preserving namespace filtering and anonymous opt-in.
- Recall/MCP/graph regressions cover owners, absent stamps, disabled inclusion, all assembly paths,
  refresh changes, caller/process identity, and actual disposable-Neo4j query-to-recall behavior.
  Existing test doubles accept the extended internal signatures.
- The stdio lifecycle lane flags, consolidates, then promotes its corrected recall result before a new
  conversation is expected to retrieve it, and verifies the same UUID after restart.
- `.agent/memory-policy.md`: document conversation admission and its namespace-auth boundary.

## 2026-09-26 - startup context supporting reads retain namespace scope (#116)

- `src/menhir/mcp/tools/recall/recall_context_memories.py`: pass the effective tool namespace
  to flag inspection and stale-TODO reads, preserving unscoped behavior and client pins.
- `tests/test_cf238_bootstrap_receipt_identity.py`: exercise MCP execution and the real local
  provider through scoped, default, omitted, and conflicting/omitted client-pin cases.
- `.agent/tasks-mcp.md`: describe the supporting-read scope and the agreed MVP deferral of
  the full effective-scope receipt feature. #116 remains open.

## 2026-09-25 - decay age pre-filters follow eligible policy thresholds (#86)

- `src/menhir/services/lifecycle_models.py`: derive compression and deletion age minima
  from non-exempt policies at startup, preventing future lower thresholds from being skipped.
  Current eligible-policy minima remain 7 and 30 days; zero-day non-exempt policies participate.
- `src/menhir/services/lifecycle_decay.py`: replace the obsolete pre-LLM compression docstring
  with the helper's actual truncation behavior and the automatic sweep's LLM path.
- `tests/test_decay_logic.py`: verify both real sweep requests in fresh processes with shorter,
  zero-day, and exempt policies, without mutating shared test module imports.
- `.agent/memory-policy.md`: document the pre-filter rule, exemption choice, and restart requirement.

## 2026-09-24 - MCP clients are told when to use memory, not just what Menhir is

Every MCP client receives the server instructions, whether or not a repository pastes the
AGENTS.md template. They were one positioning sentence that never mentioned memory or recall,
and in an agent evaluation agents skipped `recall_memories` in half the runs and used Menhir as a
code index. With the new instructions and descriptions, every run recalled and most read the
source episode; answers improved at the same cost.

- `src/menhir/mcp/instructions.py` (new): `SERVER_INSTRUCTIONS`, shared by the stdio and remote
  servers. It covers when recall is worth it (recorded decisions, rejected alternatives,
  incidents, preferences, constraints; especially when the repository cannot supply the
  rationale), the identifier discipline, one focused query first, `get_provenance` for exact
  wording, checking dates, conflicts and stale anchors, and that an empty result does not prove
  there is no history.
- The instructions also carry the local-stdio MVP write path (#118): write a decision with its
  reason and the rejected alternative; `add_memory_and_track` when the write must be recallable
  in the same session, observing its episode id rather than writing again; `ingest_project`
  when the repository is missing; a new project's memory starts empty.
- `src/menhir/mcp/server.py`, `src/menhir/api/mcp_remote.py`: use it. The stdio gateway also pins
  `get_provenance`, which the instructions rely on for a recorded reason's exact wording.
- `src/menhir/mcp/contracts.py`: `registered_description()` drops a docstring's opening sentence when
  it repeats the curated description; 13 tools sent their lead sentence twice.
- `recall_memories`, `get_provenance`, `query_structure`: descriptions say what each returns and
  when to use the next tool. Recall returns summaries, not source episodes; `include_invalidated`
  keeps superseded facts on returned results and is not a history search; `compact` and `trace` are
  documented; the structure graph is not a substitute for targeted recall.
- `get_artifact`, `list_artifacts`, `list_artifact_questions`: say they return records and document
  locations, not document text (`get_artifact` claimed "in full"), and that an open question does
  not establish a decision.
- `docs/templates/AGENTS.menhir.md`, `docs/agent-usage.md`, `README.md`: the same when-to-recall and provenance
  guidance; structure-first only for structural questions; `rate_recall` only where the client
  exposes it (the readonly tier does not).
- `tests/test_mcp_agent_guidance.py` (new): both transports send the shared text, every tool it names
  exists, stdio agents see the tools it relies on, and no registered description repeats its lead
  sentence. `tests/e2e/test_e2e_01_cold_install.py`: `get_provenance` joins the pinned MVP surface.
- `CHANGELOG-archive.md`: archived the 2026-09-17 shadow-scan entry to keep ten.

# Menhir Changelog Archive

Entries older than the 10 most recent, archived from `CHANGELOG.md`.

- 2026-07-18: 2026-04-11 .. 2026-07-13 (89 entries).
- 2026-08-07: 2026-07-13 .. 2026-08-06 (29 entries).
- 2026-08-09: 2026-08-06 .. 2026-08-06 (5 entries).
- 2026-08-09: 2026-08-07 (1 entry).
- 2026-08-10: 2026-08-07 (1 entry).
- 2026-08-11: 2026-08-07 (1 entry).
- 2026-09-21: 2026-09-16 (1 entry).
- 2026-09-23: 2026-09-17 (1 entry).
- 2026-09-24: 2026-09-17 (1 entry).

---

## 2026-09-24 - source retention fails closed on incomplete provenance

- `backfill_legacy_retention.py`: inventory all historical flags and processed sources, then add only individually reviewed, tenant-consistent source links under a quiesced, backed-up maintenance operation; preserve ambiguous entity flags.
- `test_backfill_legacy_retention.py`: cover incomplete, cross-tenant, structural, and merged candidates, manifest drift, and graph-backed live flag/unflag/reflag behavior.
- `episode_stamping.py`: refuse a missing or wrong-tenant source or extracted semantic entity instead of silently returning fewer retention links.
- `scheduler_tasks.py`: leave a failed episode unreconciled and continue the retry sweep when provenance is incomplete.
- `test_live_source_retention.py` and `test_live_source_retention_live.py`: cover incomplete links and structural exclusions with focused unit and Neo4j tests.
- `test_e2e_08_isolation_adversarial.py`: compare original node identities during capped-delete refusal so concurrent enrichment additions do not register as deletion.
- `memory_queries.py`, `.agent/data_models.md`, and `README.md`: describe direct entity flags, live source-linked protection, and the historical cutover limit.
- `episode_stamping.py` and `correlation_queries.py`: mark enrichment-written provenance as direct so unmerge preserves a survivor link recorded after the merge.
- `test_live_source_retention.py` and `test_unmerge_coordinator_live.py`: verify the direct marker and the graph-backed merge, later write, unmerge sequence.

## 2026-09-23 - Beacon can search the docs an agent needs to get oriented

Beacon only searches the documents listed in `beacon.yaml`'s `canonical_docs`. The list named five
entry points and plans, so the architecture, workflow and procedure documents that `.agent/README.md`
routes to could not be found through Beacon at all. In a Beacon-only evaluation run, an agent with
no file tools inverted the stdio runtime decision because `backend-first-mcp.md` and
`.agent/architecture.md` were out of reach.

- `beacon.yaml`: `canonical_docs` now lists 25 documents in reading order (entry points,
  architecture and decisions, reference, workflows, then the current plans and research indexes),
  chosen by an agent with no task context. The superseded July roadmap is left out, and so is
  `deploy/RUNBOOK.md`, which is specific to one operator's deployment. Listing a document makes it
  searchable, not required reading; the project overview still shows only the first four. Checked
  locally: all listed documents are indexed (443 search chunks, up from 105) and the generated
  manifest grows by about 420 tokens.
- `CHANGELOG-archive.md`: the 2026-09-17 extraction-writer entry moved there (10-entry limit).

## 2026-09-17 - the shadow scan: structural parity, and the copy does not survive it

The last P3 piece, and the only one that produces a result rather than a refusal. Its correctness
question is different in kind: not "was the attack stopped" but "does scanning a snapshot remotely
give the same answer as scanning the repository locally".

**It calls the existing `ProjectScanner` rather than reimplementing one.** Parity is then true by
construction and a surviving difference is a real one -- something the bundle dropped or the
extraction changed -- instead of a disagreement between two scanners.

**Local scanning is untouched, and that is asserted rather than claimed.**
`project_scanner.py` is not modified; a test checks it against git, and the 196 pre-existing tests
covering it pass unchanged.

- The fingerprint excludes `root_path` (absolute), `file_mtime` (extraction writes new files),
  `name` (the root is named for an upload) and the identity/self-fingerprint fields. Including any
  would make every parity check fail for a reason unrelated to the snapshot -- worse than not
  checking, because it trains a reader to ignore the result.
- Every list is sorted. `os.scandir` promises no order and differs between filesystems, so an
  unsorted fingerprint would differ between two scans of identical content.
- **A test proves the exclusions did not make it blind**: dropping one source file still changes
  the fingerprint. A digest that ignores enough to always match reports parity it never checked.
- The materialised root is deleted after the report, including when the scan raises. A root that
  outlives its report is an unattributed copy of somebody's repository sitting on a disk.
- The report carries the three coverage counts and does NOT carry `partial_index` (invariant 4):
  the counts are the source of truth and the derivation belongs to whoever can see the whole
  picture.

## 2026-09-17 - the extraction writer: bytes land, or nothing does

The half of P3 with consequences outside the process. `archive_plan` decides what may be written
and touches no disk; `extraction_lease` decides who may write it; this decides whether the bytes
actually land. Every rule is enforced again here rather than assumed from upstream.

- **The root is a boundary checked at the last line before `open()`.** Every joined path is
  re-resolved and proven inside the root, duplicating a check `plan_archive` already does. The
  duplication is the point: a containment check that lives only upstream is one refactor, one
  second caller, or one plan built elsewhere away from not existing.
- **Bytes are counted, never believed.** `declared_size` is metadata an attacker wrote, useful for
  refusing early and worthless as a promise. The limit is enforced against what has actually
  reached the disk, in 64 KiB blocks so a lying header cannot overshoot by a buffer's worth.
- **The lease is re-checked as work proceeds**, because an extraction can outrun its own authority.
- **A failure leaves no root**, including on `KeyboardInterrupt`. A half-written extraction that
  survives is indistinguishable from a complete one to whatever finds it next.
- **An existing root is refused, not reused and not deleted.** Adopting it would merge two
  extractions; deleting it would destroy evidence this function does not own. Reclaiming it is the
  sweep's job.

Verified by negative control rather than by the tests passing: with `_safe_target` replaced by a
naive join, the forged entry really is written outside the root; with the cleanup removed, the
partial root really does survive. Both guards are load-bearing, which is the thing a green test run
does not tell you.

Still to come in P3: the subprocess wrapper this writer will run inside (decision 1), and the
shadow scan.

## 2026-09-16 - the snapshot receive mode is declared once instead of compared everywhere

P2A read `MENHIR_SNAPSHOT_RECEIVE_MODE` with `os.getenv` inside the tool module and compared it to
a string literal. Correct for one phase with one surface, and it does not survive three more modes:
`shadow` extracts an archive and scans it, `write` also reaches the graph, and a string compared in
each place that cares is how `receive` ends up extracting something.

`menhir.config.snapshot_mode` now declares the ladder once, beside `auth_mode` and for the same
reason -- "what is this server allowed to do?" should have one answer every caller reads.

- `SnapshotReceiveMode` exposes `accepts_uploads`, `extracts_archives` and `writes_graph`, so
  callers ask for the capability rather than comparing to a name. `mode == WRITE` in an extraction
  guard is correct until `shadow` exists and silently wrong afterwards.
- `extracts_archives` and `writes_graph` have no implementation -- P3 and P4 own those -- but are
  pinned by test now, because the guards that will consult them get written against this contract.
- **Unknown values resolve to OFF and do not raise.** A typo must not enable a receive surface, and
  a snapshot mode nobody set is not a reason to refuse to boot.
- P2A's `staging` still resolves, to `receive`. Silently becoming OFF after an upgrade would look
  like the tools vanishing with nothing obviously wrong in the config. The remote-sim stack now
  names `receive` so the alias is not the only thing exercised.

`test_the_mode_is_off_unless_it_is_explicitly_staging` asserted that `receive` did NOT enable the
tools. That was the phase's behaviour, not a safety property, so it was rewritten to pin the
property that still holds: anything not naming a mode resolves to OFF.

## 2026-08-07 — docs: correct stale local-Docker Neo4j guidance in the operations runbook

- `operations_runbook.md` still described the pre-migration local-Docker `yawn-neo4j` workflow
  (`docker ps`/`docker start yawn-neo4j`, `bolt://localhost:7687`) even though `start-server.ps1`
  and `.env` (`NEO4J_URI`) have pointed at a remote host running `menhir-neo4j.service` (systemd)
  for some time — the desktop hasn't run Docker for menhir's Neo4j at all. Rewrote the startup
  "Behavior" bullets and the "Recover from local Neo4j-down startup failure" section to match
  actual current behavior: remote bolt-port probing, warn-and-continue on unreachable, and
  recovery via checking the remote host and starting `menhir-neo4j` there over SSH. Noted the
  root `docker-compose.yml` is vestigial. No code changed.

## 2026-08-07 — fix: thread `namespace` into `query_structure`'s `blast_radius` dispatch

- `QueryStructureTool.endpoint` accepted a `namespace` parameter but its call into `_dispatch`
  dropped it, and `_dispatch`'s own signature never declared it either — yet the `blast_radius`
  branch referenced the bare name `namespace`, raising `NameError: name 'namespace' is not
  defined` on every single `blast_radius` call, unconditionally, regardless of whether a
  namespace was supplied. No test exercised this dispatch path at all, so it shipped silently.
  Threaded `namespace` through the `_dispatch` call site and signature; added a regression test
  covering the exact failure shape.

## 2026-08-07 — fix: validate `namespace` at the `add_memory` call boundary

- Added `namespace_group_id_error()` in `domain/namespace.py`, mirroring graphiti's
  `validate_group_id` character rule (`^[a-zA-Z0-9_-]+$`), and wired it into
  `AddMemoryTool.endpoint` so an invalid `namespace` (e.g. `workspace:ideaprojects`, which is
  the shape expected by the adjacent `bootstrap_scope` param, not `namespace`) fails immediately
  with an actionable message instead of queuing successfully and only surfacing as a
  `GroupIdValidationError` deep in the background enrichment worker, long after the caller is
  gone. Root-caused from two episodes stuck permanently `FAILED` with this exact error.

## 2026-08-06 — feat: persist exact provider token telemetry

- Added one idempotent SQLite `llm_usage_events` row per terminal provider-client call, including
  run/episode provenance, model and endpoint, latency, failures, raw provider usage, and exact
  input/output/total/cached/reasoning token counts when the provider supplies them.
- Instrumented async OpenAI-compatible chat, Responses, and embedding calls plus Gemini REST chat,
  synchronous scalar chat, and synchronous View embeddings without changing caller behavior.
- Added aggregate APIs and LongMemEval `ingest_llm_usage.json` export so future canonical runs retain
  independently auditable ingest totals; missing provider usage stays explicit and is never guessed.

---

## 2026-08-06 — feat: add offline scalar dependency evidence transport checkpoint

- Implemented and independently approved the immutable Phase 0 transport and Phase 1 pure
  source/proposal validator. Source-bound offsets, hashes, supported transport versions, bounded
  metadata, expected parser/model/pipeline provenance, deterministic evidence hashes, and quote-free
  fail-closed receipts are covered by 57 focused tests and 387 broader scalar tests; Ruff,
  `py_compile`, and `git diff --check` pass.
- The validator keeps bridge, rule, and composer versions separate (`rule_version` and
  `composer_version` remain `not_applied`). Bench now has a pinned converter/adapter with an
  independently smoke-tested real model (31 relevant Bench tests passed).
- Added the first absolute-only dependency rule: canonical-self `I`, unitless integer count,
  allowlisted present predicate, literal specific target, exact source order, and closed dependency
  topology. It calls `compose_scalar_identity` only after bridge validation and emits a bounded,
  quote-free rule receipt; 33 focused rule tests pass, with protected/unsafe target defenses.
  The earlier combined relevant transport/bridge/rule/composer suite had 245 passing tests; the
  current independently verified core subset has 90 passing tests, with Ruff and `py_compile`
  clean. The authoritative frozen 48-case Phase-A Bench artifact records 5/6 supported exact
  identities and provenance, 0/14 unsupported compositions, 0/28 negative false-current
  admissions, 45/45 emitted evidence with bridge provenance, and stable composer replay for 45/45
  emitted cases. Three history cases fail closed at the canonical adapter and one supported bare
  `retain` case abstains with `predicate_invalid`; adding `retain` from that holdout would be
  post-hoc tuning and could admit ambiguous non-possession senses, so any expansion requires a
  separately authored independent policy panel. Recognition, role/operation, performance, cache,
  and full replay remain unmeasured; promotion is `not_evaluable` and runtime/production use remain
  unimplemented.

---

## 2026-08-06 — feat: add strict cumulative-completion research grammar

- Added structural-v4's strict unitless-count rule for full-span present-perfect cumulative
  completion claims: `I have completed|finished|closed N <literal target> so far|to date`.
  Exact proposal values and specific literal targets are required; subset/generic targets,
  non-count kinds, and any unconsumed tail abstain.
- Extended the opt-in isolated adapter to research-adapter-isolated-v2. Mapped compositions prove
  completed/finished/closed relation, value, literal target, and cumulative-marker cues with
  deterministic source ranges while preserving the original proposal, source key, offsets, and
  target provenance.
- Safety exclusions remain explicit: no simple/past-only or modal/negated claims, questions,
  hedges, history tails, coordination, second numbers, subset modifiers, current-total ambiguity,
  measurements, money, or `up to now` (the existing protected-role boundary remains unchanged).
- Independent cumulative panel: baseline clean 12/12 and noisy 6/12; isolated clean/noisy 12/12;
  isolated gained 6 noisy compositions; false-current-state errors remained 0/0.
- Frozen 36-candidate replay: baseline composed 0/36 versus isolated 1/36, with one
  answer-bearing candidate. This remains offline research evidence only.

---

## 2026-08-06 — feat: add mapped isolated scalar research adapter

- Added an opt-in, offline adapter that uses normalized clause text only as a structural-grammar
  probe, then rebuilds any composed identity from the original canonical proposal and literal source
  target. Deterministic character-range mapping preserves original UUID, offsets, source key, and
  target provenance; unprovable mappings and protected semantic roles abstain.
- Mapped results use distinct `research_normalized_structural_grammar` provenance and bounded,
  quote-free receipts. The path has no runtime, persistence, graph, audit, scheduler, settings, or
  LLM integration.

---

## 2026-08-06 — fix: reject subset and semantically empty quantity targets

- Tightened the structural quantity composer to abstain on explicit subset modifiers such as
  `other`/`additional`/`remaining` and generic targets such as `things`/`items`/`ones`. Specific
  targets remain open-world. Bumped structural derivation provenance to `structural-v3`.
- Added a narrow fail-closed adjacent-transposition veto between a literal one-token source target
  and the candidate attribute. It can reject `boosk` versus `books`, but never autocorrects or uses
  the candidate attribute to derive identity.

---

## 2026-08-06 — feat: add pure research scalar clause isolation

- Added an offline clause/evidence isolator with exact original offsets and a separately normalized
  research view. It handles bounded informal surface variants while preserving protected semantic
  roles and rejecting ambiguous corrections, competing numbers, or conjunctions.
- Isolation receipts are frozen, bounded, hashed, and quote-free. The isolator has no runtime,
  persistence, graph, audit, settings, LLM, or NLP-library integration.

---

## 2026-08-06 — feat: add pure research scalar adapter

- Added an offline adapter that validates research candidates through `parse_scalar_row` and
  reuses structural scalar composition without routing, persistence, audit, graph, scheduler, or
  LLM side effects. Receipts are immutable, bounded, and quote-free; claimed UUID/span metadata
  is cross-checked against parser-derived grounding.

---

## 2026-08-06 — feat: compose possessive self measurements

- Added fail-closed structural rules for direct self measurements in the forms `my weight is
  <number> <kg unit>` and `my height is <number> <cm unit>`. The target comes from the grounded
  source noun; model-provided attributes remain non-authoritative.
- Bumped structural derivation provenance to `structural-v2`. Wrong target/unit pairs, unsupported
  units, ranges, temporal tails, collective or owned subjects, questions, uncertainty, history,
  and lists continue to abstain.
- This post-v1 expansion was prompted by the independent generic semantic panel, not LongMemEval
  task text. The unchanged panel moved from 11/12 to 12/12 correct positive identities with zero
  wrong identities and 12/12 negative system non-admissions; promotion remains `not_evaluable`.
---

## 2026-08-05 — feat: wire deterministic typed-scalar shadow telemetry

- Wired the pure deterministic scalar extractor beside the existing committed LLM gate behind
  `MENHIR_SCALAR_DETERMINISTIC_SHADOW` (default off). The shadow runs once after gating and cannot
  alter binding, persistence, projections, authority, recall, LLM calls, or returned results.
- Added bounded, quote-free comparison telemetry with one-to-one exact/aligned agreement,
  router-miss attribution limited to fully eligible episodes, candidate/drop receipts, and
  fail-open error reporting. Recording requires the existing consolidation-audit toggle.
- Forwarded the flag through settings, runtime, scheduled consolidation, and manual Phase 3 runs;
  added default-off, forwarding, privacy, identity, truncation, and fail-open regressions.
- This ships observation only. Deterministic routing, class promotion, and LLM-call savings remain
  unimplemented pending held-out shadow measurements and the plan's pre-registered gates.
---

## 2026-08-02 — feat: namespace as a storage invariant on :Todo

- `:Todo` was the only operational surface ignoring namespace silos. Of 231 nodes, 166 carried
  `namespace='default'` and 65 carried none; the three newest had none, because `add_todo` had no
  namespace parameter and `create_todo` dispatches through the generic `_BACKEND_METHODS` path,
  never reaching `_resolve_namespace`. The populated nodes came from a writer that no longer exists.
- **Backfilled** the 65 nulls to `default` — 41 of them open, so doing this after the read filter
  would have hidden them. Zero nulls remain.
- **Write**: `create_todo` always persists a non-null namespace (explicit -> `x-yawn-namespace`
  header -> `default`). `add_todo` gains an optional `namespace`. Deliberately *not* a required
  argument — rejecting calls that omit it would break the hooks and every current caller, and
  `_resolve_namespace` documents `None` as legitimate global scope for memories.
- **Read**: `list_todos` / `get_todo` gain an opt-in `namespace`. Omitted preserves today's
  unfiltered behavior; supplied narrows to `namespace IN [requested, 'default']` so a client
  pinned via `MENHIR_CLIENT_NAMESPACES` sees the shared bucket rather than nothing. `get_todo`
  enforces only when given and always reports the namespace.
- `group_id` (empty string on all 166 pre-existing nodes) is vestigial and left untouched.
- 11 new tests; two exhaustive-kwargs assertions updated for the added parameter. Verified against
  the live graph: scoped reads still return the 114 shared todos, a foreign-silo todo does not leak
  into another silo's listing, and a wrong-namespace `get_todo` is refused.
- Plan: `.agent/plans/menhir-todo-namespace-invariant.md`.
---

## 2026-08-02 — feat: get_todo, a single-todo read that does not truncate

- Added `get_todo(uuid)` across the stack (`TodoRepository` → `MemoryGraphAdapter` →
  runtime/client backends → `_BACKEND_METHODS` → `GetTodoTool`). The TODO read surface was
  list-only and `list_todos` truncates content at 100 chars, so the body of a long
  multi-part todo was stored in the graph but unreachable through any tool.
- The response includes the edges written at create time — `REFERENCES_FILE` (linked file),
  `CREATED_FROM` (originating episode), `CONCERNS` (entities named in the content) — plus
  age/stale, dates, and the untruncated content.
- `list_todos` now appends a pointer to `get_todo` when any row was truncated, so the
  truncation is discoverable rather than silent. Readonly tier (`get_` prefix, remainder
  rule). Not pinned to `always_visible`; reachable via `search_tools`/`call_tool`.
- 7 new tests in `tests/test_todo.py`; `.agent/endpoints.md` and `.agent/concept-ids.yaml`
  updated, as the SSOT completeness tests require.
---

## 2026-08-02 — fix: enable WAL on the MCP telemetry DB

- **`infrastructure/telemetry/store.py`**: set `PRAGMA journal_mode=WAL` once during `_ensure_ready`,
  the durable fix for "database is locked" contention on `mcp_telemetry.db`. WAL lets readers proceed
  while a writer holds the DB, so the bounded `busy_timeout` in `_connect` stops being the only defence.
  Applied at init rather than per connection because journal mode is on-disk and persistent; a pragma
  failure is logged and swallowed so it can never break store initialization.
---

## 2026-07-29 — fix: fail-closed scalar-history write-side projections

- Keep scalar-history completion retryable across View writes, contributor redraws, count mismatches,
  merge/unmerge receipts, deletion repairs, and typed-persistence markers; malformed source times
  abstain the whole slot and report offending assertion IDs.
- Persist full contributor counts separately from bounded payload/truncation metadata, redraw all
  HISTORY_ENTRY ordinals, normalize `HistoryEntry` and arbitrary mappings before destructive Cypher,
  and preserve TurnEvidence `turn_id` separately from ADMITTED_ON source Episodic UUIDs.
- Decouple advisory history discovery from scalar-state authority and add focused failure/retry,
  20-entry, provenance, deletion, four-flag, malformed-time, and exact-postcard regressions.
- Serialize the duplicate `scalar_history_ops` audit snapshot before the shared `SET n += $extra`
  write, preventing Neo4j from rejecting a map-valued node property. The explicit ephemeral
  Neo4j gate now covers the exact `lme-01493427` postcard replay, full TurnEvidence/Episodic
  provenance, history-aware deletion repair, and namespace isolation.
- Make authority-off history discovery query-dependent by reusing the assertion-embedding search;
  collect only valid matched slots, keep raw observation/state-authority/suppression injection
  authority-gated, and remove namespace-wide history enumeration from recall. Added a shared-
  namespace unrelated-slot and malformed-hit regression while preserving the four-flag matrix.
---

## 2026-07-29 — fix: purge namespace-keyed episode lifecycle residue

- **`memory_graph_adapter.py` and `memory_queries.py`**: include `:Episodic` lifecycle rows keyed
  only by `namespace` in namespace deletion counts and teardown. Failed evidence projections can
  lack Graphiti's `group_id`; leaving one behind made a clean benchmark namespace rebuild succeed
  and then fail its integrity gate on the obsolete pre-reset error.
- **Tests**: lock both the safety-count and scalar-cascade delete queries to the namespace-keyed
  lifecycle clause. The strict zero-failure benchmark gate remains unchanged.
---

## 2026-07-29 — fix: resolve shorthand extraction from adjacent transcript context

- **`graphiti_extraction_patches.py`**: when the existing one-shot relationless repair fires, load
  bounded adjacent transcript context lazily and deliver it through Graphiti's native
  `previous_episodes` channel. Require every context-assisted repair edge to retain a meaningful
  literal anchor from the current turn, preventing prior user or assistant claims from being copied
  into a non-committal response.
- **`turn_evidence_repository.py`, `memory_graph_adapter.py`, `episode_lifecycle.py`, and
  `enrichment_steps.py`**: carry the episode's linked turn-evidence id through the claim boundary,
  retrieve only preceding user/assistant turns from the same namespace and session, and expose
  context-suppression telemetry without adding work to successful first-pass extraction.
- **Tests**: cover the exact stopped LongMemEval `user + 100` failure, native context delivery,
  endpoint grounding, lazy happy-path behavior, namespace/session scoping, and the copied-context
  negative control. Isolated live extraction produced the intended `100 business cards` relation;
  the thank-you control suppressed the copied prior claim and completed empty.
- **`.agent/architecture.md`**: document the bounded repair-context data flow and current-turn
  grounding invariant.
---

## 2026-07-28 — fix: preserve context-resolved combined-extraction endpoints

- Close a combined-extraction edge endpoint when its name is grounded in the previous episodes
  Graphiti supplied to the extractor, not only when it appears literally in the current turn.
  Pronoun and role-label endpoints remain forbidden. This preserves valid antecedent resolution
  such as `Rachel -> Chicago` for "She moved to Chicago." when the model omits Rachel from its
  entity list, avoiding deterministic edge loss and orphan-pruning collapse.
- Add a Python-boundary regression for the exact prior-context/current-pronoun failure shape.
---

## 2026-07-28 — fix: format Uvicorn access records without logging errors

- Configure `uvicorn.access` with Uvicorn's `AccessFormatter`, which expands its positional request
  tuple into `client_addr`, `request_line`, and `status_code` before applying Menhir's access format.
- Add a functional formatter regression covering the internal lifecycle-poll request shape and
  document the centralized logging requirement.
---

## 2026-07-27 — fix: stop embedding vectors from overrunning the extraction context

- Strip embedding vectors in `_safe_to_prompt_json`, the serializer every Graphiti prompt
  routes through. Graphiti hydrates `:Entity` attributes from `properties(n)` and pops only
  its own keys, so menhir's 1536-float `content_embedding` (~31KB serialized) survived into
  `attributes` and was splatted into the dedupe prompt for every candidate. At 15 candidates
  per extracted entity name the assembled request reached 1-3M tokens against a 128K limit;
  enrichment 400'd, the episode was marked FAILED with zero entities, and the memory became
  permanently unrecallable while `add_memory` still reported success. Measured on a live
  failing episode: 484,171 -> 19,391 chars for one extracted name. Both a key-name rule and a
  structural rule are applied so a future vector property does not reintroduce this.
- Add `GRAPHITI_REQUEST_MAX_ESTIMATED_TOKENS` (default 100000), checked against the assembled
  request immediately before the API call, and log the estimate on every response. The existing
  `GRAPHITI_EPISODE_MAX_ESTIMATED_TOKENS` measures episode text, which was ~1% of the payload,
  so it could never catch this. Oversize now raises `GraphitiRequestTooLargeError` naming the
  largest messages, and bypasses the retry loop since a retry only grows the payload.
- Register `graphiti_core.prompts.extract_nodes_and_edges` for prompt patching; it was missing
  from `_GRAPHITI_PROMPT_MODULES` despite the combined-extraction patch routing through it.
- Not addressed here: the 211 already-FAILED episodes still need a re-enrichment pass, and
  `add_memory` still reports success for writes that later become unrecallable.
---

## 2026-07-22 — refactor: decompose large service and infrastructure modules

- Split typed-scalar deterministic rules, assertion persistence/repair, and stateful coordination
  into focused service modules; keep `typed_scalar_perception.py` as the stable public facade.
- Reduce `recall_service.py` to the public dataclass/API and split retrieval policy, reusable
  pre/post operations, and the candidate/scoring/result pipeline into dedicated modules.
- Split SQLite telemetry connection/schema ownership from event, lifecycle, and recall/client
  persistence families; split Graphiti compatibility patches into extraction, model/dedup, and
  LLM-response owners behind the existing facade.
- Split View models, generic writes, scalar authority, and read/query operations; split typed
  assertions into model/query constants, ordinary writes, reconciliation/activation, and repair
  families behind composition facades.
- Split ingest queue lifecycle, enrichment workers, and intake operations; split lifecycle
  consolidation, decay/compression, and conflict workflows behind the existing service dataclasses.
---

## 2026-07-22 — refactor: extract scalar consolidation from scheduler tasks

- Move scalar dirty-target selection, paged typed perception, cursor advancement, duplicate-counter
  retirement, and binding/deletion/merge/orphan repair into `services/scalar_consolidation.py`.
- Keep `consolidate_personal_memory` as the scheduler facade and pass its existing counting LLM
  instance into the scalar runner, preserving one call budget across counter and scalar phases.
- Add architecture coverage preventing scalar implementation details from returning to
  `scheduler_tasks.py`; feature flags, result keys, defaults, and repair ordering remain unchanged.
---

## 2026-07-22 — refactor: enforce the core/MCP boundary

- Move the complete project-ingest workflow—validation, scan/write delegation, narrative queueing,
  timeout/error handling, and structured outcomes—into `services/project_ingest.py`; the MCP tool now
  only adapts backend/session arguments and formats the result.
- Move reader-id normalization into `core/reader_identity.py`, and make core runtime modules consume
  infrastructure telemetry directly instead of importing MCP compatibility exports.
- Remove the core-only MCP framework type import and strengthen architecture tests to reject every
  `core → menhir.mcp` or `core → MCP framework` dependency.
---

## 2026-07-22 — refactor: make recall/trace domain dependencies one-way

- Move `RelevanceBreakdown` and retrieval-trace dataclasses into the neutral
  `domain/retrieval_trace_models.py` owner.
- Remove the old `domain.retrieval_trace` module and migrate all in-repo imports to the canonical
  owner; this cleanup intentionally does not retain a legacy compatibility facade.
- Add architecture and serialization-shape coverage preventing the recall/retrieval-trace cycle from
  returning without changing ranking or trace behavior.
---

## 2026-07-22 — refactor: make config/OAuth dependencies one-way

- Move `AuthMode`, OAuth precedence, `OAuthConfig`, and OAuth environment/snapshot construction into
  `menhir.config`; the config package no longer imports API modules.
- Retain `menhir.api.auth_mode` and the config-related names in `menhir.api.oauth` as compatibility
  exports while API runtime code consumes the config-owned contracts.
- Make OAuth preflight depend directly on `config.oauth` and add architecture coverage preventing a
  config/API cycle from returning.
---

## 2026-07-22 — refactor: make backend/MCP dependencies one-way

- Move request-scoped caller ContextVars and backend credential resolution into neutral `core`
  modules while retaining the existing `mcp.service_access` compatibility surface.
- Move structural-project narrative construction from the MCP tool into
  `services/project_ingest.py`; runtime and MCP now depend on the shared application helper.
- Add architecture tests that reject core imports of MCP service/tool modules and any import cycle
  spanning `menhir.core` and `menhir.mcp`.
---

## 2026-07-18 — feat(view): ScalarStateView kind + entity-anchored subject_uuid keying (A+B)

Pieces A and B of the ScalarStateView plan (`.agent/plans/menhir-scalar-state-view-*`). Offline and
additive — no behavior change to existing kinds.

- **`view_repository.py`**: new `ScalarStateKind` (`kind='scalar_state'`, `lww_register=True`) — an
  entity-linked typed scalar register for the 9 typed ValueKinds, reusing the existing LWW/sig
  supersession machinery. Key discriminator is a canonical hash of `{attribute, scope, value_kind,
  unit}` (collision-safe; readable components kept as `ss_*` props). `record()`/`_key`/
  `_write_version` gain an **optional** `subject_uuid`: when present the `view_key` anchors on the
  resolved entity UUID (with `view_subject` keeping display text); absent = byte-identical legacy
  key; blank raises. `_scalar_norm()` normalizes heterogeneous values (numbers, ranges, booleans,
  string states).
- **`schema.py`**: new `entity_view_subject_uuid_idx` index.
- **`tests/test_scalar_state_view.py`**: 13 offline unit tests. Existing view/counter/metric/
  perception/fold/signature-parity tests unaffected.
- Pieces C (perception extension) + D (recall authority) remain gated pending re-approval.
---

## 2026-07-18 - chore: use public Archolith MCP framework

- **`pyproject.toml`** and **`uv.lock`**: replace the private `cth-mcp-framework` Git dependency with the public `archolith-mcp-framework` `v0.2.0` tag. Menhir retains its legacy import through the framework's compatibility package. The unit-test workflow now resolves the public tag instead of checking out the private repository.
---

## 2026-07-13 — docs: merge/delete lifecycle runbook + data-model closeout (Phase 7, partial)

Phase 7 closeout for the parts that belong to this plan.

- **`.agent/workflows/operations_runbook.md`**: a "Merge / unmerge / delete recovery" section — the
  operator surface for `scripts/unmerge.py` (`--inventory`, `--list`, `--op`, `--legacy-absorbed`),
  the recovery tiers, journal reconciliation after a crash (and why a delete is never auto-re-run),
  the `NEEDS_REVIEW` operator-only escape, and the report-not-cascade Evidence rule. All commands
  documented as dry-run-by-default.
- **`.agent/data_models.md`**: Entity lifecycle fields (`merged_from`, `merge_audit`,
  `last_merge_op_id`, `ttl_expires`, `restored_*`), the `graph_operations` journal table (kinds,
  states, fencing), the lossless snapshot envelope, and the five recovery tiers.

Deferred (recorded in the plan's closeout note): class-specific Fact/Metric stamps and the Metric
drift audit belong to `menhir-metric-provenance-redesign.md`, which is REVISED — OWNER CONFIRMATION
REQUIRED. They are not implemented here to avoid executing an unconfirmed plan.
---

## 2026-07-13 — fix: unmerge lineage cleanup over-matched sibling audit entries

Defect found by the Phase 5–6 review. `restore_merge_snapshot` cleared the survivor's `merge_audit`
with `WHERE NOT x CONTAINS $absorbed` — a bare-substring match over each JSON entry. But an audit
entry embeds the absorbed node's relationships, each with a `peer_uuid`, so when two RELATED nodes
are absorbed into the same survivor, one entry's JSON contains the other's uuid. Unmerging A then
also stripped B's audit entry, silently corrupting B's recoverability record (and mis-classifying it
toward `LINEAGE_ONLY` in the inventory).

The review rated this negligible ("~1/16^32 collision"). That framing was wrong: the trigger is not a
uuid collision but the sibling's uuid *appearing as a peer* — which is correlated with the merge
happening at all, since related nodes are exactly what merges. Reproduced with a live test, then
fixed: the cleanup now matches the serialized `absorbed_uuid` FIELD (`"absorbed_uuid": "<uuid>"`),
which is unique to this absorption's own entry. `merged_from` was already exact and unchanged.

- **`src/menhir/infrastructure/correlation_queries.py`**: match `$absorbed_audit_marker`, not the raw
  uuid substring.
- **Tests**: `test_unmerge_preserves_other_absorptions_audit_when_nodes_were_related` — absorbs two
  related nodes into one survivor, unmerges one, and asserts the sibling's audit entry and lineage
  survive. Closes the review's noted multi-merge test gap.
---

## 2026-07-13 — feat: journaled physical-delete paths (ENTITY_DELETE, SESSION_TTL_DELETE)

Phase 6. Both delete paths were destructive with no durable before-record. The explicit operator
delete ran a bare `DETACH DELETE`. The session TTL sweep was worse: it recorded its audit BEFORE
deleting, from the candidate list — but the mutation re-filters on `scope = 'SESSION'`, so a node
promoted in the race window survived while the audit already claimed it was deleted. It logged its
intent and called it a record. The missing durable-before-delete record is exactly why ~24 nodes
destroyed by the degree-zero orphan cleanup on 2026-07-12 were unrecoverable.

- **`src/menhir/services/delete_coordinator.py`** (new): `DeleteCoordinator` runs both paths as a
  journaled saga — a complete lossless snapshot of every target is committed as PREPARED before
  anything is destroyed (invariant 3), the exact deleted-uuid list comes back FROM the mutation, and
  absence is verified before COMMITTED. `reconcile()` observes a crash-left PREPARED delete: if the
  targets are gone it commits; if any survive it routes to NEEDS_REVIEW and does NOT re-delete
  (blindly re-running a delete could destroy nodes the crash spared).
- **`src/menhir/infrastructure/consolidation_queries.py`**: `delete_entities_returning_uuids` returns
  the uuids actually deleted (not just a count), so the audit records truth rather than intent; a
  target that changed scope in the race window comes back as `skipped`. `newly_unreferenced_evidence`
  REPORTS Evidence that would fall to degree zero but never deletes it — isolation is not
  authorization, which is the exact inference that caused the 2026-07-12 incident.
- **`src/menhir/services/lifecycle_service.py`**: the TTL sweep (`_expire_demoted_session_nodes`) now
  routes through the coordinator and audits only nodes actually deleted; skipped and newly-orphaned
  Evidence are logged, not acted on.
- **Tests**: 9 live Neo4j tests including the true race (a node promoted between the read and the
  write is recorded `skipped`, never falsely deleted), snapshot-outlives-node, evidence reported not
  cascaded, and both crash-recovery directions.
---

## 2026-07-13 — feat: degraded legacy-unmerge lane + merge recoverability inventory

Completes Phase 5. Historical merges (pre-journal) have only a lossy snapshot: a 10-property
allowlist, Entity-only peers, one relationship property, stringified temporals, and no survivor state
at all. They can be PARTIALLY reversed — and the real danger is handing back a partially-restored
graph and letting an operator believe it is repaired. This lane is built to make that impossible.

- **`src/menhir/domain/legacy_snapshot.py`** (new): parses the legacy entry AND enumerates, per
  snapshot, the classes of state it structurally cannot restore (`OMITS_NODE_LABELS`,
  `OMITS_NON_ENTITY_PEERS`, `OMITS_RELATIONSHIP_PROPERTIES`, `OMITS_TYPED_TEMPORAL_VALUES`,
  `OMITS_SURVIVOR_PRE_MERGE_STATE`, …). The oldest entries also predate `survivor_episodes_before`,
  so the MENTIONS rebind cannot be inverted at all — reported as `OMITS_SURVIVOR_EPISODE_BASELINE`.
- **`src/menhir/services/legacy_unmerge_coordinator.py`** (new): `LEGACY_ENTITY_UNMERGE`, journaled
  and atomic like the exact lane, but deliberately hostile to accidents — **manifest-gated** (it
  refuses to touch anything not explicitly named; there is no "reverse everything"), requires
  `acknowledge_degraded=True`, and **every result carries `exact: False`** plus the omission list. It
  does not guess at the survivor's prior state: `survivor_properties` is empty, so the survivor is
  left as-is rather than fabricated backwards.
- **`src/menhir/services/merge_recoverability.py`** (new): read-only inventory classifying every
  absorption into `EXACT` / `LEGACY_SIDECAR` / `GRAPH_SNAPSHOT_ONLY` / `LINEAGE_ONLY` / `MALFORMED`.
  `GRAPH_SNAPSHOT_ONLY` is flagged as a **wasting asset** — that snapshot lives on the survivor and
  dies with it, so the report tells you to run `backfill_merge_audit.py` now. `LINEAGE_ONLY` is
  reported as flatly **not recoverable**; its absorbed before-state is unknown and will not be
  reconstructed from the survivor.
- **`scripts/unmerge.py`**: `--inventory` and `--legacy-absorbed <UUID> …` (the uuids *are* the
  manifest). Dry-run by default; `--execute` acknowledges the degradation.
- **Tests**: 8 live Neo4j tests. The load-bearing ones pin the honesty properties — refuses outside
  the manifest, refuses until degradation is acknowledged, never reports `exact`, leaves the survivor
  untouched, and reports lineage-only merges as unrecoverable.
---

## 2026-07-13 — feat: exact ENTITY_UNMERGE (a real inverse, at last)

`scripts/unmerge.py` restored an absorbed node in FIVE separate statements guarded by "skip if the
node already exists". A crash after the first left a bare node with no edges — and every rerun then
SKIPPED it, so it stayed permanently half-restored, silently. Its snapshot was lossy, and it could
not reverse the survivor at all (its own docstring: "those survivor-side changes CANNOT be reverted
here").

Phase 5 of the merge/delete lifecycle remediation plan. An unmerge is now an exact, journaled,
replayable inverse — or it refuses.

- **`src/menhir/domain/merge_delta.py`** (new): the merge's survivor mutation is a PURE FUNCTION of
  the two pre-merge nodes, so it can be REPLAYED from the lossless snapshot. That gives us the
  invariant-9 test we could not otherwise perform: if the survivor still holds exactly what the merge
  wrote, nothing changed since, and reversing is safe; if it holds anything else, someone edited it
  afterwards and we must NOT clobber them.
- **`src/menhir/infrastructure/correlation_queries.py`**: `restore_merge_snapshot` inverts a merge in
  ONE atomic transaction (Neo4j 5.26 dynamic labels `:$(...)` and relationship types `-[r:$(t)]->`
  keep it fully parameterized — a label or type from a snapshot cannot inject Cypher). It recreates
  the node with exact labels and typed properties, restores every relationship instance, reverses the
  survivor's merge-owned delta, deletes only the bridges and rebound MENTIONS this merge created, and
  removes the absorption from lineage SUBTRACTIVELY so later merges survive.
- **`src/menhir/services/unmerge_coordinator.py`** (new): the ENTITY_UNMERGE saga, with three
  fail-closed guards before PREPARE — the graph must still be in the merge's after-state, the survivor
  must still hold what the merge wrote, and every snapshot peer must still exist. A missing peer is
  refused, never fabricated: the default is all-or-nothing. Supports `--dry-run`, is idempotent, and
  replays correctly after a crash.
- **`scripts/unmerge.py`**: rewritten as a thin CLI that issues NO restoration queries of its own. The
  unaudited direct-write path is GONE. Legacy pre-journal merges are reported honestly as
  not-exactly-reversible rather than half-restored (`--legacy-report`).
- **Tests**: 15 delta unit tests; 7 live Neo4j tests headlined by a true round trip — merge, unmerge,
  and the graph is exactly what it was (labels, typed values, every relationship instance including
  parallel multiplicity, provenance, and the survivor's pre-merge state). Verified load-bearing by
  mutation: disabling the survivor-delta restore makes it fail.
- **Removed `tests/test_unmerge_e2e.py`**: it covered the now-deleted direct-write path, and its
  idempotency test asserted `skipped == 1` — enshrining the very skip-if-exists behavior that left
  crashed unmerges half-restored. Every assertion has a strictly stronger counterpart in the new
  suite (mapping documented in its header).

Remaining for Phase 5: the manifest-gated `LEGACY_ENTITY_UNMERGE` degraded-recovery lane for the
historical lossy snapshots. Until it exists they are inventory-only, and the CLI says so.
---

## 2026-07-13 — fix: merge saga review defects (false drift, abstention fencing, size limit)

Three defects found by an independent review of Phases 3–4, all fixed with regression tests.

- **False NEEDS_REVIEW on a SUCCESSFUL merge** (the serious one). `merge_state_fingerprint` folded in
  `last_merge_op_id`, a survivor-GLOBAL "who touched me last" stamp. When a second merge absorbed a
  different node into the same survivor, it overwrote the stamp — so the first op's after-state check
  failed and a merge that had actually succeeded was quarantined. Reproduced (crash op A before
  COMMIT → merge B into the same survivor → reconcile A → drift). The fingerprint now keys only on
  pair-specific facts (`absorbed_present` + `lineage_recorded`, i.e. `$absorbed IN
  survivor.merged_from`), which uniquely identify *this* absorption; the pair fence already prevents
  a competing op from performing it. `last_merge_op_id` remains as an idempotency aid and audit
  breadcrumb, never a correctness gate.
- **A benign mutation-gate abstention fenced the pair forever.** When the in-mutation `WHERE` failed
  closed (e.g. a node became COMPRESSED between PREPARE and MUTATE), the coordinator marked the op
  NEEDS_REVIEW — quarantining a pair over an outcome with *no graph mutation at all*. Leaving it
  PREPARED would instead retry forever. Now it uses the plan's own terminal `FAILED` state ("no graph
  mutation occurred"), which the unresolved-key index does not fence, so the pair is released. The
  coordinator re-reads the graph and only takes the abstention at its word if the state still matches
  the expected before-state; if the graph moved, it is genuine drift → NEEDS_REVIEW.
- **Invariant 15 was unimplemented.** No snapshot size ceiling existed. Added `MAX_SNAPSHOT_BYTES`
  (8 MiB), `SnapshotTooLargeError` (a `SnapshotSchemaError` subclass, so existing fail-closed handlers
  still catch it), and the `MERGE_SNAPSHOT_TOO_LARGE` abstention reason. Enforced in `dumps()` so every
  writer inherits it, and enforced by **abstaining before PREPARE — never truncating**: a truncated
  snapshot silently destroys the inverse it exists to guarantee. `snapshot_size_bytes()` added for
  observe-mode reporting of near-limit high-degree hubs.
---

## 2026-07-13 — feat: lossless merge snapshots + journaled ENTITY_MERGE saga

The legacy merge deleted the absorbed node and THEN wrote a best-effort, failure-swallowing
telemetry row (`record_merge`, wrapped in try/except so "telemetry must never break the merge").
A crash — or a sidecar failure — between those two steps destroyed the node with no durable
snapshot: unrecoverable. And the snapshot it did write was lossy (10-property allowlist,
Entity-only peers, one relationship property, stringified temporals, no survivor state), so an
unmerge could never be an exact inverse.

Phase 4 of the merge/delete lifecycle remediation plan (workspace-root
`.agent/plans/menhir-merge-delete-lifecycle-remediation-2026-07-13.md`).

- **`src/menhir/domain/merge_snapshot.py`** (new): versioned, checksummed, lossless codec. Neo4j
  temporal/spatial values round-trip to the SAME driver types (never stringified); `properties(n)`
  is captured whole (no implicit allowlist — the excluded set is named in
  `SYSTEM_MANAGED_PROPERTIES` and tested); every relationship INSTANCE is preserved, so parallel
  edges and relationship properties survive. Unsupported version or bad checksum fails closed.
- **`src/menhir/infrastructure/correlation_queries.py`**: `capture_node_state` /
  `capture_merge_snapshot` read both identities' complete state (all labels, all properties, every
  incident relationship regardless of peer label, peer uuid/labels/identity). The survivor is
  snapshotted too — reversing a merge means reversing its delta, not just recreating the absorbed
  node. `merge_entity` accepts `operation_id` and stamps `survivor.last_merge_op_id` so a replay
  recognizes its own completed work. `fetch_merge_state` provides the saga's before/after state.
- **`src/menhir/services/merge_coordinator.py`** (new): the ENTITY_MERGE saga —
  ELIGIBLE → SNAPSHOT → PREPARED → MUTATE → VERIFY → COMMITTED, with `reconcile()` replaying rows
  left PREPARED by a crash. The recovery snapshot is durable *before* the graph is touched
  (invariant 3); only an exact after-state match may COMMIT (invariant 5); drift is quarantined as
  NEEDS_REVIEW and never auto-repaired.
- **`src/menhir/infrastructure/graph_operations.py`**: `ENTITY_MERGE` added to the closed kind enum.
  Its `target_key` is the normalized (order-independent) pair key, so the existing unresolved-key
  index fences a drifted pair against competing merges. `METRIC_WRITE` preserved verbatim
  (invariant 13).
- **`src/menhir/services/correlation_service.py`**: a judge-confirmed merge now executes through
  the coordinator, not the raw repository primitive — new merges cannot use the legacy unaudited
  path. A saga abstention falls through to conflict rather than silently dropping the pair.
- **Tests**: 19 codec unit tests; 7 live Neo4j saga tests (snapshot durable after the node is gone;
  PREPARE failure mutates nothing; crash-after-mutation replays as COMMITTED; a drifted pair is
  quarantined, never committed; an unresolved op fences the pair in both directions).

Known gap (tracked for Phase 5/6): fencing is by pair key only. Plan invariant 14 also calls for
fencing each participant UUID individually, which needs a journal schema change; a merge of A+B does
not currently fence an unrelated merge of B+C.
---

## 2026-07-13 — feat: mutation-time merge-eligibility gate

`merge_entity` matched on uuid + `:Entity` label only — it enforced NO eligibility. A stale
discovery result, a direct repository caller, or a node whose freshness/scope/flag changed after
discovery could drive a destructive merge with no recheck (violating remediation invariant 7). The
service-level vetoes (promoted/ineligible/co-mention/anchor) never checked freshness, namespace
match, `user_flagged`, or conflict state at all.

Phase 3 of the merge/delete lifecycle remediation plan (workspace-root
`.agent/plans/menhir-merge-delete-lifecycle-remediation-2026-07-13.md`). "Option A" semantics
(owner-approved): pure tightening that preserves current auto-merge timing — fresh entities are
SESSION-scoped with unstamped freshness, so unstamped freshness is treated as ACTIVE and SESSION is
allowed; see the invariant-8 note in the plan.

- **`src/menhir/domain/merge_eligibility.py`** (new): one pure policy — `NodeSignals` → `evaluate()`
  → `MergeEligibility(allowed, reason_code, diagnostics)` with stable reason codes. Hard-vetoes:
  missing node, same uuid, structural/path/View role, namespace mismatch, COMPRESSED/GONE freshness,
  PROMOTED scope, `user_flagged`, protected conflict (`pending_llm_review`/`unresolved`).
- **`src/menhir/infrastructure/correlation_queries.py`**: `evaluate_merge_eligibility` gathers both
  nodes' signals in one read and maps through the policy. `merge_entity` runs it as a fail-closed
  preflight and returns a structured abstention (`{"merged": 0, "reason": <code>}`) without mutating;
  the mutation additionally repeats the mutable predicates in its `WHERE` (defense in depth against a
  concurrent change in the race window → `ELIGIBILITY_CHANGED_AT_MUTATION`).
- **`src/menhir/infrastructure/memory_graph_adapter.py`**: delegates `evaluate_merge_eligibility`.
- **Tests**: 17 policy unit tests (`tests/test_merge_eligibility.py`); 9 live Neo4j gate tests
  (`tests/test_merge_eligibility_live.py`) proving each unsafe state abstains with the right reason
  and leaves the absorbed node intact, plus an eligible-pair positive control. Two repository unit
  tests updated for the new preflight query in the sequence (stubs only; merge assertions unchanged).

---

## 2026-07-13 — fix: atomic Metric changed-version write + cardinality-aware reconciliation

A changed Metric write created the new current version and marked the prior one noncurrent
in **two separate** `execute()` calls (`_write_version`). A crash between them left BOTH
versions current, and `fetch_metric_state`'s `ORDER BY created_at DESC LIMIT 1` then returned
the new node as a clean after-state — so the saga could mark a two-current graph COMMITTED.

Phase 2 of the merge/delete lifecycle remediation plan (workspace-root
`.agent/plans/menhir-merge-delete-lifecycle-remediation-2026-07-13.md`). The working saga
(PREPARED→MUTATE→VERIFY→COMMITTED, frozen-UUID replay, stale-skip, NEEDS_REVIEW fence, the
`METRIC_WRITE` kind string) is preserved unchanged; only the split mutation and the
reconciliation fingerprint are corrected.

- **`src/menhir/infrastructure/view_repository.py`**: create-and-supersede is now ONE atomic
  Cypher statement. Two `FOREACH`-over-`CASE` guards replace `WITH n WHERE $emb IS NOT NULL`
  (a `WHERE` filters the row out of the pipeline, which for a null embedding — every Metric —
  would drop `n` before the supersede clause; `FOREACH` applies conditional writes without
  gating the row). `fetch_metric_state` now returns `current_count` (via `collect`/`size`)
  instead of `LIMIT 1`, so a duplicate-current set can no longer be read as a clean single
  current.
- **`src/menhir/services/metric_write_coordinator.py`**: `state_fingerprint` folds in
  `current_count` (defaults to 1, so existing single-current callers and fakes are unchanged);
  the expected after-state asserts exactly one current. A graph with two currents no longer
  matches the expected after-state and routes to NEEDS_REVIEW.
- **`tests/test_metric_write_coordinator.py`**: fingerprint is now current-set-cardinality
  sensitive.
- **`tests/test_metric_coordinator_live.py`** (real Neo4j): a changed write leaves exactly one
  current; a pre-existing duplicate-current graph routes the changed write to NEEDS_REVIEW
  instead of COMMITTED.

---

## 2026-07-13 — fix: decay projection carries every lifecycle-policy input

The decay candidate projection (`fetch_decay_candidates`) omitted `type`,
`rehydration_count`, and `target_date_passed`. `LifecycleService` defaults a missing
`type` to `SEMANTIC`, so the active compression sweep evaluated **every** candidate
under SEMANTIC thresholds regardless of its real type (IDENTITY, TEMPORAL, PROCEDURAL,
...), and the `REHYDRATION_EXEMPT_COUNT` gate never fired because `rehydration_count`
defaulted to `0` at the policy boundary. Both are active correctness bugs, not latent
deletion risk — compression is enabled. Physical deletion remains disabled.

Phase 1 of the merge/delete lifecycle remediation plan (workspace-root
`.agent/plans/menhir-merge-delete-lifecycle-remediation-2026-07-13.md`).

- **`src/menhir/infrastructure/consolidation_queries.py`**: `fetch_decay_candidates`
  now projects `type`, `rehydration_count`, and `target_date_passed`, reusing the
  canonical derivations from `cypher.py` (`ENTITY_METADATA_FIELDS`). `target_date_passed`
  is computed in Cypher (`date(n.target_date) < date()`), consistent with the rest of
  the system; `_run_decay` already enriches `last_accessed_days_ago`.
- **`tests/test_decay_logic.py`**: projection contract test asserting the query exposes
  every policy alias, so a future edit that drops one fails.
- **`tests/test_lifecycle_service.py`**: two `apply_decay` boundary tests — one proving
  the complete input dict (incl. the enriched and newly-projected fields) reaches
  `should_compress`, one proving a rehydrated node at `REHYDRATION_EXEMPT_COUNT` is now
  protected from compression end-to-end.

## 2026-07-13 — feat: tier-scoped `tools/list` on the remote MCP surface

`tools/list` over `/mcp-http` and `/mcp/` advertised all 44 tools to every caller
regardless of auth tier. Invocation was already gated (`contracts.py` raises
`PermissionError` when a token's tier is below a tool's `required_tier`), but the
advertised catalog was not — so a low-tier client saw, and could try, tools it could
never call. Now `readonly` sees 15 tools, `agent` 26, `operator` all 44.

Beyond defense in depth, this is a context/accuracy fix: tool schemas are re-sent every
turn, and small models degrade at tool selection as the catalog grows. A local
Qwen3.5-9B agent on the `agent` tier now loads 26 tools instead of 44.

- **`src/menhir/api/mcp_remote.py`**: new `TierFilteredFastMCP`, a `FastMCP` subclass
  overriding `list_tools()` to filter by `get_request_tier()` against each tool's
  `required_tier` (unmapped tools default to `agent`, matching the invocation gate). Used
  by both the SSE and streamable-HTTP builders. An **empty** tier — local stdio trust
  (CT-002) or no-auth loopback — is deliberately not filtered, mirroring the invocation
  gate; a test pins this.
  Note: the gateway's `always_visible` pinning in `mcp/server.py` never applied to the
  remote surface and structurally could not — the remote uses the MCP SDK's `FastMCP`
  (`mcp.server.fastmcp`, no tool-transform hook), while the gateway uses the separate
  `fastmcp` v2 package. Overriding `list_tools()` is the only seam available there.
- **`tests/test_mcp_remote.py`**: 4 new tests (readonly/agent/operator/empty-tier);
  existing construction test repointed at `TierFilteredFastMCP`.
- **`.agent/endpoints.md`**: documented tier-scoped `tools/list` under the auth section.
  (The pre-existing claim that remote MCP is "narrower than stdio by design" was untrue
  before this change; it now holds for non-operator callers.)

## 2026-07-13 — feat: Metric class separation (instrumentation out of recall)

Instrumentation counters (failure/revision telemetry, perception run-tallies) are
moved out of the `:Entity` semantic-recall layer into a dedicated `:Metric` class,
so they stop competing with real memories in recall. Of 313 view nodes in prod,
only ~4 are real user facts; the rest is instrumentation. Landed:

- **Saga sidecar** (`graph_operations`, `metric_receipts`, `migration_batches`): a
  recoverable cross-database saga journal — the durable before-mutation record whose
  absence made the 2026-07-12 orphan-cleanup deletions unrecoverable. Append-only
  receipts, SHA-anchored batches, fencing.
- **`ViewClass{FACT,METRIC}` seam**: `ViewRepository` writes `:Entity` (fact) or
  `:Metric` (instrumentation) through a closed label allowlist. Label-scoped
  supersession + current-lookup, so a fact and a metric with the same key are
  independent. Metrics carry no `name_embedding` and no `MENTIONS`, excluded from
  semantic recall by construction. `:Metric` schema constraint + indexes added.
- **`MetricWriteCoordinator`**: every Metric write is a PREPARED→MUTATE→VERIFY→
  COMMITTED saga with fingerprint drift detection, fail-closed preconditions, a
  widened fence, orphan-receipt exclusion, and crash-recovery replay. Cutoff-bound
  telemetry folds; an absolute-recompute path for the (current) no-prune case.

- **Producers routed**: both telemetry bridges fold through the coordinator's
  absolute-recompute path (embedding dropped entirely — metrics never rank), and the
  perception/correction run-tallies route through an injected `run_tally`. All new
  instrumentation writes land as `:Metric`.
- **Durable fact provenance**: fact versions now store a sorted, deduplicated
  `episode_uuids` list and an exact `supporting_event_count`. Evidence used to live
  only in `MENTIONS` edges, so reaping an episode silently drained a fact's provenance
  while its summary kept claiming the supporting events. Unchanged-value rewrites union
  the UUIDs inside one Cypher statement (no read-modify-write race); missing episodes
  stay counted and are reported, and `MENTIONS` is repaired if the episode returns.
- **Recapture tooling** (`scripts/metric_recapture.py`): `plan` (read-only classifier +
  whole-batch preflight → reviewable manifest with per-node fingerprints), `apply`
  (deletes strictly the reviewed UUID list, refusing on any drift, and requiring a
  backup), `verify` (residual scan). Scoped to the provably re-foldable telemetry
  sources only; run-tallies are left to supersede themselves out. **Not yet run against
  prod** — pending owner go/no-go. Dry-run: 288 candidates, preflight clean, zero
  overlap with the protected facts/registers.

Hardened across four adversarial review rounds; ~75 metric-specific tests (offline +
live against a dedicated test Neo4j). The one-time migration of existing instrumentation
nodes is a **recapture** (delete regenerable nodes under a backup, re-fold as `:Metric`)
rather than a reversible saga — the nodes are folds over retained telemetry, so recapture
IS the recovery path.

## 2026-07-13 — fix: remove unsafe degree-zero orphan cleanup (P0)

- **Removed `cleanup_orphan_subgraphs()`** from the decay sweep. It inferred physical-
  deletion eligibility from node isolation alone — an unbounded global `MATCH (n:Entity)`
  `DETACH DELETE` with no check on freshness, memory type, age, sharpness, or the deletion
  gate. Its first real-database execution deleted ~29 isolated production nodes (5
  recoverable from the merge sidecar, ~24 not). Deleted the function, the
  `memory_graph_adapter` passthrough, the lifecycle call site, the `orphan_cleanup_enabled`
  setting, and `MENHIR_ORPHAN_CLEANUP_ENABLED` parsing. A normal decay sweep can no longer
  delete a node for being isolated; an isolated node (e.g. a sole neighbour left by
  `bridge_and_delete`) is now benign.
- `DecayResult.orphan_subgraphs_cleaned` is retained and hard-pinned to `0` for
  output/telemetry/replay compatibility; field removal is a separate follow-up.
- Physical deletion, if ever built, will go through an explicit terminal-state reaper
  (`.agent/plans/menhir-terminal-reaper.md`); degree is never deletion authorization.
- Supersedes the interim `MENHIR_ORPHAN_CLEANUP_ENABLED=false` containment. Plan (workspace-
  root artifact): `.agent/plans/menhir-orphan-cleanup-removal.md`, part of the split
  merge/decay/delete lifecycle remediation (`.agent/plans/menhir-orphan-cleanup-rewrite.md`
  index). Source: the merge/decay/delete lifecycle review (Codex, 2026-07-12).

## 2026-07-12 — feat: rich console dashboard + memory-content privacy redaction

- **Console dashboard** (`menhir console` / `start-server.ps1 console`): a live `rich`
  operator view — server/neo4j/ready state, queue + enrichment + scheduler metrics from
  `/api/ready` + `/api/stats`, and a live tail of `logs/server.log`. Uses the `rich`
  library already installed via typer (no new dependency). `start-server.ps1 console` now
  ensures the server is up (starts it in the background if needed) then attaches the
  dashboard; quitting (`q`) leaves the server running. The dashboard sends the
  least-privileged configured API key (read-only > operator > agent) so it works against a
  STATIC/authed server. ASCII-only rendering; rich substitutes safe box chars on legacy
  Windows consoles.
- **Privacy redaction** (`MENHIR_PRIVACY_REDACT`, default off): hides memory *contents*
  (content, summary, previews, names, graph node labels) at display time — the console log
  tail and the explorer web UI — for screen-sharing/demos. Log files and Neo4j are
  untouched. Central redactor in `src/menhir/privacy.py` (single source of truth).
  - Console: `p` key toggles redaction live (badge shows PRIVACY ON/OFF).
  - Explorer: server-side redaction so content never reaches the browser; a header toggle
    button + `menhir_reveal` cookie flip it per browser, but the cookie can only *reveal*
    on a loopback bind (privacy is not cookie-defeatable on a remote bind). Structural
    fields (uuid, scope, labels, timestamps, counts, relationship types) are never redacted
    so the graph stays navigable.
- Tests: `tests/test_privacy.py` (redaction unit), + explorer redaction/reveal-cookie/graph
  -label/toggle tests. 91 affected tests green.
- Docs: operations_runbook.md (console dashboard + privacy), security-posture.md. Plan:
  `.agent/plans/menhir-console-dashboard-and-privacy-plan.md`.

## 2026-07-12 — feat: seamless server lifecycle — console (live output), logs, one-line status

- `scripts/start-server.ps1` gains two actions and sharper existing ones:
  - **`console`** — foreground launch with **live output**. Ensures Docker/Neo4j, runs
    `serve-watch` in the current console (logging already writes to console + files), and
    stops cleanly on Ctrl+C (serve-watch's SIGINT handler forwards the stop and releases
    its pid files). Refuses if a server is already running, pointing at `stop` / `logs`.
  - **`logs`** — live-tail `logs/server.log` (`Get-Content -Wait`) for the background mode.
  - **`restart`** — now waits for the previous server to release the bind port
    (`Wait-ForServerStopped`) before starting, so a fast restart no longer races the
    watchdog into a port-in-use stop.
  - **`status`** — collapsed to one line:
    `menhir  server=PID …  watchdog=PID …  bind=host:port  neo4j=up  http=ready`.
- Background `start` and the logon scheduled task are unchanged.
- Docs: `.agent/workflows/operations_runbook.md` action list + console/foreground section.
- Verified: `status` (server=PID 40752 neo4j=up http=ready), `console` refuse-guard,
  `logs` path read, and PowerShell parse-check clean. Follow-up from TODO b33fc46f.

## 2026-07-12 — feat: mount explorer into main app (unified lifecycle), remove standalone :8787

- The graph explorer is now mounted into the combined FastAPI app at `/explorer` on the
  API port (default `127.0.0.1:8090`) instead of running as a separate `menhir-explorer`
  process on `:8787`. It inherits the backend's supervised lifecycle (watchdog,
  crash-restart, pid tracking, Docker/Neo4j readiness, logon auto-start, reboot recovery)
  and shares the runtime's single Neo4j pool (`ctx.built.neo4j`).
- Mounted candidate approve/reject now uses the **live** runtime Graphiti client
  (`ctx.built.graphiti_client`) so contradiction checks run for real, versus the
  standalone explorer's `UnavailableGraphitiClient` no-op.
- Mechanic: routes extracted into a module-level `APIRouter` (`create_explorer_router()`)
  with literal `/explorer/*` paths and included on the main app — no template/JS URL
  changes, and avoids the Starlette sub-app-lifespan gotcha. New
  `explorer/integration.py:mount_explorer(app)`; wired in `api/server.py` behind
  `MENHIR_EXPLORER_ENABLED` (default true), skipped under backendless startup scopes.
- **Auth hole closed:** `BearerAuthMiddleware` previously enforced only `/api/*` and
  `/mcp*`, leaving all other paths open. `/explorer` and `/explorer/candidates/*` are now
  gated exactly like `/api/*` (only `/explorer/static/*` exempt). Loopback `AuthMode.NONE`
  stays open; non-loopback binds require the API credential — no more unauthenticated
  remote graph reads or candidate writes.
- Removed the standalone explorer: dropped the `menhir-explorer` console script, the
  `run()` entrypoint, and `MENHIR_EXPLORER_HOST`/`MENHIR_EXPLORER_PORT` handling. Deleted
  dead `scripts/start-server.sh` (referenced the old `cth_mcp_memory.cli` module and a
  hardcoded venv path). `explorer/app.create_app()` retained for tests only.
- Tests: explorer app (4) + candidates (7) refactored for the router; added 6 auth-gating
  tests (`tests/test_api_auth.py`) covering token-required vs loopback-open and
  static-exempt. Full offline unit suite green (1532 passed, 4 skipped).
- Docs: `.agent/architecture.md` §6, `README.md`, `docs/security-posture.md`,
  `docs/runbooks/local-operator-hardening.md`, and `.agent/project.toml` updated to the
  mounted, auth-gated posture. Plan:
  `.agent/plans/menhir-explorer-mount-lifecycle-plan.md`.

## 2026-07-12 — build: remove langfuse dependency, upgrade graphiti-core to 0.29.2

- Removed `langfuse` from `pyproject.toml`/`uv.lock` (single-user deployment, not
  currently needed). No code change required: `observability.py` already guards the
  import behind `except ModuleNotFoundError` and gates all usage behind
  `langfuse_enabled()`, so removal is a clean no-op fallback to plain `AsyncOpenAI`.
  Also dropped 8 langfuse-only transitive deps (OpenTelemetry exporter chain,
  protobuf, wrapt).
- Upgraded `graphiti-core` from `0.28.2` to `0.29.2` per
  `.agent/reviews/menhir-graphiti-0.29-dependency-probe-2026-07-12.md`. Updated
  `_patch_graphiti_dedupe_resolutions()` to the 0.29 `NodeDuplicate` shape
  (`duplicate_candidate_id: int`, `-1` = no duplicate) — no compatibility shim kept
  for the pre-0.29 `duplicate_name: str` shape (single-user deployment, one supported
  version). Bumped the patch module's version guard to `0.29.x`.
- Full offline suite green on the correct `.venv` interpreter: 2852 passed, 32 skipped,
  0 failed. **Remaining gap:** no live canary yet (a real `add_episode` + search against
  live Neo4j/LLM extraction in a disposable namespace) — offline tests don't exercise
  that path.
- Process note: bare `python` on this machine resolves to a separate global
  interpreter with its own stale site-packages (still had `graphiti-core==0.28.2`
  after this same session's `uv.lock` bump). `pytest.ini`'s `pythonpath = src` masks
  this for the local package but not third-party deps — always invoke tests via
  `.venv/Scripts/python.exe -m pytest` or `uv run pytest`, never bare `python`.

## 2026-07-12 — security: OAuth settings snapshot and embedded-AS hardening

- Added typed OAuth, embedded-AS, trusted-proxy, CORS, startup-scope, and instance settings to `MemorySettings`, with fail-closed bounds and HTTPS validation.
- Routed the HTTP auth surface, backend runtime, OAuth stores/signing key/rate limiters, diagnostics, and health metadata through one startup snapshot.
- Added trusted-proxy peer allowlisting and hardened consent HTML against caching, framing, referrer leakage, and content sniffing.
- Gated the production JWKS endpoint on embedded-AS enablement and pinned Starlette above GHSA-86qp-5c8j-p5mr.
- Pinned `cth-mcp-framework` to its exact GitHub commit and regenerated `uv.lock`,
  restoring frozen installs with Starlette 1.3.1.
- Refreshed all compatible lockfile dependencies, clearing the third-party
  `pip-audit` findings without crossing the Graphiti, Langfuse, or Neo4j major-version bounds.
- Upgraded the Neo4j Python driver to 6.2 while retaining the supported Neo4j
  5.26 LTS database server.
- Added focused snapshot, TLS, proxy, and consent-header regression coverage and updated OAuth operator documentation.

## 2026-07-12 — fix: remaining test-suite red (TestDecayLLMWiring, real scheduler network call, flaky heartbeat timing)

Chased the full local suite to green (1520+ passed, 0 failed) after Phase 4. Three
separate, previously-flagged-as-follow-up issues, none related to SSOT-01..13:

1. **`TestDecayLLMWiring` (4 failures)**: not an LLM-wiring bug -- `compress_calls` was
   empty, meaning the LLM was never even called. Root cause: the test's
   `_setup_compressible_candidate` fixture set `stub_graphiti.search_scored_results`
   (4 similar-node tuples, intending `sharpness = 1/(1+4) = 0.2`), but production's
   `LifecycleService._count_similar_nodes` was rewritten under the F2 "lawful sharpness"
   effort to call `count_similar_by_cosine` instead -- a different stub field
   (`count_similar_by_cosine_results`) that the fixture never set, so it silently
   defaulted to 0 similar nodes -> sharpness 1.0 -> `should_compress()` always False.
   The fixture had gone stale relative to already-shipped production behavior. Fixed by
   also setting `count_similar_by_cosine_results = 4` in the fixture.
2. **`test_returns_llm_summary` hang** (previously tracked as a separate, un-root-caused
   issue): not a hang, but a real 30-second delay. `_build_llm_adapter()`'s
   `base_url="http://127.0.0.1:8081/v1"` is one of `should_use_scheduler`'s recognized
   local-scheduler defaults, so `OpenAIStyleChatBackend._resolve_base_url` called the
   REAL `acquire_llama_url_async` (not mocked by this test) -- a genuine `httpx` POST to
   a scheduler that isn't running in the test env, which only falls back to the
   configured URL after its full 30s timeout. Added an autouse fixture in
   `TestCompressContentUnit` that patches `acquire_llama_url_async` to return the
   fallback immediately by default; `test_uses_scheduler_acquired_base_url_for_chat_client`
   (which deliberately exercises real scheduler-acquisition behavior) still overrides it
   with its own nested patch. The whole 16-test class now runs in 0.66s, down from
   30s+ per affected test.
3. **`test_maintenance_scheduler_heartbeat_keeps_lease_alive_during_long_job` flake**:
   passed standalone but flaked once during a 541s, 1500+-test serial run. Real
   wall-clock sleep windows (0.1s heartbeat / 0.3s lease / 0.6s job / 0.4s check) left
   thin margins that system load during a long run could blow through, without any
   actual scheduler bug. Doubled every window (0.1s heartbeat unchanged, 0.6s lease,
   1.2s job, 0.8s check) to give heartbeat ticks (~6 renewals per lease window instead
   of ~3) comfortable slack while preserving the exact ordering/intent the test checks.

## 2026-07-12 — fix: SSOT-10 tool/feature/endpoint/concept registries disagreed with runtime

The runtime registers 43 tools (42 at SSOT-review time, +1 from the promote_memory tool
added earlier this session) and 9 resources via `menhir.mcp.tools.ALL_TOOLS`, but every
external surface describing that registry had drifted from it independently:
`explorer/feature_taxonomy.py` omitted 8 registered tools and listed 2 phantom ones
(`memory_gateway`, `recover_memory`) that were never actually registered;
`.agent/endpoints.md` had documentation sections for only 31 of 42 tools;
`.agent/concept-ids.yaml` had `mcp.tool.*` concept-id entries for only 15 of 42, plus was
missing `model.todo` entirely; `README.md`/`.agent/architecture.md` still claimed "23
tools".

Did not build a doc-generation pipeline off the registry (a much larger feature than this
pass scoped for). Instead fixed all four surfaces to match `ALL_TOOLS` as of now, and
added regression tests that fail the moment a tool is added/removed without updating
docs -- which is the finding's actual ask ("a completeness test that fails on drift").
New `tests/test_registry_completeness.py` (regex-based, not PyYAML-based, since PyYAML
isn't a declared dependency) checks endpoints.md and concept-ids.yaml coverage in both
directions (missing AND phantom entries); `tests/test_feature_taxonomy.py` gained the
same two-directional check for the Explorer taxonomy.

## 2026-07-12 — fix: SSOT-12 duplicated symbol-path construction

`infrastructure/project_scanner.py::_sym_path` and
`infrastructure/structure_queries.py::_symbol_path` were two independent copies of
the exact same fully-qualified-symbol-path logic (one computed at scan time, the
other at query/write time) that could silently diverge if edited separately.
Extracted `domain/utils.py::symbol_structure_path(file_path, name, parent)` --
takes plain strings, not a `SymbolEntry` instance, so it stays a domain-layer
utility with no dependency on the infrastructure-layer scanner dataclass. Both
call sites now delegate to it. Added `TestSymbolStructurePath` in
`tests/test_utils.py` proving all three (the two wrappers plus the shared
function) agree on the same symbol corpus.

## 2026-07-12 — fix: SSOT-11 MEMORY_RETURN_FIELDS missing processing-detail fields

`MEMORY_RETURN_FIELDS` (`infrastructure/cypher.py`, used by fetch_recent/flagged/
by_scope/by_type/by_uuid) omitted `processing_substage`,
`processing_substage_started_at`, and the four active-LLM fields
(`processing_llm_active_task/kind/model/endpoint`) that `EPISODE_PROCESSING_FIELDS`
already carried -- the two "full projection" constants had silently drifted.
Extracted `_PROCESSING_DETAIL_FIELDS` as the shared base of processing fields common
to both; each constant now spreads it in and adds only its own genuinely different
bits. Deliberately kept `processing_attempts` as two separate expressions per view
(raw in `MEMORY_RETURN_FIELDS`, coalesced-to-int in `EPISODE_PROCESSING_FIELDS`) --
that's a pre-existing, intentional difference, not drift.
`MEMORY_RETURN_FIELDS` grew from 28 to 41 fields; all existing
`tests/test_cypher.py::TestFieldConstants` checks (min-count, alias-present,
no-duplicate-alias) still pass unmodified. Added
`test_memory_return_fields_is_processing_field_superset` to lock in the
field-superset invariant going forward.

## 2026-07-12 — fix: SSOT-13 version drift (0.2.0 vs Explorer's 0.1.0, stale title)

Three separately-hardcoded version literals had drifted: `pyproject.toml` (`0.2.0`,
canonical), `menhir/__init__.py::__version__` (`0.2.0`, a duplicate literal), and
`explorer/app.py`'s `FastAPI(version=...)` (`0.1.0`, already stale). Fixed by making
`__version__` resolve once via `importlib.metadata.version("menhir")` (falls back to
`"0.0.0-dev"` when not installed) and having `api/server.py` and `explorer/app.py` both
read `menhir.__version__` instead of hardcoding their own. Also fixed Explorer's stale
FastAPI `title="cth.mcp.memory explorer"` -> `"menhir explorer"`. Left `api/server.py`'s
`title="yawn-memory"` alone -- that's the registered MCP server name
(`tests/test_mcp_remote.py`/`test_mcp_server.py` assert on it), a separate naming
decision, not the version-drift bug this finding targets.
`tests/test_scaffold.py::test_version` updated from a literal `"0.2.0"` assertion to
"resolves to a non-empty string" -- deliberately, since pinning a duplicate literal in
the test would recreate the exact drift this fix removes.

## 2026-07-12 — fix: SSOT-07 boolean parser drift (MENHIR_CLIENT_TOKENS_ENABLED=on) + dead env-var doc sweep

Fixed the concrete, reproduced bug from the SSOT review: `MENHIR_CLIENT_TOKENS_ENABLED=on`
resolved to `True` via `api.client_token_store.client_tokens_enabled()` (its own ad hoc
parser included `"on"`) but `False` via `MemorySettings.client_tokens_enabled` (which
didn't) -- the two could silently disagree on the exact same env value. Extracted
`parse_bool_env()` in `config/settings.py` as the one canonical boolean parser
(`"true"`/`"1"`/`"yes"` -- `"on"` deliberately excluded, since no flag in this codebase
documents it as accepted) and routed all 20 `MENHIR_*_ENABLED`-style flags in
`MemorySettings.from_env()` through it. `client_token_store.client_tokens_enabled()` no
longer re-reads the env var itself; it delegates to
`MemorySettings.from_env().client_tokens_enabled`, so the two paths can never diverge
again. Regression tests added in `tests/test_settings.py` and
`tests/test_client_token_store.py`, both parametrized over `"on"` to lock in the fix.

Also swept docs/`.env.example` for dead env-var references (grepped `src/` to confirm
what's actually read vs merely documented): `.env.example`'s commented-out
`YAWN_MEMORY_MCP_TELEMETRY_DB`/`YAWN_MEMORY_MCP_TIMEOUT`/`YAWN_MEMORY_EXPLORER_HOST`/
`YAWN_MEMORY_EXPLORER_PORT` were dead (real names are `MENHIR_MCP_TELEMETRY_DB`/
`MENHIR_MCP_TIMEOUT`/`MENHIR_EXPLORER_HOST`/`MENHIR_EXPLORER_PORT`) -- fixed.
`.agent/architecture.md` and `.agent/data_models.md` advertised
`GRAPHITI_LLM_BASE_URL`/`GRAPHITI_LLM_API_KEY`/`GRAPHITI_LLM_CHAT_MODEL`/
`GRAPHITI_EMBED_BASE_URL`/`GRAPHITI_EMBED_API_KEY`/`GRAPHITI_EMBED_MODEL`/`OPENAI_BASE_URL`,
none of which are read anywhere in `src/` -- corrected (the `GRAPHITI_*` vars only ever
select a provider name; the endpoint/key/model come from that provider's own settings,
e.g. `OPENAI_*` or `LOCAL_LLM_*`). `README.md`/`.agent/data_models.md` now lead with the
canonical `LOCAL_LLM_*` names, noting `LLAMA_*` as the still-accepted legacy alias.

**Known follow-up, not fixed here**: routing OAuth/client-token modules
(`api/oauth.py`, `oauth_authorize.py`, `oauth_token.py`, `oauth_as_register.py`,
`oauth_rate_limit.py`, `auth_code_store.py`, `server.py`, `routes.py`) through a
`MemorySettings` snapshot instead of each re-reading `os.getenv` directly. On
inspection this needs ~10 new `MemorySettings` fields and touches 6 auth-critical
files -- bigger than "mechanical," scoped out of this pass rather than rushed.
`oauth_rate_limit.py`'s `MENHIR_TRUSTED_PROXY` parser has the same `"on"`-inclusive ad
hoc boolean-parsing pattern as the bug just fixed here; worth revisiting together with
that refactor. See `.agent/plans/ssot-remediation-2026-07-11.md` SSOT-07 for the full
inventory of dead vs. live env vars checked.

## 2026-07-12 — fix: episode processing status never resolved to READY/FAILED (str-enum bug)

Root-caused the long-standing suite-hang first reported in the 2026-07-11 SSOT review
("`pytest -m unit` made no progress after 68 tests before timeouts at 120 and 300
seconds") via CI diagnostic isolation and local reproduction, not guesswork: 12 test
files completed cleanly, then `tests/test_milestone_two_contract.py::
test_ingest_stamps_session_id_on_adapter` stalled for the entire timeout window.
Print-instrumented the full background-enrichment path
(`queue_episode_for_enrichment` -> `_enrichment_worker_loop` ->
`_process_pending_episode` -> `run_graphiti_extraction` -> `stamp_and_finalize`) and
confirmed the pipeline completes successfully and writes `processing_state = READY`
within ~100ms -- the row is correct, but the polling code never sees it.

Root cause: `ProcessingState` is a `(str, Enum)` mixin. `str(ProcessingState.READY)`
returns the qualified repr `"ProcessingState.READY"`, not the value `"READY"` --
so `IngestService.wait_for_episode_processing`'s `state = str(row.get(...) or "")`
followed by `if state in {ProcessingState.READY, ProcessingState.FAILED}` could
never match, regardless of the row's actual state. The method always polled for the
full `timeout_s` (60s in production; the review's 120s/300s stalls match this plus
retry/backoff windows). The identical bug existed a second time in `ingest_episode`'s
own status-mapping (`processing_state == ProcessingState.READY`), which would always
report `IngestStatus.QUEUED` even when enrichment had genuinely completed -- masked
until now because the one other test exercising this path (
`test_ingest_episode_returns_ingest_result`) monkeypatches
`wait_for_episode_processing` entirely and never hit the real comparison.

Both call sites fixed to compare the raw value directly (`row.get("processing_state")
in (ProcessingState.READY, ProcessingState.FAILED)`), which matches whether the row
holds the enum member or a plain string (e.g. a real Neo4j driver round-trip) --
str-mixin enums compare equal to their string value in both forms, so no `str()`
wrapping is needed or correct.

New regression tests: `TestZeroNegativeTimeout::test_ready_state_returns_immediately_
not_after_full_timeout` and `::test_plain_string_ready_state_also_matches` (both forms,
`test_edge_cases.py`), and `test_ingest_episode_maps_ready_to_ingested_without_
monkeypatch` (full pipeline, no monkeypatch, `test_milestone_two_contract.py`). Verified
each fails without the fix (confirmed by reverting locally: 5.05s instead of <1.0s)
and passes with it.

**Known follow-up, not fixed here**: the same `str(enum) ==`/`in {...}` comparison
pattern against `ProcessingState` recurs in `infrastructure/episode_lifecycle.py`,
`mcp/formatters.py`, `mcp/resources.py`, `mcp/tools/ops/force_release_lease.py`,
`mcp/tools/ops/get_enrichment_status.py`, and `services/recall_service.py`. These are
very likely harmless in real production (Neo4j returns plain strings, and
`str(plain_string)` is a no-op, so the comparison still works there) -- the bug only
manifests when a stub/test fixture stores the raw enum instance directly, as
`tests/conftest.py`'s `StubMemoryGraphAdapter` does. Not audited or fixed in this pass;
flagged for a dedicated sweep.

Also confirmed (2026-07-12) that the `tests/test_llm_compression.py::
TestCompressContentUnit::test_returns_llm_summary` hang (and likely the related
`TestDecayLLMWiring` failures in the same file) is a separate, unrelated bug in the LLM
chat-completion retry/backoff path -- not fixed in this pass, tracked as a follow-up.

## 2026-07-11 — SSOT remediation Phase 3 (part 4, stage 3/3): PROMOTED contradiction-queue routing

`LifecycleService._check_contradictions_batch` now looks up scope for both nodes in a
conflict-range pair before flagging; if either is `PROMOTED`, `set_conflict` is called
with `initial_status="unresolved"` instead of `"pending_llm_review"`. A claim
conflicting with verified ground truth must not be auto-adjudicated by
`confirm_pending_conflicts`' symmetric LLM voter (which scans `pending_llm_review` and
has no notion that one side is ground truth) -- it now surfaces for manual operator
review instead, reusing the existing `unresolved` `ConflictStatus` value rather than
inventing a new one. New test:
`test_conflict_against_promoted_node_routes_to_unresolved_not_pending`; also locked
down that ordinary conflicts still default to `pending_llm_review`.

**This completes SSOT-08** (all 3 stages: writer + confidence pin, merge-absorption
immunity, contradiction-queue routing). Phases 1-3 of the SSOT remediation plan are
now fully done (SSOT-01, 02, 03, 04, 05, 06, 08, 09); only Phase 4 (SSOT-07, 10, 11,
12, 13 -- mechanical doc/registry/config cleanup) remains.

## 2026-07-11 — SSOT remediation Phase 3 (part 4, stage 2/3): PROMOTED merge-absorption immunity

`CorrelationService._handle_merge_proposal` now fetches entity metadata unconditionally
(moved earlier, alongside the other three deterministic vetoes) and refuses to merge a
pair if either the survivor or absorbed node has `scope='PROMOTED'` -- checked before,
and independent of, the other vetoes and LLM judge availability, since this is a hard
identity-immutability guarantee, not a confidence signal. Verified at both the
correlation-service level and end-to-end through `LifecycleService`.

Also fixed a pre-existing latent bug this change surfaced: the shared
`StubMemoryGraphAdapter.fetch_entity_merge_metadata` test fixture had the wrong
signature (single uuid in, `dict|None` out) against the real `list[str] -> list[dict]`
interface -- previously unreachable because the old code only called it when an LLM
judge was available; now called unconditionally like the other vetoes.

## 2026-07-11 — SSOT remediation Phase 3 (part 4, stage 1/3): PROMOTED tier writer

From `.agent/reviews/menhir-ssot-review-2026-07-11.md` (SSOT-08, Med). First stage of
building a real PROMOTED tier (operator-curated, verified ground truth, distinct from
user_flagged's "important to the user"): added `MemoryQueryRepository.promote_memory`
(guarded on `scope IN ['PERSISTENT', 'PROMOTED']`, idempotent, pins `source_confidence`
to `1.0` at promotion time), threaded through `MemoryGraphAdapter`/protocol/
`RuntimeProvider`/`BackendClient`, registered as an operator-tier backend op, and added
a new `promote_memory` MCP tool. Remaining stages (merge-absorption immunity,
contradiction-queue routing for claims against a PROMOTED node) are separate commits
per the plan's guidance to treat this as its own sub-sequence rather than one commit.

## 2026-07-11 — SSOT remediation Phase 3 (part 3): route Explorer through CandidateService

From `.agent/reviews/menhir-ssot-review-2026-07-11.md` (SSOT-05, Med). Explorer's
candidate approve/reject routes ran their own local Cypher, a second, weaker-consistency
mutation path alongside the canonical `CandidateService.approve/reject` used by the
backend/MCP path. Removed Explorer's `_approve_candidate`/`_reject_candidate` writers;
the routes now call `CandidateService` directly. Explorer has no live Graphiti/LLM
client by design, so it's wired with `UnavailableGraphitiClient` for its
`LifecycleService` -- the contradiction check this enables is a safe, already-designed
best-effort no-op (both services already tolerate that failure), so approval still gets
the same promotion/consistency guarantees as the backend path even without live search.
Updated `test_explorer_candidates.py`'s stub repo to match the canonical
`CandidateRepository` query shapes.

## 2026-07-11 — SSOT remediation Phase 3 (part 2): consolidate identity-merge veto logic

From `.agent/reviews/menhir-ssot-review-2026-07-11.md` (SSOT-03, Med). Three separate
copies of the routing/veto/judge-gated-merge workflow existed: `CorrelationService`'s
canonical `_handle_merge_proposal`, its own unused `check_correlation_batch`, and
`LifecycleService._check_contradictions_batch`'s inline reimplementation -- which
checked only `co_mention_veto`/`anchor_project_veto` and silently omitted
`ineligible_node_veto`, so a structural/path-shaped node pair could merge through the
lifecycle path even though the canonical path would refuse it.

Extracted `CorrelationService.classify_pair()` as the sole owner of routing, all three
vetoes, and merge execution; `check_correlation`, `check_correlation_batch`, and
`LifecycleService._check_contradictions_batch` all now delegate to it, retaining only
their own bookkeeping (result counters / namespace-scoped search + conflict-queue
writes + telemetry suppression, respectively). Also removed the private
`graph_adapter._correlation` reach-around a 2026-07-04 review had flagged as fragile:
added public `MemoryGraphAdapter.check_ineligible_node_veto`/`check_co_mention_veto`/
`check_anchor_project_veto` delegates alongside the pre-existing merge-related ones.

New regression test: `test_ineligible_node_veto_blocks_merge_via_lifecycle_path`
proves the previously-missing veto now blocks a merge through the lifecycle
consolidation path even when a judge is available and would confirm.

## 2026-07-11 — SSOT remediation Phase 3 (part 1): conflict-scan default + user confidence drift

From `.agent/reviews/menhir-ssot-review-2026-07-11.md` (SSOT-06, SSOT-09 -- both Med,
both with design decisions worked through with the user beforehand):

- **SSOT-06**: `scan_for_conflicts` had four different defaults across the stack (100 on
  `RuntimeProvider`/`BackendClient`, 150 on the protocol/`LifecycleService`/module wrapper,
  500 on the registered MCP endpoint, plus a docstring that claimed 500 while the code said
  150). Canonicalized on `150` everywhere. `test_backend_signature_parity.py`'s parity
  check no longer needs its `scan_for_conflicts` exception; added an explicit
  default-parity test across all four call sites.
- **SSOT-09**: `source_confidence_for("user")` returned `0.9`, drifted from the documented
  canonical intent in `domain/truth/kinds.py` (`SOURCE_CONFIDENCE_USER = 1.0`) and the
  parked Trusted Memory Admission research doc, which builds its whole trust ladder on
  `user` being the apex tier. Fixed to source the constant from `kinds.py`; updated the
  pinned test in `test_utils.py` (deliberate behavior correction, not a mechanical
  refactor). Left `domain/artifacts.py`'s separate `_CONFIDENCE_TRUSTED = 0.9` (a
  different, not-clearly-wrong "TRUSTED review-state" concept) out of scope.

## 2026-07-11 — SSOT remediation Phase 2: namespace-scope recall adjacency

From `.agent/reviews/menhir-ssot-review-2026-07-11.md` (SSOT-04, Med). Candidate fetch
was already namespace-scoped, but the adjacency-scoring pass that follows it
(`RecallService._compute_adjacency` -> `MemoryGraphAdapter.fetch_adjacency_pairs`)
dropped `namespace` entirely, even though `MemoryQueryRepository.fetch_adjacency_pairs`
already had a namespace-constrained Cypher branch nothing called into. Cross-namespace
structure could influence a recall's ranking even with a namespace explicitly scoped.
Threaded `namespace` through `_compute_adjacency` and the adapter delegate. New tests in
`test_namespace_isolation.py` and `test_memory_graph_adapter_methods.py`.

## 2026-07-11 — SSOT remediation Phase 1: fix stdio recall and TEMPORAL namespace isolation

From `.agent/reviews/menhir-ssot-review-2026-07-11.md` (SSOT-01, SSOT-02 — both High):

- **SSOT-01**: `BackendClient.recall` was missing `include_invalidated`, while
  `MemoryBackend`/`RuntimeProvider` and `RecallMemoriesTool` (which always supplies it)
  all had it — any stdio/backend-client recall raised `TypeError` before making an HTTP
  request. Added the parameter and its request-payload key. New
  `tests/test_backend_signature_parity.py` asserts full keyword-signature parity across
  `MemoryBackend`/`RuntimeProvider`/`BackendClient` for every shared method, so future
  parameter drift on one surface fails CI (documents two pre-existing, tracked exceptions:
  `BackendClient.aclose` — HTTP-only lifecycle plumbing — and `scan_for_conflicts`'
  100/150/500 default split, tracked separately as SSOT-06/Phase 3).
- **SSOT-02**: `add_memory`'s TEMPORAL branch called `backend.create_temporal` without
  `namespace`, and `TemporalRepository.create_temporal` hardcoded `group_id: ''` — a
  private TEMPORAL memory silently landed in the shared/default group. Threaded
  `namespace` through the full chain (`add_memory.py` → `MemoryBackend` protocol →
  `RuntimeProvider`/`BackendClient` → `MemoryGraphAdapter` → `TemporalRepository`), which
  now stamps both `group_id` (the load-bearing graphiti partition) and `namespace` (the
  defense-in-depth property recall's candidate filter reads), matching the pattern
  documented in `domain/namespace.py`. New `tests/test_temporal_repository.py`.

Remaining findings (SSOT-03 through SSOT-13) and their resolved design decisions
(SSOT-06 default=150, SSOT-08 real PROMOTED tier spec, SSOT-09 confidence=1.0 for
source=user) are tracked in `.agent/plans/ssot-remediation-2026-07-11.md`.

## 2026-07-11 — Tolerate degenerate node-dedupe resolutions

Residual ingest failure (recurring, incl. 2026-07-11): `N validation errors for
NodeResolutions / entity_resolutions.N.id / Field required` when the dedupe LLM returned a
degenerate resolution like `{'': ''}`. `NodeResolutions(**llm_response)` fails in Pydantic at
construction — *before* Graphiti's own downstream logic (which already skips
out-of-range/missing ids) runs — so the whole episode fails. Added
`_patch_graphiti_dedupe_resolutions`: a before-validator that drops entries lacking a
usable integer `id` (an id-less resolution is meaningless) and defaults a missing
`name`/`duplicate_name` to '', so valid resolutions still apply. Wired into `GraphitiClient`;
`test_graphiti_dedupe_resolutions_patch.py` (4 cases).

Also confirmed the 17 `PatchedExtractedEntities.entity_type_id` failures (Jul 2–6) are stale —
the existing entity-extraction patch's else-branch already defaults `entity_type_id=0` for a
name-only `{'name': ...}` dict, so they recover on retry with no code change.

## 2026-07-11 — Coerce None EntityEdge fields so degenerate edges don't fail episodes

Recurring ingest failure (still hitting 2026-07-11): `N validation errors for EntityEdge`
with `uuid`, `group_id`, `name`, `fact` all `None` — the extraction LLM occasionally returns
a fully-degenerate edge during dedupe/resolve, and Graphiti builds `EntityEdge(uuid=None,
group_id=None, name=None, fact=None, ...)`. Each is a required `str`, so Pydantic rejects it
and the *entire episode's* enrichment fails (22 episodes stuck, incl. 3 today). The existing
`_patch_graphiti_none_replace` only guards the embedding step (too late — the object fails at
construction), and there was no EntityEdge equivalent of the `EntityNode.summary` coercion.

Added `_patch_graphiti_edge_none_fields` (symmetric to `_patch_graphiti_node_summary_none`):
wraps `EntityEdge.__init__` to drop an explicit `uuid=None` (so the uuid4 default_factory
runs — never an empty identity) and coerce the other required-str fields to '' so the
episode's real nodes/edges still persist. Wired into `GraphitiClient` patch application; new
`test_graphiti_edge_none_patch.py` (4 cases). The separate `EntityNode.summary` failures (41)
are all pre-patch (last 2026-06-23) — that patch already works; those are stale records.

## 2026-07-11 — Refuse to start on embedding-dimension mismatch (big warning)

Future-proofing after recovering 51 ingests lost to an April 2 embedding-repair window
(query vectors and stored vectors briefly had mismatched dimensions -> neo4j
`vector.similarity` "supplied vectors do not have the same number of dimensions"). The
existing preflight check only fired for the 6 hard-coded known models and only emitted a
soft `failures` line, so a model swap to any unlisted embedder — or a mixed-dimension graph
— produced silent, ongoing memory loss.

Added a single-source-of-truth `evaluate_embedding_compatibility(neo4j, settings)` in
`embedding_dimensions.py` that classifies the graph vs the configured embedder and blocks
**only when certain**: (a) the graph holds more than one embedding dimension (model-agnostic
`mixed` signal — an embedder was changed mid-life), or (b) the model's dimension is known and
stored vectors of a different dimension exist. An unknown model over a uniform graph is
unverifiable and deliberately does NOT block, so a legitimate unlisted embedder can never lock
the operator out. `embedding_dimension_health` now accepts an optional `expected_dim` and
reports a `mixed` flag.

`serve` runs this as a startup preflight and, on a blocking mismatch, prints an unmissable
banner (stderr + error log) and exits with a new terminal code `EXIT_EMBEDDING_MISMATCH=4`.
`serve-watch` treats code 4 like the port-in-use code: it stops instead of crash-looping,
since a restart cannot fix a dimension mismatch. Verified the live graph (uniform 1536) is
NOT falsely blocked. 21 embedding tests + 66 startup/diagnostics tests green.

## 2026-07-11 — Decay sweep skips no-content nodes (fixes fake `llm_failed`)

The D2 decay sweep was recording ~127 `llm_failed` compress failures per day that were not
LLM failures at all. Root cause: it selected name-only entity nodes as compression
candidates, built `raw = content or summary or ""` = `""`, and called `compress_content("")`
— which hits the empty-prompt guard in `_complete_single` and returns `None` **without ever
calling the LLM**. That `None` was mislabeled `failure_reason="llm_failed"` and deferred to
`pending_actions`, so the same nodes were re-selected and re-stamped every sweep (a
persistent, misleading fake-LLM-outage signal that would also mask a real `llm_failed`).

No-content is normal for entities: 52% of the entity layer (26,039 / 49,783 nodes) carry no
`content`, because entity nodes are connective concepts and the memory content lives on the
episodes that reference them. Compression only sheds body text, so it is a no-op on these.
Fix: in `_run_decay`, compute `raw` first and skip nodes with an empty body before any LLM
interaction — no LLM call, no pending action. 67 decay/lifecycle tests green.

## 2026-07-11 — Consolidate flag propagation into one helper (SSOT)

Root-cause follow-up to the flagged-episode enrichment fixes: the "propagate an
episode's `user_flagged` onto its extracted entity nodes, skipping structural nodes"
logic was copy-pasted at three sites (main extraction path, `try_reconcile_existing`,
and the scheduler retry-reconcile path). That duplication is why the guard was applied
once and missed twice. Extracted a single `propagate_user_flag(graph_adapter, node_uuids,
*, episode_uuid)` in `enrichment_steps.py` that owns the skip-structural behavior; all three
sites now call it. The single-node MCP `flag_memory` tool deliberately still *raises* for
structural nodes (user-initiated flags deserve feedback) — only the auto-propagation path
skips. Added `TestPropagateUserFlag`. Import direction verified acyclic; both call sites
resolve to the same helper object; 54 enrichment-adjacent tests green.

## 2026-07-11 — Flagged episodes no longer fail enrichment on structural nodes

`enrichment_steps.py` propagated a flagged episode's `user_flagged` to every extracted
entity node via `graph_adapter.flag_memory(...)`. Entity resolution can dedupe an extracted
node onto an existing structural graph node (project/directory/file/document), which
`flag_memory` refuses by design with `ValueError: Cannot flag structural graph node`. The
call was unguarded, so the raise aborted the whole episode's enrichment before
`mark_episode_ready` — the worker counted a failure and retried, hitting the same node each
time until the episode landed in FAILED. Net effect: **flagged, code-referencing memories
were never written to the graph** (48 episodes found in this state, roles directory/file/
document/project). The same unguarded pattern existed at **three** call sites — the main
post-extraction path (`enrichment_steps.py`), the reconcile path (`try_reconcile_existing`,
hit first for episodes with prior extraction artifacts), and the scheduler retry-reconcile
path (`scheduler_tasks.py`). Fix wraps the per-node flag in `try/except ValueError` at all
three and skips structural nodes (debug-logged), so enrichment/reconcile completes and the
semantic nodes still get flagged. 129 enrichment-adjacent tests green.

## 2026-07-11 — Accept demote/delete lifecycle telemetry (silent-drop fix)

The F5 demote-with-TTL lifecycle records actions with `action="demote"/"delete"` and
`trigger="consolidation_demote"/"demote_ttl_expiry"`, but the telemetry validator whitelist
(`_VALID_ACTIONS`/`_VALID_TRIGGERS` in `telemetry/store.py`) never learned them. Every such
write raised `ValueError`, swallowed by the `recorders` wrapper as a WARNING — silently
dropping the lifecycle telemetry, including the deletion audit records the code calls "the
only surviving evidence". Observed live as 87 `Invalid lifecycle action 'demote'` warnings
(one per demoted SESSION node); the `delete` side was latent (grace TTL not yet elapsed).

`lifecycle_actions` has no CHECK constraint, so the Python whitelist was the only gate —
widening it is sufficient, no migration. Added the two actions + two triggers, refreshed the
docstring, and added a regression test covering both F5 action/trigger pairs. Additive change;
the negative validator tests (`invalid_action`/`invalid_trigger`) still pass. 52 tests green.

## 2026-07-11 — serve-watch singleton guard + port-in-use handling (crash-loop fix)

Fix for redundant `serve-watch` watchdogs crash-looping forever. When two backend
bootstraps launched near-simultaneously, `serve_watch` had no singleton guard: both
wrote `.watchdog.pid`, both spawned `serve` children, and the loser hit
`[Errno 10048]` binding the already-owned port, which the watchdog misread as a crash
and retried with backoff indefinitely (one error stanza every 60s). The two watchdogs
also clobbered each other's `.server.pid`/`.watchdog.pid`, at one point deleting the
pid file for the *healthy* server.

Three-part fix in `cli/__init__.py`:
- **`serve` port preflight** — an exclusive bind probe before uvicorn; on port-in-use
  it exits with new sentinel `EXIT_PORT_IN_USE=3` instead of a generic crash.
- **`serve-watch` singleton guard** — if `.watchdog.pid` names a live process, exit 0
  immediately. On a same-instant race that slips past, the losing child returns
  `EXIT_PORT_IN_USE` and the watchdog stops (no retry) rather than looping.
- **Ownership-tracked pid files** — `_release_pid_file` only unlinks a pid file it still
  owns, and `.server.pid` is claimed only after a `STARTUP_GRACE_S` window, so a
  redundant watchdog can never delete the real server's pid file. New helpers
  `_pid_alive` (ctypes on Windows — `os.kill(pid,0)` is unsafe there), `_read_pid_file`,
  `_release_pid_file`. Verified: compile, helper unit checks, live 8090 probe, and an
  end-to-end redundant `serve-watch` exiting 0 with pid files intact.

## 2026-07-11 — Feature usage/effectiveness dashboard + self-reported recall usefulness

Two additions to make per-feature usage measurable in the explorer.

**Feature Usage dashboard** (`/explorer/features`): groups every MCP tool/resource by parent
(retrieve, write, structure, conflicts, processing, todos, stats, lifecycle, gateway, resources),
sortable by function or parent, over 7d/30d/all windows. Usage = calls + calls/day; effectiveness =
success rate (real, since `success=0` always carries an error), p50/p95 latency, avg result size, and
self-reported usefulness (below). Deliberately no "hit rate": `result_size` measures the whole
serialized envelope, not item count, so it cannot distinguish an empty result from a populated one
across tools. New `McpTelemetryStore.fetch_feature_stats`, `explorer/feature_taxonomy.py`,
`_feature_report`, `features.html`, JSON at `/explorer/api/features`.

**Self-reported recall usefulness** (R8 agent_inference grade — dashboard signal only, never feeds
memory heat/promotion/ranking): recall tools (`recall_memories`, `recall_context_memories`,
`read_flagged_memories`, `build_context`) now stamp a short `recall_id` into their response; the new
`rate_recall(score, recall_id?, reason?)` tool records a usefulness score (`useful`/`partial`/`noise`
/`unused` → 1.0/0.5/0.0/null). Token defaults to the last unrated recall in the session. Stored in a
new append-side `recall_receipts` table; surfaced as Usefulness + Rated% columns. New `mcp/feedback.py`,
`mcp/tools/ops/rate_recall.py`, store methods `record_recall_receipt`/`record_recall_feedback`/
`fetch_usefulness_stats`. 20 new tests; existing recall/MCP/telemetry suites green.

## 2026-07-10 — Decay sweep wired to the scheduler (D2)

`LifecycleService.apply_decay` previously had zero invokers — the decay half of the lifecycle
(edge sync → sharpness recompute → compress) never ran. Added a daily `decay_lifecycle` maintenance-
scheduler job (mirrors the F5 `consolidate_lifecycle` job): gated on `lifecycle_service` present +
`lifecycle_decay_enabled` (default on, 86400s). With F2 (lawful sharpness) and F3 (archive-first
rehydrate) landed, the sweep now recomputes sharpness on the true-cosine scale and compresses
idle low-uniqueness nodes losslessly. H3 (`should_delete`) stays `False`, so the decay sweep performs
NO deletions — compression only. Activates F6's Option-B compression in practice. Protocol gains
`apply_decay`; 2 new scheduler tests.

## 2026-07-10 — Merge-eligibility guardrail: structural & path-shaped nodes never merge

Ingested data structures must never be correlation-merge candidates. A forward guardrail that would
have prevented ~51% of the historical auto-merge damage (structural 28% + untagged path-shaped 23%,
including the single largest absorber `src/components/article` which swallowed 73 entities). Plan:
`.agent/plans/merge-eligibility-guardrail-plan.md`.

- **`CorrelationRepository.check_ineligible_node_veto`** — one DB-side Cypher check: a node is
  merge-ineligible if `structure_role IS NOT NULL` OR its name is path-shaped (contains `/`/`\` or a
  file-extension token). Regex validated against the live Neo4j engine.
- **`CorrelationService.handle_merge_proposal`** — new `ineligible_node` deterministic veto, run
  FIRST (before `co_mention`/`anchor_project`), routing to conflict (fail-safe; a false veto only
  costs recall dilution, never irreversible loss). Single choke point for both merge entry paths.
- Forward-only: historical `merged_from` receipts untouched. LLM judge, other vetoes, merge threshold
  unchanged. 48 correlation tests green (4 new).

## 2026-07-10 — Lifecycle F5: demote-with-TTL (re-enables H2 session deletion)

Replaces the H2 hotfix's `else: pass` (unpromoted SESSION nodes lingered forever) with a principled
middle rung. With F2 (lawful sharpness) landed, the "low uniqueness" that routes a node to demote is
now trustworthy, so H2 deletion is re-enabled — but only as a recoverable, grace-windowed path. H3
(decay GONE) stays disarmed. Plan: `.agent/plans/lifecycle-f5-demote-with-ttl-implementation.md`.

- **Demote:** an unflagged, low-edge, low-sharpness SESSION node gets a set-once `ttl_expires`
  (`DEMOTE_TTL_DAYS = 14`, DB-side `datetime() + duration`). Mere re-access does not extend it.
- **Rescue:** any promotion signal (flag / persistent edges / high sharpness) promotes the node and
  clears its TTL (`promote_to_persistent` sets `ttl_expires = null`).
- **Expire:** after the grace window with no corroboration, the node is deleted — the expiry sweep
  runs AFTER promotion (promotion wins), and each deletion writes a
  `record_lifecycle_action(trigger="demote_ttl_expiry")` audit record before the DETACH DELETE.
- **Cadence (P7):** a daily `consolidate_lifecycle` job on the maintenance scheduler runs
  `recover_orphans` — consolidation was previously restart-only. Resolves D3. Gated on
  `lifecycle_service` present + `lifecycle_consolidation_enabled` (default on, daily).
- New queries `set_demote_ttl` / `fetch_ttl_expired_session_uuids`; `ConsolidationResult.demoted`.
  171 tests green (incl. new `test_lifecycle_consolidation_job`).

## 2026-07-10 — Lifecycle F2: lawful sharpness recomputation (true cosine)

Sharpness (a memory's uniqueness score, the sole gate on the lifecycle arms) is now derived
from a genuine cosine similarity instead of graphiti's RRF rank-fusion score. Fixes the
cross-scale mis-application that corrupted the 0.2-0.5 sharpness band (the promote >=0.5 and
compress <0.3 gates), the H2 session-deletion damage. Plan:
`.agent/plans/lifecycle-f2-lawful-sharpness-implementation.md`.

- **`graphiti_client.count_similar_by_cosine`** — cosine-only node search with `sim_min_score`
  as a real cosine floor (applied in the vector search, strict `>`, before reranking). Counts
  DISTINCT neighbors above the floor, excludes self + Episodic, dedups by uuid; any exception
  (incl. vector-dimension mismatch) returns `-1` with no BM25 fallback.
- **`lifecycle_service`** — `_count_similar_nodes` now delegates to `count_similar_by_cosine`
  with `SHARPNESS_COSINE_FLOOR` (**PROVISIONAL 0.75**, pending the P3 calibration run against
  the live graph). `compute_sharpness` and `memory_types` gate thresholds unchanged.
- **`UnavailableGraphitiClient`** — sentinel parity for degraded startup (raises -> caller's
  `-1` advisory contract).
- **`scripts/probe/probe_sharpness_cosine_floor.py`** — read-only calibration probe scaffold
  (algorithm + selection criteria documented; body to be completed at the live calibration).
- Tests: SearchConfig-contract capture (cosine-only/no-BM25, `sim_min_score`, `limit+1`,
  `group_ids`), counting semantics, the deduped duplicate-uuid case, and a 0.2-0.5 corrupted-band
  regression flip. Full suite 168 green.
- **Not re-enabled:** H2/H3 delete arms stay disarmed (P5, sign-off-gated; H2 also needs F5).

## 2026-07-10 — Live Auth0 (SaaS-IdP) OAuth verification

Proves Menhir's OAuth resource-server mode against a real external IdP, the SaaS-IdP
counterpart to the existing local-mock-IdP coverage. Closes the resource-server half of the
"live SaaS-IdP interop" follow-up in `.agent/reviews/menhir-oauth-security-consolidated.md`.

- **`scripts/smoke/auth0_live_smoke.py`** — mints a genuine Auth0 client-credentials RS256
  token and drives a throwaway Menhir pointed at Auth0's real issuer/JWKS/audience: valid
  token passes auth (real JWKS fetch, issuer + audience check, `menhir:*` -> tier mapping),
  no token -> 401 + Bearer challenge, bogus token vs the reachable JWKS -> 401 (token error,
  not a 503 outage). 4/4. Self-skips (exit 0) when `AUTH0_*` env is unset, so it is safe in
  `run_all`.
- **`scripts/dev/test_server.py`** — the `oauth` launcher shape is parametrized for an
  external IdP via `launch(oauth={issuer, jwks_uri, audience, authorization_servers})`; the
  local dead-JWKS default path is unchanged (`auth_shapes_smoke.py` still 16/16).
- **`scripts/dev/auth0_{token_probe,provision,diagnose}.py`** — env-driven helpers (no secret
  on disk) to inspect a token, provision a clean API + client grant via the Management API,
  and introspect a tenant.
- **`scripts/smoke/run_all.py`** — includes the self-skipping `auth0_live` smoke.
- **`docs/runbooks/auth0-live-oauth.md`** — tenant setup, the invisible trailing-space
  audience gotcha (exact-match `access_denied`), and credential hygiene.

## 2026-07-10 — OAuth/auth open-items remediation (CT-001, RL-001/002, N-002/003, CT-002/003, AS-002 residual)

Closes the still-open findings consolidated in
`.agent/reviews/menhir-oauth-security-consolidated.md`. Deployment-gating items first.

- **CT-001 (deployment-gating)** — TOFU loopback bootstrap is now refused when the request
  carries any reverse-proxy forwarding header (`X-Forwarded-For` / `X-Real-IP` / `Forwarded`),
  closing the credential-free operator-mint window behind a same-host proxy where every peer
  reads as `127.0.0.1` (`src/menhir/api/auth.py`). Runbook expanded with the loopback-bind
  behind-proxy topology + operational discipline (`docs/runbooks/client-token-tier.md`).
- **RL-001 (deployment-gating)** — AS rate-limit keys resolve the real client from the last
  `X-Forwarded-For` hop only when `MENHIR_TRUSTED_PROXY=1`; peer address remains the default
  (`src/menhir/api/oauth_rate_limit.py`). New operator-diagnostics warn when the AS is enabled
  on a loopback bind without trusted-proxy resolution (`src/menhir/operator_diagnostics.py`).
- **RL-002** — the fixed-window limiter now hard-caps tracked keys (`_MAX_TRACKED_KEYS`) with
  FIFO eviction, bounding memory and per-call cost under a distinct-key flood
  (`src/menhir/api/oauth_rate_limit.py`).
- **N-003** — OAuth `server_error` (JWKS/IdP outage or misconfiguration) now renders `503`
  with no Bearer challenge, instead of a `401` that sends clients into a re-auth loop
  (`src/menhir/api/auth.py`).
- **N-002** — CORS preflight (`OPTIONS` + `Origin`, no `Authorization`) is exempted in
  `BearerAuthMiddleware` so the inner `CORSMiddleware` can answer it on protected routes
  (`src/menhir/api/auth.py`).
- **CT-002** — the stdio MCP process binds operator tier explicitly
  (`bind_stdio_local_trust`, `src/menhir/mcp/service_access.py`, called from
  `src/menhir/mcp/server.py`), making the local-trust decision visible instead of relying on
  the implicit empty-tier bypass; the `auth.py` provenance comment is corrected to name the
  real boundary (filesystem access to `client_tokens.db`).
- **CT-003** — bootstrap mint is atomic on the empty-store precondition
  (`ClientTokenStore.mint_bootstrap`, `INSERT ... WHERE NOT EXISTS`), so two concurrent
  loopback bootstraps cannot both mint; the route returns `409` to the loser
  (`src/menhir/api/client_token_store.py`, `src/menhir/api/routes.py`).
- **AS-002 residual** — DCR now reaps never-exchanged clients older than
  `MENHIR_OAUTH_AS_STALE_CLIENT_MAX_AGE_S` (default 24h) before enforcing the cap, and logs a
  nearing-cap warning at 80%. Added `last_exchanged` tracking (`mark_exchanged` stamped from
  the token endpoint; `reap_stale`) with an additive schema migration
  (`src/menhir/api/oauth_client_store.py`, `oauth_token.py`, `oauth_as_register.py`).
- Regression tests added across `tests/test_api_auth.py`, `test_client_token_store.py`,
  `test_client_token_tier_auth.py`, `test_oauth_rate_limit.py`, `test_oauth_client_store.py`,
  `test_operator_diagnostics.py`, and new `test_stdio_local_trust.py`.

## 2026-07-09 — Embedded OAuth AS security remediation: AS-005/006/007 low cleanups

- **AS-005 (Low)** — stop advertising an unimplemented `refresh_token` grant:
  `/.well-known/oauth-authorization-server` `grant_types_supported` and the DCR
  `/oauth/register` response `grant_types` now list only `["authorization_code"]`
  (`src/menhir/api/oauth_as_metadata.py`, `src/menhir/api/oauth_as_register.py`). The
  request-side `_SUPPORTED_GRANT_TYPES` stays tolerant. Metadata/register tests updated to
  the corrected list (sanctioned).
- **AS-006 (Low)** — documented that the `0o600` signing-key file mode is enforced only on
  the Linux VPS (the sole supported production target); Windows use of the embedded AS is
  dev-only (`src/menhir/api/oauth_keys.py` docstring).
- **AS-007 (Low/info)** — added a comment at the token `client_name` claim assembly
  (`src/menhir/api/oauth_token.py`) noting it is attacker-chosen DCR display metadata;
  verified no security/attribution decision keys on `client_name` — all identity keys on the
  AS-issued `client_id`.

## 2026-07-09 — Embedded OAuth AS security remediation: AS-003 stable consent secret across workers

- **AS-003 (Medium)** (`src/menhir/api/oauth_authorize.py`): when
  `MENHIR_OAUTH_AS_CONSENT_SECRET` is unset, the consent-integrity + one-click session HMAC
  secret was a per-process random value, so under a multi-worker server the GET that rendered
  a consent/session token and the POST that verified it could land on different workers and
  fail non-deterministically. The unset case now derives a stable secret from the persisted
  signing-key file — `sha256(b"menhir-as-consent-v1\0" + key_bytes)`, domain-separated and no
  weaker than the signing key every worker already loads — cached per process. If the key
  file is not readable yet it falls back to the per-process random (uncached, so a later call
  picks up the disk secret once the key exists). An explicit env secret still wins.
- **Operator preflight** (`src/menhir/operator_diagnostics.py`): new `oauth_as_consent_secret`
  check — when the AS is enabled and `MENHIR_OAUTH_AS_CONSENT_SECRET` is unset it warns that
  the disk-derived default covers same-host workers but multi-host scaling needs an explicit
  shared secret; passes when set; absent when the AS is disabled.
- **Tests**: `tests/test_oauth_as_consent_secret.py` (disk-derived determinism independent of
  the per-process random, explicit-env precedence, uncached missing-key fallback, and the
  three preflight states).

## 2026-07-09 — Embedded OAuth AS security remediation: AS-002 + AS-004 abuse/brute-force hardening

- **AS-002 (Medium)** — unauthenticated open DCR now has a per-IP fixed-window rate limit
  and a hard total-client ceiling (`src/menhir/api/oauth_rate_limit.py` new;
  `src/menhir/api/oauth_as_register.py`): `/oauth/register` returns 429
  `temporarily_unavailable` past `MENHIR_OAUTH_AS_REGISTER_RATE` (default 20/600s per IP) or
  once `MENHIR_OAUTH_AS_MAX_CLIENTS` (default 1000) rows exist. Added
  `OAuthClientStore.count()` for the cheap ceiling check.
- **AS-004 (Medium)** — the admin-secret POST is no longer an unlimited brute-force oracle
  (`src/menhir/api/oauth_authorize.py`): (a) failed/approve POSTs are per-IP rate-limited
  (`MENHIR_OAUTH_AS_APPROVE_RATE`, default 10/300s) *before* the secret is compared; (b) the
  consent token is now single-use — each carries a random `jti`, redeemed jtis are recorded
  in a TTL-pruned spent-set, and any replay is rejected, so one consent token can no longer
  be reused to guess the secret for its full 300s lifetime.
- **Limiter design**: dependency-free `FixedWindowLimiter` (thread-safe, self-pruning),
  keyed on `request.client.host` — deliberately **not** `X-Forwarded-For` (caller-spoofable).
  In-process only (single-host VPS target); a distributed limiter remains out of scope.
- **Tests**: `tests/test_oauth_rate_limit.py` (limiter unit tests, DCR throttle + ceiling,
  approve throttle, single-use consent replay). `tests/conftest.py` gains an autouse fixture
  that resets the module-level limiters + spent-jti set per test (their counters would
  otherwise accumulate across the process under the constant TestClient peer host).

## 2026-07-09 — Embedded OAuth AS security remediation: AS-001 client-scoped one-click + SameSite=Strict

- **AS-001 (High, release blocker)** (`src/menhir/api/oauth_authorize.py`): the Phase 8
  one-click consent session was client-agnostic (its cookie recorded only *that* an admin
  approved *something*, not *which* client) and `SameSite=Lax`, so a live session could be
  CSRF'd into minting an operator-tier code for an attacker-registered client. Fixed by
  binding the signed session to the explicitly-approved `client_id` set: `_sign_session`
  now carries `clients`, `_verify_session` returns `(sub, approved_clients)`, and the GET
  one-click branch fires **only** when the request's `client_id` is in that set — any other
  (incl. attacker-registered) client falls through to the consent page. Approvals accumulate
  across the session so a returning known client stays one-click. The `menhir_as_session`
  cookie is now `SameSite=Strict` (first-party-only; blocks the cross-site top-level-GET send).
- **Tests** (`tests/test_oauth_consent_session.py`): existing one-click tests updated to the
  new client-bound session contract; added `test_one_click_denied_for_unapproved_client`
  (the AS-001 proof), `test_session_cookie_is_samesite_strict`,
  `test_approve_then_reconnect_same_client_one_clicks`, `test_approve_accumulates_two_clients`.

## 2026-07-09 — Embedded OAuth AS Phase 9: resource-server self-wiring + full E2E (flag ON)

- **Self-wiring** (`src/menhir/api/oauth.py`, `build_oauth_config`): when
  `MENHIR_OAUTH_AS_ENABLED` is set and `MENHIR_PUBLIC_BASE_URL` is known, the resource-server
  verifier now defaults its trust anchors to *this* host — `issuer` = the public base URL,
  `jwks_uri` = `{base}/.well-known/jwks.json` (the AS's own signing-key JWKS from Phase 1),
  `authorization_servers` = `(base,)` — and token validation is turned on
  (`enabled = MENHIR_OAUTH_ENABLED or MENHIR_OAUTH_AS_ENABLED`). The embedded AS is thus its
  own IdP with zero extra config: the tokens `/oauth/token` mints (`iss` = base, `kid` from the
  local key) are exactly what the existing `OAuthTokenVerifier` consumes.
- **Precedence & fail-closed**: explicit `MENHIR_OAUTH_ISSUER` / `MENHIR_OAUTH_JWKS_URI` /
  `MENHIR_AUTHORIZATION_SERVERS` always win over the self-default (external-IdP deployments are
  untouched); only still-empty fields are filled. With the AS flag on but no public base URL,
  nothing is defaulted — the verifier rejects on its missing-issuer/JWKS check rather than
  trusting a guess (no unauthenticated access is ever opened).
- **This is where the AS flag goes ON.** The full one-codebase path is now proven end to end:
  DCR `/oauth/register` → `/oauth/authorize` (consent + admin approve) → `/oauth/token`
  (code + PKCE → RS256 JWT) → `GET /mcp/*` with that JWT accepted by `BearerAuthMiddleware`
  at the correct tier (admin-grant → operator, read-only grant → readonly). Sign-in-`/oauth/token`
  and verify-in-middleware crypto is real; only the verifier's outbound JWKS fetch is stubbed
  to the local public JWKS (as in the Phase 1 verifier suite).
- **Tests**: `tests/test_oauth_as_e2e.py` (5 — full flow at operator tier, no-token/garbage-token
  rejection, single-use across the flow, read-only tier) + `tests/test_oauth_as_self_wiring.py`
  (6 — self-default, explicit override, no-base fail-closed, AS/RS-off, RS-alone unchanged,
  partial-override). Full OAuth suite **278 passed / 1 skipped**.

## 2026-07-09 — Embedded OAuth AS Phase 8: consent-session cookie (true one-click)

- **Consent session** (`src/menhir/api/oauth_authorize.py`): a successful admin approval now
  sets a signed, `HttpOnly`, `SameSite=Lax`, short-TTL cookie (`menhir_as_session`,
  `MENHIR_OAUTH_AS_SESSION_TTL_S`=600s, `Secure` when the public base URL is https, scoped to
  `/oauth/authorize`). On a later `GET /oauth/authorize` a valid session cookie skips the
  consent page and issues the code directly — the standard IdP "already signed in" one-click.
- **Safety**: param validation (client exists, exact `redirect_uri`, PKCE, scope subset) always
  runs *before* the cookie is consulted, so a stale cookie can never bypass the open-redirect /
  PKCE / scope checks; the issued code is still PKCE-bound + single-use. One-click also requires
  a still-configured operator key (removing the admin secret disables it even with a live
  cookie). The cookie is HMAC-signed with the same secret source as the Phase 6 integrity token
  but domain-separated via a `kind:"session"` tag so neither token can be replayed as the
  other. 7 new tests; full OAuth suite 267 passed / 1 skipped.

## 2026-07-09 — Embedded OAuth AS Phase 7: `/oauth/token` (code → signed JWT)

- **Token endpoint** (`src/menhir/api/oauth_token.py`): `POST /oauth/token` exchanges a
  single-use authorization code (Phase 6) for a signed **RS256** access token. Public-client
  `authorization_code` grant + PKCE; gated by `MENHIR_OAUTH_AS_ENABLED` (404 when off); wired
  in `server.py`.
- **Flow**: `AuthCodeStore.redeem(code, client_id, redirect_uri)` (atomic single-use — the code
  is burned on first presentation even if PKCE then fails) → `verify_pkce(code_verifier,
  record.code_challenge)` → mint. Failures return OAuth token errors
  (`unsupported_grant_type` / `invalid_request` / `invalid_grant`) as JSON 400 with
  `Cache-Control: no-store`.
- **Token shape** (findings §5): `iss` = `MENHIR_PUBLIC_BASE_URL`, `aud` = `{base}/mcp-http`,
  `sub` = approving admin (`menhir-admin`), `client_id`/`client_name` from the registered
  client (provenance), `scope` from the code, `iat`/`exp` (`MENHIR_OAUTH_AS_ACCESS_TTL_S`,
  default 3600s), `kid` from the Phase 1 signing key, RS256. The `kid` is read through the
  JOSE seam's serialized JWK — the key handle is never introspected. Verified in-test to decode
  through the same `jose_provider` path the resource-server verifier uses. No refresh token
  (deferred). 9 new tests; full OAuth suite 260 passed / 1 skipped.

## 2026-07-09 — Embedded OAuth AS Phase 6: `/oauth/authorize` + admin-gated consent + PKCE

- **Authorization endpoint** (`src/menhir/api/oauth_authorize.py`): `GET /oauth/authorize`
  validates the OAuth 2.1 authorization-code + PKCE request and renders a single-admin consent
  page; `POST /oauth/authorize` verifies the admin secret, issues a single-use code via the
  Phase 5 `AuthCodeStore`, and 302s back to the registered `redirect_uri?code=...&state=...`.
  Gated by `MENHIR_OAUTH_AS_ENABLED` (404 when off); wired in `server.py`.
- **Open-redirect safe error dichotomy**: an unknown `client_id` or a `redirect_uri` that is
  not an exact match to the client's registered set returns a direct 400 and never redirects;
  all other protocol errors (`unsupported_response_type` / `invalid_request` / `invalid_scope`)
  302 back to the proven redirect_uri with `error`/`error_description`/`state`.
- **PKCE required, S256 only**; `plain` and missing challenges are rejected. Requested scope is
  validated ⊆ the client's granted scopes (defaults to the full grant when omitted).
- **Admin consent**: approval requires the operator secret (`MENHIR_OPERATOR_KEY`) via a
  constant-time compare; an unconfigured operator key cannot approve (403). A stateless
  HMAC-SHA256 integrity token (`MENHIR_OAUTH_AS_CONSENT_SECRET`, TTL
  `MENHIR_OAUTH_AS_CONSENT_TTL_S`=300s) binds the approval to the exact params shown, closing a
  display-vs-submit redirect_uri swap. All HTML output is escaped (the page carries the admin
  secret). Codes carry `subject="menhir-admin"`. 16 new tests; full OAuth suite 251 passed / 1
  skipped.

## 2026-07-09 — Embedded OAuth AS Phase 4: Dynamic Client Registration (RFC 7591)

- **DCR endpoint** (`src/menhir/api/oauth_as_register.py`): `POST /oauth/register` lets MCP
  connectors (ChatGPT, claude.ai web, Claude Code) self-register and receive a `client_id`
  with no operator pre-provisioning, persisting to the Phase 2 `OAuthClientStore`. Gated by
  `MENHIR_OAUTH_AS_ENABLED` (404 when off); wired in `server.py`.
- **Public + PKCE profile only**: issues no `client_secret`; rejects any
  `token_endpoint_auth_method` other than `"none"`. Validates redirect URIs (https, or http
  to a loopback host), caps at 5, narrows requested scope to the supported set, and checks
  grant/response types. RFC 7591-shaped success (201) and error (400 `invalid_client_metadata`
  / `invalid_redirect_uri`) bodies. No outbound I/O.
- **CIMD accept-path deferred** to a follow-on (Phase 4b) because it adds an SSRF-exposed
  outbound client-metadata fetch that warrants its own guards/audit; DCR alone unblocks
  one-click on both connectors.

## 2026-07-09 — Embedded OAuth AS Phase 5: single-use authorization-code store

- **Auth-code store** (`src/menhir/api/auth_code_store.py`): `AuthCodeStore` persists OAuth
  authorization codes (PKCE challenge, exact redirect URI, client binding, scope, resource,
  subject, hard expiry) as sha256 hashes in the shared `menhir_oauth_as.db` (`oauth_codes`
  table). `/authorize` (Phase 6) issues; `/token` (Phase 7) redeems.
- **DB-enforced single use**: `redeem` claims a code via one atomic `UPDATE ... WHERE
  redeemed_at IS NULL AND expires_at > ?`, so two concurrent redemptions cannot both win
  (verified by a threaded test) — not application locking. Returns `None` indistinguishably
  for unknown / expired / already-redeemed / wrong-client_id / wrong-redirect_uri.
- **PKCE S256 only**: `issue` rejects any non-`S256` method; `verify_pkce` (pure function,
  RFC 7636 S256, constant-time via `hmac.compare_digest`) is unit-tested against the RFC
  Appendix B vector. TTL default 120s (`MENHIR_OAUTH_AS_CODE_TTL_S`); raw codes never
  persisted or logged. No HTTP surface this phase (inert until Phase 6/7 import it).

## 2026-07-09 — Embedded OAuth AS Phase 3: authorization-server metadata (RFC 8414)

- **AS discovery endpoint** (`src/menhir/api/oauth_as_metadata.py`): serves
  `GET /.well-known/oauth-authorization-server` (RFC 8414) so MCP connectors (ChatGPT,
  claude.ai web, Claude Code) can discover the embedded AS. Static/instant (no I/O), issuer
  and `/oauth/{authorize,token,register}` + `jwks_uri` all derived from `MENHIR_PUBLIC_BASE_URL`;
  advertises `code` / PKCE `S256` / public clients (`token_endpoint_auth_methods: ["none"]`).
- **Gated by a new, independent flag** `MENHIR_OAUTH_AS_ENABLED` (default false; distinct from
  the resource-server `MENHIR_OAUTH_ENABLED`). Route 404s while disabled; the flag stays off
  until the `/oauth/*` endpoints are wired (Phase 9). Unauthenticated by design (well-known
  path stays outside `BearerAuthMiddleware`). Wired in `server.py` beside the RS metadata router.

## 2026-07-09 — JOSE provider seam: isolate the crypto library behind an interface

- **Library-neutral seam** (`src/menhir/api/jose_provider.py`): all JWT/JWK/JWKS operations
  now go through a narrow provider interface (`parse_jwks`, `jwks_has_kid`, `verify_jwt`,
  `generate_signing_key`, `serialize_key`, `load_key`, `sign_jwt`) that raises a
  provider-neutral `JoseError`. The concrete library (joserfc) is confined to this one
  auditable module; the OAuth verifier (`api/oauth.py`) and signing-key code
  (`api/oauth_keys.py`) no longer import any JOSE library directly.
- **Why**: de-risks the JOSE library choice — swapping joserfc for another implementation
  (e.g. PyJWT) becomes a single new provider file with no changes to the verifier or its
  seams, and collapses the security-critical JOSE surface into one module for the Phase 10
  audit. Behavior unchanged; full OAuth suite 200 passed / 1 skipped, plus 8 new provider
  contract tests (round-trip, error normalization, algorithm-allowlist enforcement).

## 2026-07-09 — S-009: migrate JOSE from deprecated authlib.jose to joserfc

- **JOSE library migration**: the OAuth resource-server verifier (`api/oauth.py`) and the
  embedded-AS signing key (`api/oauth_keys.py`) now use `joserfc` instead of the deprecated
  `authlib.jose`. Behavior is preserved: RS256 alg allowlist enforced at
  `jwt.decode(..., algorithms=...)`, time claims validated via `JWTClaimsRegistry(leeway=)`,
  JWKS via `KeySet.import_key_set`, `kid` lookup via `get_by_kid`. Signing keys now pin the
  `kid` explicitly with `ensure_kid()` (joserfc does not auto-assign one).
- **Dependency**: `pyproject.toml` swaps `authlib>=1.6,<2` for `joserfc>=1.0,<2`.
- **Tests**: the JOSE-specific helpers in `test_oauth_jwt_verifier.py` and `test_oauth_keys.py`
  were updated to mint tokens/keys with joserfc (structural library migration only — all
  assertions unchanged). Full OAuth suite: 200 passed, 1 skipped.
- Resolves the S-009 maintenance item; unblocks the embedded-AS `/token` endpoint (Phase 7)
  to sign on the same library as the verifier.

## 2026-07-09 — Embedded OAuth AS Phase 2: persistent registered-client store

- **Registered-client store** (`src/menhir/api/oauth_client_store.py`): SQLite-backed
  `OAuthClientStore` holding OAuth clients that register via Dynamic Client Registration
  (Phase 4 writes to it). Records carry `client_id`/`client_name`/`redirect_uris`/`scopes`/
  `token_endpoint_auth_method` plus a `client_secret_hash` — provenance for tokens minted in
  Phase 7. `register`/`get`/`all`/`verify_secret`; duplicate `client_id` raises `ValueError`.
- **Secrets never stored plaintext**: only sha256 hashes are persisted; `verify_secret` uses
  `hmac.compare_digest` (constant time). Public PKCE-only clients (`token_endpoint_auth_method
  = "none"`) store an empty hash and never authenticate by secret.
- **Shared AS database**: bound to `oauth_as_db_path()/menhir_oauth_as.db` — the embedded-AS
  state DB that Phase 5's auth-code store will also use (as a separate table), distinct from
  the per-client-token `client_tokens.db` subsystem. Storage layer only; no HTTP this phase.

## 2026-07-09 — Embedded OAuth AS Phase 1: local signing key + JWKS endpoint

- **Local RSA signing key** (`src/menhir/api/oauth_keys.py`): a 2048-bit RSA key is
  generated on first use, persisted as a private JWK to `oauth_as_db_path()/oauth_signing_key.json`
  with `0o600` file mode, and reloaded thereafter. The key carries a stable RFC 7638
  thumbprint `kid`, so caching clients survive server restarts. `get_signing_key()` is a
  lazy module singleton.
- **JWKS endpoint**: `GET /.well-known/jwks.json` serves the public key set
  (`{"keys": [...]}`, no private material) unauthenticated, matching the existing
  `.well-known` discovery routes. Foundation for the embedded AS `/token` (Phase 7) and
  resource-server self-wiring (Phase 9). Uses Authlib JOSE (consistent with the existing
  verifier; joserfc migration deferred to S-009).

## 2026-07-09 — Per-client token tier: list clients + MCP tools

- **List clients**: `GET /api/admin/clients` (operator-gated) and MCP tool `list_clients`
  return registered non-revoked clients as `client_id`/`client_name`/`tier`/`created_at` —
  never any token material.
- **MCP management tools**: `mint_client` / `revoke_client` / `list_clients` (all operator
  tier) manage per-client tokens from within an MCP session via a shared store accessor
  (`get_client_token_store()`), complementing the REST `/api/admin/*` endpoints.
- **Admin gate hardening**: bootstrap is now POST-mint only — the `is_mint` check is
  method-aware, so a `GET /api/admin/clients` (list) always requires a real operator
  credential and is never reachable via the loopback bootstrap path.

## 2026-07-09 — Enforced per-client token tier (tamper-proof provenance)

- **Enforced tier** (`MENHIR_CLIENT_TOKENS_ENABLED=1`): each bearer token resolves via a
  hashed registry to a registered `client_id`/`client_name`/`tier`, bound with
  `trust_identity_headers=False` so a caller cannot relabel itself via `x-yawn-*` headers
  (tamper-proof). Unknown / revoked / missing tokens are rejected 401. When enabled the tier
  owns protected auth (like OAuth mode).
- **Admin gate for `/api/admin/*`**: the operator key OR an operator-tier minted token
  authorizes any admin action. An unauthenticated loopback caller may ONLY mint, and only
  while no active token exists (trust on first use); revoking the last active token re-opens
  bootstrap. Loopback-origin admin is trusted only when the server is loopback-bound (a
  network bind behind a same-host reverse proxy does not get loopback admin).
- **REST endpoints**: `POST /api/admin/clients` (mint — returns the raw token once) and
  `POST /api/admin/clients/{client_id}/revoke`.
- **Storage**: `ClientTokenStore` at `oauth_as_db_path()/client_tokens.db` persists sha256
  token hashes only; the raw token is shown once at mint time. Enabling the tier counts as an
  authenticated mode for the no-auth bind-safety guard.
- Commits: `a9fe29a` (storage), `35e90f8` (verification core), `749da06` (wiring),
  `fa0c764` (loopback mint-only), `563f353` (trust-on-first-use bootstrap). See
  `docs/runbooks/client-token-tier.md`.

## 2026-07-09 — Loopback multi-client provenance (no-auth mode)

- **Per-client provenance in loopback no-auth mode**: in loopback no-auth mode (no static keys,
  OAuth disabled), the middleware previously short-circuited before binding any identity, so all
  local clients were anonymous. It now derives self-declared client identity from
  `x-yawn-client-name` / `?client_name=` and binds it via `bind_request_session` for
  telemetry/provenance, without changing access/authorization behavior (no tier bound).
- **Stable `client_id` from `client_name`**: `_request_session_headers` derives a stable
  `sha256(client_name)[:16]` id when a real (non-default) label is supplied and no `client_id` or
  api_key is present. Gated on `trust_identity_headers`, so the OAuth path is unaffected (an empty
  principal `client_id` stays empty — byte-for-byte unchanged).
- Trust model: labels are **cooperative, not enforced** (safe on loopback; enforced identity is the
  future per-client-token tier). New tests in `tests/test_loopback_multiclient_provenance.py`.

## 2026-07-09 — OAuth hardening: bind guard, gated JWKS refresh, stable client identity (S-001..S-010)

- **OAuth-aware bind safety guard** (S-001a/b/c): `validate_no_auth_bind_safety` now accepts
  `oauth_enabled=True` so OAuth-only remote deployments (no static keys) can bind to non-loopback
  hosts without raising `ValueError`. `__post_init__` passes `build_oauth_config(self).enabled`
  via a deferred local import to avoid circular dependency. Diagnostics
  (`no_auth_remote_bind_guard` check + `no_auth_remote_bind_allowed` safety field) also respect
  OAuth mode.
- **Gated JWKS force-refresh** (S-002a/b + S-008): `_decode_with_cached_jwks` only issues a
  forced JWKS refetch when the token's `kid` is absent from the cached key set (genuine key-rotation
  signal). Malformed / expired / wrong-audience tokens never trigger an outbound fetch. A 30s
  rate-limit prevents attacker-driven JWKS load against the IdP.
- **Stable client identity for missing `sub`** (S-003): `_derive_subject` returns `client:<client_id>`
  for tokens without `sub` (common in client-credentials flows) instead of merging all such callers
  into `"oauth-user"`. Tokens lacking both `sub` and `client_id`/`azp` are rejected.
- **`x-yawn-client-name` ignored in OAuth mode** (S-004): the caller-supplied header is no longer
  trusted when OAuth is enabled; the token-derived `client_name` claim wins instead.
- **Pinned JWT algorithm allowlist** (S-006): `OAuthTokenVerifier` now constructs a
  `JsonWebToken(list(...))` pinned to `RS256` (configurable via `MENHIR_OAUTH_ALLOWED_ALGORITHMS`).
  Tokens with unexpected `alg` values are rejected before key resolution.
- **Closed wildcard CORS default** (S-007): `CORSMiddleware` is only added when
  `MENHIR_CORS_ORIGINS` is explicitly set; no default `"*"`.

## 2026-07-09 - Stale Verification Diagnostics v1 — verification coverage report

- **`scripts/maintenance/report_stale_verifications.py`** (new): readonly CLI tool that fetches
  stale file-anchored memories and their verification receipts, classifies each receipt against
  its anchor (memory_uuid/project/path/timestamp), and produces a diagnostics report showing
  which anchors have valid post-dirty same-path receipts, which receipts are ignored (and why),
  and the latest valid outcome per anchor. Human-readable summary and `--json` mode. Environent
  fallbacks: `MENHIR_URL`, `MENHIR_TOOL_EVENTS_URL`, `MENHIR_READONLY_KEY`, `MENHIR_AGENT_KEY`.
  Report-only: never reads file contents, never clears dirty flags, never writes receipts.
- **Receipt classification**: pure functions `classify_receipt()` and `build_report_items()` in
  the CLI script, fully testable without HTTP/Neo4j. Valid receipts must match memory_uuid,
  project, path, and have `verified_at >= dirty_at` with a parseable timestamp. Ignored receipts
  carry a deterministic reason: `wrong_memory_uuid`, `wrong_project`, `wrong_path`, `pre_dirty`,
  or `timestamp_error`. Malformed timestamps are handled conservatively — never crash, never
  treated as valid.
- **Output status values**: `no_receipt`, `only_ignored_receipts`, `valid_still_valid`,
  `valid_outdated`, `valid_unclear`. Simple and deterministic.
- **Core invariant preserved**: a wrong-path, wrong-project, pre-dirty, or malformed-timestamp
  receipt cannot look valid. The report never marks a stale memory fresh.
- Tests: `tests/test_report_stale_verifications.py` (35) — classification, report building,
  counts, JSON roundtrip, human output, network failure exit, no file-content safety assertion.
- Docs: `docs/runbooks/stale-verification-diagnostics.md` — purpose, CLI usage, JSON mode,
  environment variables, status values, receipt validity rules, safety notes, known limitations.
- No Phase 3 changes, no TurnEvidence changes, no file content capture, no transcript capture.
- No lifecycle mutation: no auto-refresh, no dirty clearing, no deletion/expiration, no
  supersession, no ranking changes, no review-task creation.

## 2026-07-08 - Real DB Smoke Receipt Pack v1 — Hook Center stale anchor lane

- **New smoke harness** `scripts/smoke/hook_center_stale_lane_smoke.py`: proves the full
  stale-file-anchor lane against a **real** Neo4j — file event -> dirty -> stale detection
  -> recall label -> formatter/context warning -> verification-receipt enrichment (path-aware,
  post-dirty only). 12 checks, all PASS on a throwaway backend.
- HTTP endpoints run against a self-served throwaway Menhir (real router over a real Neo4j
  adapter; no full runtime, no embedder). Recall/formatter/context and receipt-matching run
  in-process through the **real** services against real Cypher; only the embedding-dependent
  graphiti vector search is seeded.
- Proves the core invariant *a wrong current-state view is worse than a miss*: wrong-path,
  pre-dirty, and malformed (HTTP 400) receipts never reassure; an `outdated` receipt yields
  `do_not_rely_update_or_supersede` and mutates no lifecycle state.
- Tests: `tests/test_hook_center_stale_lane_smoke.py` (10 tests, mocked HTTP + backend, no
  Neo4j) — JSON-only output, exit codes, honest skip/fail distinction, no file-content upload.
- Docs: `docs/smoke/2026-07-08-hook-center-stale-lane.md` (receipt),
  `docs/runbooks/hook-center-stale-lane-smoke.md` (runbook), pointer in
  `docs/hook-center-tool-events.md`.
- Validation slice only: no lifecycle behavior, no Phase 3 changes, no TurnEvidence changes,
  no file content or transcript capture.

## 2026-07-08 - Stale Recall Advisory Pack v1 — LLM-facing advisory on stale recall items

- **Stale-action advisory** on stale recall output: stale items now include `stale_action`
  (`"verify_current_file_before_relying"`) and `stale_advisory` (prose telling the LLM to
  inspect the current file before relying). Only emitted when `stale_anchor=true`.
- **No stale_action/stale_advisory** on `stale_anchor=false` items or unlabeled items.
- **Advisory-only**: no auto-refresh, no dirty clearing, no filtering, no down-ranking,
  no deletion or expiration.
- Tests: 7 new formatter tests added to `tests/test_recall_stale_labels.py` — stale_action,
  stale_advisory content, stale_false omits, unlabeled omits, compact mode, full mode.
- Docs: `docs/hook-center-tool-events.md` updated with advisory output shape.
- No Phase 3 changes, no TurnEvidence changes, no file content capture, no transcript
  capture.

## 2026-07-08 - Context Builder Stale Advisory Pack v1 — stale advisory in context paths

- **ContextBuilderService.build_context()** now emits an inline stale advisory line
  (`⚠️ Stale file anchor: <path> changed after...`) for stale file-anchored memories.
- **`_compact_memory_item`** formatter now passes through `stale_anchor`, `stale_action`,
  and `stale_advisory` when the row dict contains `stale_anchor_info`. Used by
  `recall_context_memories` tool for `relevant` items.
- **`recall_context_memories`** tool includes `stale_anchor_info` from recall results in
  the dict passed to `_compact_memory_item`.
- **`STALE_ACTION`/`STALE_ADVISORY`** moved from `menhir.mcp.formatters` to
  `menhir.services.stale_labeling` so both formatters and context builder can import
  them without creating bad dependency direction.
- Tests: 8 new tests in `tests/test_recall_stale_labels.py` — `_compact_memory_item`
  stale handling (advisory, non-stale omits, unlabeled omits, advisory content) +
  ContextBuilderService stale advisory (stale warning, non-stale omits, unlabeled omits).
- Docs: `docs/hook-center-tool-events.md` updated with context path coverage.
- No Phase 3 changes, no TurnEvidence changes, no file content capture, no transcript
  capture. Advisory-only throughout.

## 2026-07-09 - Stale Anchor Verification Receipts v1 — durable audit receipts

- **StaleAnchorVerification** storage in `ToolEventRepository`: `record_stale_anchor_verification()`,
  `list_stale_anchor_verifications()`, `latest_stale_anchor_verifications()`. Nodes created as
  `(:StaleAnchorVerification)` with full receipt properties. Outcome validated against allowed set.
- **API endpoints**: `POST /api/tool-events/stale-verifications` (agent tier) and
  `GET /api/tool-events/stale-verifications` (readonly tier) with `memory_uuid`, `project`, `path`,
  `limit` filters.
- **Adapter delegation**: `MemoryGraphAdapter` exposes `record_stale_anchor_verification`,
  `list_stale_anchor_verifications`, `latest_stale_anchor_verifications`.
- **Recall enrichment**: `RecallService.recall()` fetches latest post-dirty verification for stale
  items and attaches `stale_verification` to `stale_anchor_info`. Best-effort — failure logs and
  continues without verifications.
- **Advisory resolution**: `_resolve_stale_advisory()` in `formatters.py` adjusts action/advisory
  based on verification outcome. `still_valid` → verified advisory; `outdated` →
  `do_not_rely_update_or_supersede` action + stronger advisory.
- **Context builder** updated for verification-adjusted inline warnings.
- **New verification constants** in `stale_labeling.py`: `STALE_ACTION_OUTDATED`,
  `STALE_ADVISORY_OUTDATED`, `STALE_ADVISORY_STILL_VALID`, `ALLOWED_VERIFICATION_OUTCOMES`.
- **CLI script** `scripts/maintenance/record_stale_anchor_verification.py` — supports
  `--dry-run`, `--json`, `MENHIR_AGENT_KEY`.
- Tests: `tests/test_stale_anchor_verifications.py` (39) — repository validation, API routes,
  verification enrichment, formatter output, CLI.
- Docs: `docs/hook-center-tool-events.md` added Stale Anchor Verification Receipts v1 section.
- No Phase 3 changes, no TurnEvidence changes, no file content capture, no transcript capture.
- Receipt/audit-only: no auto-refresh, no dirty clearing, no filtering, no down-ranking,
  no deletion/expiration, no auto-supersession.

## 2026-07-08 - Recall Stale Label Pack v1 — stale-anchor labeling on recall output

- **Stale-anchor labeling** on recall output: each `ScoredMemory` gains an optional
  `stale_anchor_info` dict. Stale items get `stale_anchor=true, stale_reason, dirty_at,
  anchored_at, path`. Non-stale items get `stale_anchor=false`. Label-only: no filtering,
  no deletion, no expiration, no down-ranking.
- **`ScoredMemory.stale_anchor_info`** — new optional field on the frozen dataclass.
- **`src/menhir/services/stale_labeling.py`** — pure helper `label_stale_anchors(items,
  stale_anchors)` for dict-level enrichment with uuid and name fallback matching.
- **`_compact_scored_item`** formatter includes stale fields when present; shown in both
  compact and full modes.
- **Wiring** inside `RecallService.recall()` — calls `adapter.stale_anchored_memories()`
  best-effort after temporal enrichment. Failure logs and continues without stale labels.
- Tests: `tests/test_recall_stale_labels.py` (18) — pure helper coverage (match by uuid,
  non-match, stale fields, multiple items, no removal, no rank change, empty anchors,
  name fallback, uuid preserved) + service integration (stale labels applied, failure
  resilience, no results removed, no rank change) + formatter output (stale fields
  included, stale=false, omitted when None, compact mode).
- Docs: `docs/hook-center-tool-events.md` updated with Recall Stale Labeling v1 section.
- No Phase 3 changes, no TurnEvidence changes, no file content capture, no transcript
  capture.

## 2026-07-08 - Hook Center Actionability Pack v1 — stale endpoint, dirty report, policy guard

- **Stale-anchor diagnostic endpoint** `GET /api/tool-events/stale` (readonly) — returns stale
  anchored memories directly via `adapter.stale_anchored_memories()`. Supports `project` and `limit`
  query params. No write behavior.
- **Dirty-file report script** `scripts/maintenance/report_dirty_files.py` — CLI tool that fetches
  `GET /api/tool-events/dirty` and prints a human-readable summary or `--json` output. Respects
  `MENHIR_TOOL_EVENTS_URL`, `MENHIR_URL`, and `MENHIR_AGENT_KEY`. Report-only: never clears dirty
  flags or refreshes structure.
- **Policy Guard** `scripts/hooks/menhir_policy_guard.py` — optional `PreToolUse` hook that reads
  `.menhir/policy.json` and can `watch`, `warn`, or `block` edits to protected files. Uses
  `fnmatch` path matching. Handles rename (checks both paths). Never calls an LLM, never uploads
  file contents. Fail-open: no policy file / non-file tool / malformed input / missing path → exit 0.
- Tests: `tests/test_hook_center_actionability.py` (20) — stale endpoint (returns anchors, project/limit
  params, empty), report script (URL resolution, auth header, JSON mode, summary mode, network failure),
  policy guard (no policy, malformed, non-file, frozen warn, frozen block, branch scope, rename,
  backslash normalization, no content in output, watch mode). Gate: `pytest tests -q -k "hook_center or
  tool_event or dirty or stale or policy_guard"`.
- Docs: `docs/hook-center-tool-events.md` updated with Actionability Pack v1 sections; `scripts/hooks/README.md`
  updated with Policy Guard install/config.
- No Phase 3 changes, no TurnEvidence changes, no file content capture, no transcript capture.

## 2026-07-08 - Hook Center Live Smoke v1 — end-to-end smoke harness

- **Live smoke script** `scripts/smoke/hook_center_live_smoke.py` — validates Hook Center
  components end-to-end against a throwaway Menhir instance: checks server readiness, POSTs a
  `file_changed` event, queries dirty/stale endpoints, runs `report_dirty_files.py`, and tests
  `menhir_policy_guard.py` warn/block modes. Supports `--url`, `--project`, `--path`,
  `--require-stale`, `--skip-policy`, and `--json`. Result states: `PASS`,
  `PASS_WITH_UNSCANNED_FILE`, `FAIL`. Never uploads file content or captures transcripts.
- **Runbook** `docs/runbooks/hook-center-live-smoke.md` — purpose, prerequisites (throwaway
  Menhir), usage, expected output, troubleshooting, safety notes.
- Tests: `tests/test_hook_center_live_smoke.py` (10) — URL resolution, no content in payload,
  accepted=false fail, accepted+unscanned → PASS_WITH_UNSCANNED_FILE, report script failure,
  policy guard warn/block, require-stale, skip-policy.
- No runtime changes. No Phase 3 changes. No TurnEvidence changes. No file content capture.
- Docs: `docs/hook-center-tool-events.md` and `scripts/hooks/README.md` linked to the runbook.

## 2026-07-08 - Hook Center / tool-event capture v0 (stale file-reference prevention) — +PR-review fixes

- New deterministic event layer so file edits mark memory/context stale WITHOUT trusting the LLM to call a memory tool. A hook observes a file edit/write/delete/rename and POSTs a normalized `file_changed` event; menhir marks the affected structure-file node dirty and lets recall/diagnostics detect memories anchored to a file that changed after they were anchored. Reuses the EXISTING structural code graph (`:Entity{structure_role:'file'}` + `ANCHORED_TO{created_at}`) — no new node architecture, no schema change. Plan: `.agent/plans/menhir-hook-center-tool-events-v0.md`; docs: `docs/hook-center-tool-events.md`.
- `infrastructure/tool_event_repository.py` (new): `ToolEventRepository` — `record_file_event()` sets `structure_dirty`/`dirty_at`/`last_event_op`/optional `after_hash`+`mtime` on the matching file `:Entity` (rename marks both paths; a file not yet scanned is accepted, marks nothing, never errors; stores NO content); `stale_anchored_memories()` returns `(sem)-[a:ANCHORED_TO]->(f)` where `f.structure_dirty AND f.dirty_at > a.created_at`; `list_dirty_files()`/`clear_file_dirty()`/`dirty_stats()`.
- `api/routes.py`: `POST /api/tool-events` (agent) — forward-compatible name; v0 handles `file_changed`, accepts-and-ignores other `event_type`s; derives `structure_project` from `project_root` basename; no content/transcript required. `GET /api/tool-events/dirty` (readonly) — dirty files + stale anchors diagnostic. `memory_graph_adapter`: additive delegators.
- `scripts/hooks/menhir_file_event.py` (new): stdlib hook mapping a Claude/Codex `PostToolUse` payload (Edit/Write/MultiEdit/NotebookEdit/create/delete/move) to the normalized event; local sha256 of the file (HASH only, never content; skipped on delete); fail-open (menhir down / unreadable file / malformed input -> log + exit 0, never blocks the tool, never prints into agent context); `--dry-run`. Reuses the producer shared-core helpers. OpenCode has no clean file-event hook surface -> documented limitation. `scripts/hooks/file-event-hooks.example.json` gives the Claude/Codex registration.
- **PR review fixes:**
  - Hook paths are normalized to repo-relative structure paths when possible (absolute paths under `project_root` → `src/foo.py`; original path stored in `metadata.original_path`).
  - Project-scoped dirty marking falls back to path-only marking when `structure_project` does not match, avoiding false negatives.
  - Unsupported non-file event types can be accepted-and-ignored without requiring a path in the request body.
- Tests: `tests/test_hook_center_tool_events.py` (35) — event schema/minimal event, optional metadata non-fatal, Claude+Codex normalization, hook fail-open, dirty marking, anchored-memory stale detection, delete/rename don't crash, NO content sent, path normalization (absolute/relative/outside-repo/original-path metadata), project-scope fallback (match/mismatch/no-path/rename), endpoint accept-ignore-no-path, file_changed-no-path 400. Gate (risk-based, NOT full suite — additive new subsystem, no schema/runtime/dep change): targeted selector 73 passed. Producer TurnEvidence + Phase 3 consumer behavior unchanged.

## 2026-07-08 - Phase 3 cross-check-quality pack v1: deterministic SUM arithmetic grounding (promoted ON)

- Precision-preserving cross-check adjustment: "arithmetic is not a belief." When a fold-SUM's amounts are each an EXPLICIT price literally present in their source span (distinct tokens, summing to the value), the arithmetic is proven DETERMINISTICALLY from source text — strictly stronger than the blind holistic re-derivation (Lever B), which for that case is pure false-abstention noise. `perception.py`: `_sum_arithmetic_grounded()` + `_price_token_count()` (boundary-guarded standalone-price match: `$50`/`50`/`50.00`/`50 dollars`, rejects `150`/`2.50`/`50.5`, allows a trailing sentence period). When grounded, the gate SKIPS the holistic veto-4 (`triangulated=True`) and continues to the sharper veto-5 verifier, which still audits item MEMBERSHIP/double-count — so the wrong-write envelope is unchanged. SUM-only, and behind `enable_sum_grounding`.
- Safety by construction: a hallucinated price (not in any span), an in-span double-count (two `$40` events, one `$40` token), or a mis-sum all fail grounding -> fall through to the unchanged holistic veto. Cross-episode re-narration double-counts are caught upstream (Lever C2 dedup + veto-2b unresolved-coreference), before veto-4.
- Instrumentation (items 1-2): `GateDecision.abstained_value` + `cross_margin` on a cross-check veto (the value under test + |value - holistic|, since `value` is None on an abstention), and `sum_grounded` on the decision + a `view_audit_sum_grounded` audit stamp on grounded commits.
- Config: `MENHIR_PERSONAL_MEMORY_SUM_GROUNDING` (settings `personal_memory_consolidation_sum_grounding`), threaded /api/phase3/run + scheduler -> consolidate_personal_memory -> perceive_and_fold. **Default PROMOTED to True** after live characterization (below); set `=0` to disable. Gate/perceive library defaults stay False (opt-in for direct callers/tests).
- **Live characterization (throwaway :8099, gpt-4o-mini, real :8090 untouched), OFF vs ON, 5 SUM phrasing variants, N=5 (ON 2x):** cross-check-dominated variants jumped `two-episode` 40%->100% and `one-sentence` 40%->90%; `worded`/`sequential` stayed ~100% (grounding just makes them deterministic/cheaper: `llm_calls` 7->6, holistic skipped); `list` is high-variance on count_floor/verification (a separate extraction gap grounding doesn't touch). **`wrong_view_writes=0` in EVERY cell across OFF + 2x ON** — item 5's promotion gate met. Mechanism confirmed via `llm_calls` (grounded commits skip the holistic call and rescue the OFF holistic-veto abstentions).
- Tests: `tests/test_cross_check_quality_pack.py` (20) — `_price_token_count` boundary cases; grounding SAFETY (hallucinated/double-count/mis-sum NOT grounded; clean case grounded); gate skips holistic only when grounded, KEEPS the verifier, opt-in default off at the gate, SUM-only. `tests/test_consolidate_personal_memory.py` +2 (settings default True + env disable; threads to perceive). Full suite 2108 passed, 31 skipped.

## 2026-07-08 - Wire verify_retries to config (opt-in, default 0) + live characterization finding

- Follow-up to the consumer-quality pack: the `verify_retries` gate param is now reachable from config as `MENHIR_PERSONAL_MEMORY_VERIFY_RETRIES` (settings `personal_memory_consolidation_verify_retries`, default 0 = behaviour unchanged), threaded through `/api/phase3/run` and the maintenance scheduler into `consolidate_personal_memory` -> `perceive_and_fold`. `config/settings.py` (field + env read), `services/scheduler_tasks.py` (param + pass-through), `api/routes.py` (route reads the setting), `services/maintenance_scheduler.py` (field + call), `core/runtime.py` (wiring).
- **Live characterization (throwaway menhir :8099, gpt-4o-mini, real :8090 untouched):** a focused 2-purchase fold-SUM probe (N=10 each) commits 5/10 at BOTH retries=0 and retries=1 (0 wrong, 0 duplicate writes). Every abstention fired on `perception_abstained_cross_check` (Lever B holistic) with `llm_calls=4` — the pipeline stops at the cross-check gate, BEFORE the verifier (Lever C4) runs, so `verify_retries` is structurally unable to rescue it. Decision: **default stays 0** (the knob is opt-in infra for future tuning, NOT enabled). The `count_vs_spend_partial` receipt and the `verify_votes`/`verify_k`/`verify_attempts` receipt-clarity fields were confirmed firing live and are the durable value. Full evidence: archolith-bench `benchmarks/menhir-phase3-view-consolidation-2026-07-07.md`.
- Tests: `tests/test_consolidate_personal_memory.py` +2 (settings reads the env var; task threads `verify_retries` to `perceive_and_fold`, default 0). No consumer LOGIC changed; all guards still pinned.

## 2026-07-08 - Phase 3 consumer-quality pack v1 (count-vs-spend receipt, verify retry/clarity, corrections)

- Consumer-side pack governed by the invariant **a wrong current-state View is worse than a miss** — no change loosens precision. Plan: `.agent/plans/menhir-phase3-consumer-quality-pack-v1.md`. Item 1 scoped SAFETY-ONLY (co-extraction stays the extractor's stochastic job; count-vs-spend stays a characterization case, not a gate).
- `services/perception.py`: `count_spend_compound(text)` — deterministic detector for a "bought N <plural-noun> for $M [total]" clause (N>=2). Used ONLY to record a `count_vs_spend_partial` observability receipt when the compound is detected but the run committed only one of {count, spend} for that noun — the fail-closed is now legible, never a silent miss. It emits no Event and writes no View; gated behind `record_abstentions`, so existing behavior/tests are unchanged.
- `services/perception.py`: verifier receipt clarity — `verify_candidate_detailed` returns `(ok, votes, k)`; `GateDecision` gains `verify_votes`/`verify_k`/`verify_attempts`; a fail-closed SUM now records HOW CLOSE the audit was. The gate accepts a bool OR the `(ok, votes, k)` tuple, so existing bool verifiers are unaffected (vote detail stays None).
- `services/perception.py`: opt-in `verify_retries` (default 0 = behavior identical) on `gate`/`perceive_and_fold` — re-runs the FULL k-sample verifier vote up to `1+retries` times, committing as soon as one attempt clears. Each attempt keeps the SAME unanimity bar, so a flaky-but-correct SUM gets more chances without lowering per-attempt precision; an always-failing verifier is never rescued.
- `services/correction_resolver.py`: three new precision-first correction connectives — arrow `X -> Y` (ASCII arrow, `-+>`/`=>`), reverse `to NEW from OLD`, and `NEW replaces/replacing OLD` / `OLD replaced by NEW`. Each requires an explicit connective and is protected by the existing unique-value-match safety net (can only re-value a View that already holds `old`). ASCII-only (no unicode arrow).
- Tests: `tests/test_consumer_quality_pack.py` (26) — new correction phrasings + safety (value-match/no-target abstain), `count_spend_compound` detector + partial receipt (and no-receipt without a compound), `verify_candidate_detailed` votes, `verify_retries` rescues a flaky SUM / never rescues a rejected one / bool verifier still works. All existing perception + correction suites unchanged (101 pass). Full suite: <pending>. Verified against archolith-bench offline phase3 smoke (6 scenarios, gate PASS, invariants clean). Stochastic effectiveness of count-vs-spend co-extraction + verify_retries recovery NOT measured live (no :8099 this session) — characterization pending a live 2x run.

## 2026-07-08 - TurnEvidence Producer Pack v1: Codex producer + shared core + dry-run/health

- Producer-side only pack: the hose now has THREE faucets (Claude, OpenCode, Codex) feeding the SAME `/api/turn-evidence` contract, with **zero server change** and no change to triage semantics, Phase 3, View logic, or any consumer behavior. Full guide: `docs/turn-evidence-producers.md`.
- `scripts/hooks/menhir_turn_evidence_common.py` (new): single source of truth for all producers -- the ONE triage table + `triage_user_prompt`, `prompt_hash`, `git_probe`, `collect_provenance`, `build_payload`, `post_evidence`, `log_failure`, dry-run/health formatters, and a shared `run_cli` (handles `--dry-run`/`--health` and the `MENHIR_TURN_EVIDENCE_ENABLED`/`MENHIR_TURN_EVIDENCE_DRY_RUN` env toggles). `git_fn` is injected so each producer keeps a monkeypatchable module-level `_git` seam.
- `scripts/hooks/menhir_turn_evidence.py` + `menhir_opencode_turn_evidence.py`: refactored to THIN ADAPTERS over the shared core (identity constants + one-line `build_evidence_payload`/`main` delegations; re-export the seams the existing suites reference). **Capture behavior byte-for-byte unchanged** -- both existing suites pass unmodified.
- `scripts/hooks/menhir_codex_turn_evidence.py` (new): third producer, `source_client="codex"`, `source_kind="codex_hook"`, `triage_version="codex-hook-v1"`. Codex exposes a Claude-compatible `UserPromptSubmit` `hooks.json` event, so it registers exactly like the Claude hook (event JSON on stdin); a `normalize()` maps Codex's `user_prompt`/`workspace_root` aliases. `scripts/hooks/codex-hooks.example.json` gives the registration.
- Ergonomics on every producer: `--dry-run` prints `would_capture`/`triage_reasons`/`source_client` and NEVER POSTs; `--health` prints local config (url, api_key_configured yes/no, versions, git_available, cwd) and NEVER POSTs or prints the API key or prompt text.
- Docs: new `docs/turn-evidence-producers.md` (system guide) + `scripts/hooks/README.md` (install/dry-run/health/env for all three clients); OpenCode plugin README + ADR 0001 updated to the three-producer + shared-core model.
- Tests: `tests/test_codex_turn_evidence.py` (junk drop, durable accept, alias normalisation, source_client labels, git/offline/malformed-stdin fail-open) + `tests/test_producer_pack.py` (3-way triage parity behavioral + structural [producers share the SAME triage objects], distinct source_client labels, `--dry-run`/`--health`/`DRY_RUN`-env/`ENABLED`-env never POST, health never leaks the key). `test_turn_evidence.py` + `test_opencode_turn_evidence.py` unchanged and green. Full suite: 2058 passed, 31 skipped.

## 2026-07-08 - Second TurnEvidence producer: OpenCode (same contract, no server change)

- The producer hose widened by exactly one faucet. **OpenCode** now feeds the SAME `/api/turn-evidence` contract as the Claude hook, with **zero server change** and no change to triage, Phase 3, View logic, or any consumer behavior. `source_client`/`source_kind`/`hook_version`/`triage_version` are all client-agnostic on the server, so a second producer needed only client-side files.
- `scripts/hooks/menhir_opencode_turn_evidence.py` (new): stdlib-only Python producer mirroring the Claude hook. Reads a JSON envelope on stdin (`prompt`, `session_id`, `cwd`), runs the SAME deterministic, LLM-free triage, and POSTs only candidates with `source_client="opencode"`, `source_kind="opencode_hook"`, `triage_version="opencode-hook-v1"`, `hook_version="menhir-opencode-turn-evidence-hook-v1"`. Same fail-open posture (Menhir down / git absent / malformed stdin -> exit 0), same prompt-redacting failure log, same git provenance envelope. Assistant/tool turns and transcript mode remain OUT of scope.
- `scripts/opencode-plugin/menhir-turn-evidence.js` (new) + `README.md`: thin OpenCode plugin (WIRING only, like the Claude `.claude/settings.local.json` registration). On every `chat.message` it extracts the user's text parts and pipes a JSON envelope to the Python producer fire-and-forget, swallowing every error so it can never block a chat turn. No triage, no network in JS. Not auto-installed into the live config.
- `scripts/hooks/menhir_turn_evidence.py`: **unchanged** (byte-identical) -- the Claude producer's behavior and identity labels are untouched.
- `tests/test_opencode_turn_evidence.py` (new, 13): junk drop, durable-example accept, `source_client="opencode"` payload + labels, prompt_hash/provenance present, git fail-open, junk-still-dropped-with-provenance, blank/missing prompt, offline non-blocking (log carries `source_client`, never the text), malformed-stdin `main()` fail-open, a Claude-labels-unchanged assertion, and a **cross-client triage parity test** asserting the OpenCode triage is byte-for-byte equivalent to the Claude triage (behavioral + structural: same verdict/reasons per prompt AND identical rule tables/regex patterns). ADR 0001 updated with the second-producer note.

## 2026-07-07 - TurnEvidence provenance metadata (additive, capture scope unchanged)

- Better labels on the evidence envelope WITHOUT widening what gets captured. No triage, Phase 3, or capture-category changes. `src/menhir/api/routes.py` + `turn_evidence_repository.py`: new optional `TurnEvidenceRequest` fields `source_client` + `hook_version`, forwarded through the route and stored as node properties. Omitting them (old payload shape) stores nulls -- no client breaks. `prompt_hash` is derived SERVER-SIDE (`derive_prompt_hash` = sha256 of text) so every node carries a deterministic, client-independent content fingerprint distinct from `turn_key` (which folds source/session/cwd for idempotency). Free-form `metadata` (project_root/git_branch/git_commit/...) stored verbatim. Neo4j is schemaless for properties -> no `_SCHEMA_V` bump, no index change.
- `scripts/hooks/menhir_turn_evidence.py`: hook emits `source_client="claude_code"`, `hook_version`, and a metadata envelope with `project_root` + `git_branch` + `git_commit` (cheap, CLIENT-SIDE, fail-open via a guarded `_git` helper with a 1.5s timeout; a non-repo dir costs one probe, not three) plus `prompt_hash`. Git runs in the hook, NEVER in Menhir, so the server keeps no git dependency; any git failure -> None and capture proceeds. Triage semantics unchanged; junk still short-circuits before provenance is gathered.
- `tests/test_turn_evidence.py` (+6) + `tests/test_api_routes.py` (`TestTurnEvidence` +3): old + new payload shapes accepted and forwarded; provenance stored; `prompt_hash` deterministic + content-sensitive; missing optional metadata non-fatal; hook carries provenance; git fail-open; junk drop unchanged. Full suite 2019 passed, 31 skipped. Validated live against a throwaway Menhir (direct Neo4j read confirmed the properties persisted) + archolith-bench `menhir-phase3` offline + live 2x (invariants clean). Deferred (not cheap for a stateless fail-open hook): `dropped_count_by_session`.

## 2026-07-07 - Phase 3 View-consolidation HTTP surface (archolith-bench black box)

- Narrow black-box endpoints so `archolith-bench menhir-phase3` can exercise the `:TurnEvidence` -> Phase 3 consolidation -> View pipeline over HTTP against a throwaway instance, without importing menhir or issuing Cypher. `src/menhir/api/routes.py`: `POST /api/phase3/run` (agent) runs `consolidate_personal_memory` over one explicit namespace (chat/embed built from settings like the scheduler job) and returns `{phase3_selected, dirty_after, views_written, abstained, corrections_applied, llm_calls, ...}`; `GET /api/phase3/status` (readonly) returns `{dirty, turn_evidence}`; `GET /api/views` (readonly) returns current counter Views each with `history`/`superseded` plus `subject='perception'` abstention receipts, split; `POST /api/phase3/reset` (agent) tears down a throwaway namespace.
- Reset gap fix: `:TurnEvidence` is keyed by `t.namespace` (not `group_id`), so the `group_id`-based `delete_namespace` never removed it. Added `TurnEvidenceRepository.purge_namespace` + `count_namespace` and `memory_graph_adapter` delegates (`purge_turn_evidence`/`count_turn_evidence`); `/api/phase3/reset` = guarded `delete_namespace` (partition + watermark) + `purge_turn_evidence`, leaving zero residue for re-runnable evals.
- `tests/test_api_routes.py`: `TestPhase3` (+7) — run invokes consolidation & reports metrics, 503 without a chat provider, namespace required (422), status dirty+evidence, `/api/views` splits user Views from perception receipts (with superseded/expired history), reset purges partition + TurnEvidence, reset refuses `default` (400). 21 passed.

## 2026-07-07 - Selective TurnEvidence capture (rename + deterministic triage)

- Correction to the same-day Turn-capture MVP: capture is now SELECTIVE, not transcript logging. Renamed `:Turn` -> `:TurnEvidence`, `/api/turns` -> `/api/turn-evidence`; the hook observes every user prompt but stores only prompts that pass deterministic, LLM-free triage. ADR 0001 updated with the Claude-MVP clarification.
- `scripts/hooks/menhir_turn_evidence.py` (renamed): `triage_user_prompt` — regex/substring signals (number, money, date, i_have/i_bought/i_use/preference/cessation/remember/change/decision/correction). Non-candidates ("rewrite this", "continue") are dropped; candidates POST `/api/turn-evidence` with `triage_reason[]` + `triage_version`. No LLM. Non-blocking, silent, prompt-redacting failure log.
- `src/menhir/infrastructure/turn_evidence_repository.py` (renamed): `TurnEvidenceRepository` — `record_turn_evidence` (stores triage_reason/version/prompt_length; MERGE on turn_key), `list_dirty_evidence_namespaces` / `load_user_evidence` (role=user), `evidence_exists`, `evidence_stats` (incl triage_reason/version counts). `:TurnEvidence` is never an `:Entity`/`:Episodic` label, so it can't surface in normal recall.
- `schema.py`: `_turn_evidence_index_queries()` — `:TurnEvidence` unique constraint + indexes. `memory_graph_adapter.py`: prefers user evidence for Phase 3, `record_turn_evidence`/`turn_evidence_stats` delegators. `routes.py`: `POST /api/turn-evidence` with triage fields. `perception_report.py`: "TurnEvidence Capture" section with triage counts.
- `tests/test_turn_evidence.py` (renamed, 18) + report tests: triage drops non-candidates / stores number+preference+cessation+decision, triage is deterministic & LLM-free, hook maps candidate -> payload, offline non-blocking, repository/adapter/report. 57 passed across evidence + canonicalization + consolidation + api + schema suites.

## 2026-07-07 - Turn capture MVP: Claude-first :Turn producer (ADR 0001)

- First real `:Turn` producer, capturing Claude Code **user prompts** as raw evidence so Phase 3 has real user-authored input. Plan: `.agent/plans/turn-capture-claude-hook.md`.
- `src/menhir/infrastructure/turn_repository.py` (new): `TurnRepository` — `record_turn` (MERGE on a `turn_key` idempotency hash; metadata JSON-serialized; role/text required), `list_dirty_turn_namespaces` / `load_user_turns` (filter `role='user' AND declarant='user'`), `turns_exist`, `turn_stats`. `Turn ≠ Episodic`; raw turns never enter recall.
- `src/menhir/infrastructure/schema.py`: `_turn_index_queries()` — `turn_key` unique constraint + namespace/role/recorded_at/session indexes; added to phase-1 bootstrap (not the readiness-gated set).
- `src/menhir/infrastructure/memory_graph_adapter.py`: adapter owns a `TurnRepository`; `list_dirty_namespaces`/`load_user_episodes` PREFER user Turns when any exist, else fall back to the legacy `user:`-prefix Episodic path. New `record_turn` + `turn_stats` delegators.
- `src/menhir/services/scheduler_tasks.py`: consolidation prefix-strip made tolerant (Turn text has no `user:` prefix).
- `src/menhir/api/routes.py`: `POST /api/turns` (agent tier) -> `graph_adapter.record_turn` via `asyncio.to_thread`; 400 on missing role/text.
- `src/menhir/services/perception_report.py`: report adds a Turn Capture section (table_exists, totals by role/source_kind, latest, phase3 user turns) and flips its conclusion when user Turns exist.
- `scripts/hooks/menhir_record_turn.py` (new): stdlib-only Claude `UserPromptSubmit` hook adapter — maps hook JSON to `POST /api/turns`, non-blocking (Menhir down => log + exit 0), silent stdout, failure log redacts the prompt. Opt-in via project-local `.claude/settings.local.json` (not committed global config).
- `tests/test_turn_capture.py` (new, 12) + `tests/test_perception_canonicalization.py` (+1): repository create/idempotency, role/text required, user-only query filters, Phase 3 prefers Turns / falls back, hook mapping + missing-prompt + offline-non-blocking, report turn stats. 33 passed with the report/consolidation suites.

## 2026-07-07 - Phase 3: dedicated consolidation extractor model

- Extractor matrix ({gpt-4.1-nano, gpt-4o-mini} x {k=3, k=5} x 3 scenarios x 3 trials, deterministic gate) showed **gpt-4o-mini @ k=3** recovers both known-good cases 3/3 (derived SUM=125 + stated=25) with 0 garbage; current prod `gpt-4.1-nano` gets 0/3 on the derived case (mis-keys as `grocery_spend=40`) and k=5 makes it worse. Results: `.agent/plans/phase3-extractor-matrix-results.md`.
- `src/menhir/config/settings.py`: new optional `personal_memory_consolidation_chat_model` (env `MENHIR_PERSONAL_MEMORY_CHAT_MODEL`, default empty = global chat model).
- `src/menhir/infrastructure/sync_llm.py`: `make_sync_chat(..., model=...)` overrides only the model name (same provider client), so one job can run on a stronger model without touching Graphiti enrichment.
- `src/menhir/core/runtime.py`: wires the setting into the consolidation job's sync chat. `.env` (untracked) sets `MENHIR_PERSONAL_MEMORY_CHAT_MODEL=gpt-4o-mini`. Live-verified: env -> settings -> override -> real call returns OK.
- `tests/test_consolidate_personal_memory.py`: +2 tests (model override honored + falls back to global; settings reads the env). 9 passed.

## 2026-07-07 - Phase 3 measure-key canonicalization + stated-span guard + debug report

- **Verified finding first:** Phase 3 (`consolidate_personal_memory`) cannot fold Views on real data — the dirty detector needs `Episodic` content starting `user:` and 0/1718 live episodes have it (all `source` values are agent/tool ids; no role/speaker/source_kind fields exist). Even with correctly-shaped user turns, prod `gpt-4.1-nano` k=3 abstained on a clean bike-spend case purely from measure-key scatter. Two-track split agreed: this patch is the narrow, unblocked track (NOT conversational-turn capture, NOT global STATEMENT-only). Plan: `.agent/plans/phase3-canonicalization-guards.md`.
- `src/menhir/services/perception.py`: **measure-key canonicalization before the consistency gate.** `canonicalize_measure_key` (small alias table seeded ONLY from observed scatter — `cycling_*`→`cycling_spend`, watch-list→`watchlist_item_count`; `_number`→`_count` cleanup; idempotent) + `canonicalize_samples` (rewrites each group's measure and merges within-sample collisions by UNION + provenance dedup, so an overlapping sub-measure never double-counts). Applied in `perceive_and_fold` before `gate`; raw→canonical map exposed on `PerceptionResult`. Existing measures (`bike_spend`, `playlists`, `bikes`, `tanks`, ...) map to themselves — no-op for current tests/Views.
- `src/menhir/services/perception.py`: **stated-value span guard** (`VETO_UNSUPPORTED_STATED`, opt-in via `enable_stated_span_guard`). A `reducer="stated"` measure whose numeric value isn't present in a linked source span is quarantined; fold-derived sum/count/distinct are EXEMPT. `consolidate_personal_memory` pins it on; default off keeps existing behavior/tests.
- `src/menhir/services/perception_report.py` (new): `build_phase3_report` / `format_phase3_report` / `probe_capture_metadata` — re-runs extract→canonicalize→gate for observability (raw candidates, raw→canonical collapse, gate accepts/rejects by veto, quarantines, fold-derived preserved) and states outright when user-turn capture metadata is absent.
- `tests/test_perception_canonicalization.py` (new, 11 tests): scatter collapse pre-gate, stated-total recovery under scatter, within-sample union without double-count, iPhone-count-1 not promoted, span guard quarantine + opt-in + grounded-admit, bike-spend SUM=125 still folds end-to-end, guard exempts fold-derived SUM, report flags missing capture metadata + collapse table. Suite: perception + fold + windowed + consolidate = 93 passed.
- Live prod-LLM re-check: canonicalization collapsed the known `cycling_*` names so `cycling_spend` now concentrates to 125 at 2/3 (was full scatter); residual abstention is the model inventing fresh names + strict unanimity threshold — deferred to track-2 (extractor/k/threshold) and the future `Conversation Turn Capture Surface` ADR.

## 2026-07-06 - R2 facet: Phase-4 active wiring PARKED (shadow-only); test/symbol fix

- **Decision: keep FACET shadow-only; Phase-4 active wiring (`enable_facet_candidates`) parked, not implemented.** A three-gate investigation found the reranker's net-new over menhir's existing stack (real-embedding recall + `ScopeWarden` scope discipline) marginal — the seam stays reserved and unwired. Full write-up: `.agent/plans/r2-facet-production-integration.md` (gates a/b/c) + `archolith-bench .agent/benchmark-notes/facet-r2-gate-b-anchor-noise.md`.
  - Gate (a): FACET is a re-ranker, not a generator (generator floods the scope-filtered corpus — redundant with `ScopeWarden`).
  - Gate (b): reranker is robust to real anchor noise (~75% spurious, mean 9 anchors/mem measured on the live-menhir clone) — graduates even at total structural-anchor loss — because the win is scope/belief (metadata), not structural convergence. Anchor quality is not a blocker; it also isn't the value.
  - Gate (c): against a real OpenAI embedding baseline, FACET's net-new recall is ~1 gold / 23 (~4%), degraded further by anchor noise on the real graph.
- `src/menhir/domain/facet_derivation.py` (fix `593fdce`): test-named DEFINES symbols now route to the `test` facet regardless of origin (graph anchors OR prose), so a query's `test=` meets the candidate's `test=` — the "test_* lands in symbol" mismatch that silently broke test-name convergence. No meet-point weight change. `tests/test_facet_derivation.py`: +1 regression test (10 total).
- Observe-only facet stack (Phases 1-3) unchanged and retained: `enable_facet_shadow` stays default-OFF; the live shadow keeps measuring in case a larger/different corpus or a repurposing use-case reopens the question.
- Measurement tooling (read-only, uncommitted-to-hot-path): `scripts/_measure_facet_generator.py`, `scripts/_measure_anchor_quality.py` (menhir-frontier); anchor-noise regime + sweeps in archolith-bench.

## 2026-07-02 - D0 retrieval entropy into menhir (view-reachability probe)

- `src/menhir/services/view_entropy.py` (new): `probe_view_reachability` — for each current View, recall its own canonical surface in-namespace and record the rank + footprint (memories, ~chars/4 tokens) of the greedy rank walk to it. The View registry is the deterministic sufficiency source (the D0 handoff's option (a)): no labels, no LLM. Probes are pure reads (`update_access=False`). Also `walk_to_target` + `estimate_footprint_tokens` (intentionally not tiktoken — regression-metric units must be environment-stable).
- `src/menhir/services/recall_service.py`: `recall(..., update_access=True)` — `False` skips `_post_recall_updates` entirely (no `last_accessed` touches, no edge reinforcement, no rehydration), so a measurement never reinforces the nodes it measures; default path byte-for-byte unchanged. Trace assembly now computes `view_reachability` (first current View in the shipped results; superseded versions never count).
- `src/menhir/domain/retrieval_trace.py`: new frozen `ViewReachability` (uuid, view_kind, 1-based rank, tokens_to_view) + optional `RetrievalTrace.view_reachability`.
- `src/menhir/infrastructure/view_repository.py`: `list_views` rows now also carry `uuid` + `namespace` (group_id) — additive, needed to locate a View in ranked results and probe inside its silo.
- `src/menhir/core/backend_protocol.py` + `core/backend_impl.py` + `api/routes.py`: `view_entropy` op on the protocol, RuntimeProvider (wires recall_service + graph_adapter into the probe), HTTP BackendClient, and the `backend_invoke` whitelist.
- `src/menhir/mcp/tools/ops/view_entropy.py` (new) + `ops/__init__.py`: `view_entropy` MCP tool (readonly tier), registered in `OPS_TOOLS`.
- `tests/test_view_entropy.py` (new, 11 tests): walk/footprint math, unreached censoring, namespace threading, the pure-read contract, `update_access` gate on/off, and trace view-reachability incl. the superseded-View exclusion. Full suite: 1755 passed; the 6 failures are pre-existing on HEAD (verified via stash), none related.
- `.agent/endpoints.md`: documented `mcp.tool.view_entropy`.

## 2026-07-02 - Productionize the View primitives (proven -> always-on)

- WS1 `src/menhir/services/scheduler_tasks.py` + `services/maintenance_scheduler.py`: new `sync_experience_counters` maintenance job (hourly; gated by `experience_counter_enabled`; disabled with the rest of the scheduler under `MENHIR_BENCHMARK_MODE=1`, so benchmark A/B is unaffected) folds telemetry into supersedable experience-counter Views — `failure_events -> '<op>_<err>_failed'`, `memory_revisions -> '<field>_revised'`. Telemetry store sourced from the module `telemetry_store` singleton (no constructor widening); bridges called synchronously like `observe_queue_health`. Registered across the 5 scheduler sites mirroring `retry_failed_enrichments`.
- WS2 `src/menhir/infrastructure/view_embedder.py` (new) + `services/failure_counter_bridge.py` + `services/instability_counter_bridge.py` + `core/runtime.py`: optional `embed=` gives each counter a cosine `name_embedding` on its retrieval surface (`ViewRepository.retrieval_text`, the exact text stored as the node `name`). `make_view_embedder(settings)` builds a synchronous `openai.OpenAI` embedder from the Graphiti embed provider (base_url/api_key/embed_model), lazily; returns `None` when no OpenAI-compatible provider is configured (counters stay BM25-only) and never raises, so a failed embed degrades surfacing but never drops the write. Threaded as `experience_embed` through `runtime._start_scheduler`. (`quantstate_consolidator` already accepts an injectable embed and has no scheduled call site — nothing to wire there.)
- WS3 `src/menhir/infrastructure/schema.py`: `entity_view_key_idx` / `entity_view_kind_idx` / `entity_view_current_idx` via `_view_index_queries()`, added to the phase-1 bootstrap and `PHASE_ONE_REQUIRED_INDEXES` (existing install reports `schema_not_ready` until they build, then green). No `_SCHEMA_V` bump — indexes only, View nodes already carry the props.
- `tests/`: `test_experience_counters_task.py`, `test_view_counter_embedding.py`. `test_milestone_three_contract.py` aligned to the `ScoredMemory.is_superseded_view` field (pre-existing contract drift from `1c1f673`).

## 2026-06-21 - CANDIDATE review tier (harvester intake door for cth.painscan)

- `src/menhir/domain/models.py`: Added `NodeScope.CANDIDATE` (low-trust human-review tier).
- `src/menhir/infrastructure/candidate_repository.py`: New `CandidateRepository` - direct Cypher write (bypasses Graphiti queue, like TEMPORAL), idempotent MERGE on `(source, candidate_cluster_id)`, `scope='CANDIDATE'`, `user_flagged=false`; `create`/`list`/`fetch` plus `promote_candidate` (-> PERSISTENT) and `reject_candidate` (DETACH DELETE), both guarded on `scope='CANDIDATE'`.
- `src/menhir/infrastructure/memory_graph_adapter.py`: Candidate delegate methods.
- `src/menhir/core/backend_protocol.py`, `core/backend_impl.py`: Candidate ops on the protocol, LocalBackend (off-loop) and HTTP BackendClient; `approve_candidate` runs the service path.
- `src/menhir/api/routes.py`: Exposed candidate ops via the `backend_invoke` whitelist (HTTP intake).
- `src/menhir/mcp/tools/ingest/add_candidate.py`: New `add_candidate` MCP tool (registered in `INGEST_TOOLS`).
- `src/menhir/services/candidate_service.py`: New `CandidateService.approve` (promote + contradiction check, best-effort) / `reject`; wired into `BuildArtifacts`/`build_memory_services`.
- `src/menhir/services/recall_service.py`: Recall now excludes `scope == CANDIDATE` unconditionally (load-bearing staged-review guarantee).
- `src/menhir/explorer/app.py` + `templates/_candidates.html` + `templates/index.html` + `static/explorer.js`: Candidate review surface with approve/reject (explorer's first write endpoints).
- `tests/`: `test_candidate_repository.py`, `test_candidate_service.py`, `test_add_candidate_tool.py`, `test_explorer_candidates.py`, and CANDIDATE-exclusion cases in `test_recall_service.py`.
- `.agent/memory-design.md`: Documented the CANDIDATE review tier and its transitions.

## 2026-05-13 - validate recall presets across backend and MCP context builder

- `src/cth_mcp_memory/domain/recall.py`: Added shared preset parsing helpers and a stable `InvalidQueryPresetError` for unsupported recall/context presets.
- `src/cth_mcp_memory/core/backend_impl.py`: Validates presets through the shared parser in `recall()` and `build_context()`, and translates backend `422` invalid-preset responses back into `InvalidQueryPresetError` for client callers.
- `src/cth_mcp_memory/api/routes.py`: Returns `422 Unprocessable Entity` with the preset error detail instead of leaking invalid preset failures as backend `500`s.
- `src/cth_mcp_memory/mcp/tools/recall/build_context.py`: Corrected the documented preset list and added a friendly invalid-preset message path.
- `tests/test_api_routes.py`: Added regression coverage for invalid preset handling on `/api/recall` and `/api/context`.
- `tests/test_backend_roundtrip.py`: Added regression coverage proving invalid `build_context` presets fail before service execution and that the backend client still reuses its owned HTTP client.

## 2026-05-11 - E2E audit remediation (Steps 1, 2, 3-partial, 4, 6, 7, 8)

- `src/cth_mcp_memory/mcp/formatters.py`: Fixed score breakdown serialization — `_bd()` helper handles both dict and dataclass breakdowns; added `relevance` tier labels (high/medium/low) to `_compact_scored_item` (Steps 1+2)
- `src/cth_mcp_memory/services/scoring_service.py`: Added `MIN_SIMILARITY_THRESHOLD = 0.15` confidence floor and `min_similarity` param on `score_candidates()` (Step 2)
- `src/cth_mcp_memory/services/recall_service.py`: `note` field set when all candidates below floor; added recall latency timing instrumentation with per-phase breakdown logging (Steps 2+3)
- `src/cth_mcp_memory/domain/recall.py`: `RecallResult` gained `note: str | None = None` field (Step 2)
- `src/cth_mcp_memory/mcp/tools/recall/recall_memories.py`: Propagates `note` to payload output (Step 2)
- `src/cth_mcp_memory/infrastructure/memory_queries.py`: `flag_memory` structural guard rejects Entity/Episodic/Session nodes; filtered `fetch_flagged_memories`/`fetch_flagged_memory_bootstrap_version`; added `unflag_structural_nodes()` cleanup (Step 4)
- `src/cth_mcp_memory/infrastructure/memory_graph_adapter.py`: Exposes `unflag_structural_nodes()` (Step 4); exposes `close_stale_todos()` (Step 6); added `CorrelationRepository` import, `self._correlation` init, 4 delegate methods (Step 8)
- `src/cth_mcp_memory/mcp/tools/ingest/flag_memory.py`: Catches `ValueError` from structural node rejection (Step 4)
- `src/cth_mcp_memory/infrastructure/todo_repository.py`: `list_todos()` returns `age_days`+`stale`; `close_stale_todos()` method (Step 6)
- `src/cth_mcp_memory/mcp/tools/ops/list_todos.py`: Stale warning count, per-todo markers, age display (Step 6)
- `src/cth_mcp_memory/mcp/tools/ops/close_stale_todos.py`: New MCP tool for bulk closing stale todos (Step 6)
- `src/cth_mcp_memory/mcp/tools/ops/__init__.py`: Registers `CloseStaleTodosTool` (Step 6)
- `src/cth_mcp_memory/mcp/tools/recall/recall_context_memories.py`: Stale todo warning in bootstrap output (Step 6)
- `src/cth_mcp_memory/core/backend_impl.py`: `close_stale_todos` on RuntimeProvider and BackendClient (Step 6)
- `src/cth_mcp_memory/core/backend_protocol.py`: `close_stale_todos` on BackendProtocol (Step 6)
- `src/cth_mcp_memory/api/routes.py`: Registered `close_stale_todos` in backend method allowlist (Step 6)
- `src/cth_mcp_memory/services/lifecycle_service.py`: `confirm_pending_conflicts` accepts `status` param; 3-way routing in `_check_contradictions_batch` (RELATES_TO edge 0.70–0.85, conflict 0.85–0.95, merge ≥0.95); Python 3.12 `similar` variable fix (Steps 7+8)
- `src/cth_mcp_memory/services/scheduler_tasks.py`: New `review_unresolved_conflicts()` weekly task (Step 7)
- `src/cth_mcp_memory/services/maintenance_scheduler.py`: `review_unresolved_conflicts` job with weekly interval (Step 7)
- `src/cth_mcp_memory/services/scheduler_protocols.py`: `status` param on `confirm_pending_conflicts` protocol methods (Step 7)
- `src/cth_mcp_memory/infrastructure/correlation_queries.py`: NEW — `CorrelationRepository` with `create_related_to_edge`, `merge_entity`, `correlation_exists`, `fetch_entity_merge_metadata` (Step 8)
- `src/cth_mcp_memory/services/correlation_service.py`: NEW — `CorrelationService` with `check_correlation`, `check_correlation_batch`, `_route`; constants `CORRELATION_RELATED_THRESHOLD=0.70`, `CORRELATION_CONFLICT_THRESHOLD=0.85`, `CORRELATION_MERGE_THRESHOLD=0.95` (Step 8)
- `src/cth_mcp_memory/services/enrichment_steps.py`: Correlation check block after structural anchoring (Step 8)
- `scripts/profile_recall.py`: NEW — standalone Neo4j profiling script for metadata fetch, adjacency, touch, edge increment benchmarks (Step 3 partial)
- `tests/test_mcp_formatters.py`: 3 new tests (dict breakdown, none breakdown, relevance tiers) (Steps 1+2)
- `tests/test_scoring_service.py`: 3 new tests (threshold filter, customizable threshold, all-below-empty) (Step 2)
- `tests/test_correlation_service.py`: NEW — 33 tests (routing, single-node, batch, repository, thresholds) (Step 8)
- `tests/test_lifecycle_service.py`: 3 new tests (merge routing, related edge, adjusted conflict threshold) (Step 8)

## 2026-05-01 - add flagged param to add_memory

- `src/cth_mcp_memory/mcp/tools/ingest/add_memory.py`: Added `flagged: bool = False` parameter; output includes `flagged=true` note when set.
- `src/cth_mcp_memory/core/backend_protocol.py`: Added `flagged` to `queue_episode()` and `create_temporal()` protocol signatures.
- `src/cth_mcp_memory/core/backend_impl.py`: Threaded `flagged` through `RuntimeProvider.queue_episode()` and `create_temporal()`.
- `src/cth_mcp_memory/services/ingest_service.py`: Added `flagged` to `queue_episode_for_enrichment()`, passes as `user_flagged` to `create_pending_episode()`.
- `src/cth_mcp_memory/infrastructure/episode_lifecycle.py`: `create_pending_episode()` writes `$user_flagged` via Cypher; `claim_pending_episode()` returns `user_flagged` field.
- `src/cth_mcp_memory/infrastructure/episode_stamping.py`: Changed Episodic stamp from `n.user_flagged = false` to `coalesce(n.user_flagged, false)` to preserve pre-set intent.
- `src/cth_mcp_memory/infrastructure/temporal_repository.py`: `create_temporal()` accepts and writes `user_flagged` directly in CREATE Cypher.
- `src/cth_mcp_memory/infrastructure/memory_graph_adapter.py`: Updated delegations for `create_pending_episode()` and `create_temporal()`.
- `src/cth_mcp_memory/infrastructure/cypher.py`: Added `user_flagged` to `EPISODE_RETRY_FIELDS`.
- `src/cth_mcp_memory/services/enrichment_steps.py`: After stamping, calls `flag_memory()` for each extracted Entity node when `user_flagged=true`. Both normal and reconcile paths.
- `src/cth_mcp_memory/services/scheduler_tasks.py`: Same flag propagation in failed-episode reconciliation path.

## 2026-04-12 - improve memory gateway validation errors

- `src/yawn_memory/mcp/gateway.py`: Improved invalid JSON, non-object payload, missing-key, boolean coercion, and unknown-action errors with concrete `payload_json` examples and help-action hints.
- `src/yawn_memory/mcp/gateway.py`: Added structured JSON gateway help and `help:<action>` support for generated clients that need one action schema at a time.
- `tests/test_mcp_gateway.py`: Updated gateway validation assertions for the more actionable error messages.

## 2026-04-11 - harden embedding compatibility checks

- `src/yawn_memory/infrastructure/embedding_dimensions.py`: added helpers to infer expected embedding dimensions and summarize stored Neo4j embedding dimension health
- `src/yawn_memory/core/runtime_preflight.py`: added startup diagnostics for stored graph embeddings whose dimensions do not match the configured Graphiti embedder
- `src/yawn_memory/infrastructure/graphiti_client.py`: configured known OpenAI-compatible embedding dimensions and added a BM25-only fallback when vector search fails on mixed embedding dimensions
- `scripts/repair_embedding_dimensions.py`: added an operator repair script that snapshots, clears, and rebuilds wrong-dimension graph embeddings
- `src/yawn_memory/core/runtime.py`: avoided starting the internal scheduler when Graphiti is not using the scheduler-managed local endpoint

## 2026-04-11 - polish structural query output

- `src/yawn_memory/mcp/tools/recall/query_structure.py`: exposed `symbols` and `context` formatting and included file descriptions, hot counts, and function-level callers in query output
- `src/yawn_memory/infrastructure/structure_queries.py`: made linked-memory ordering aggregate `last_accessed` safely across structural anchors
- `src/yawn_memory/services/scheduler_tasks.py`: ensured the hook project index writer creates its parent directory before writing
- `.agent/verified-current-findings.md`: removed the resolved hook project index finding
