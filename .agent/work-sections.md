# Menhir Work Sections & Subsections

Status: canonical work-organization bisection, approved 2026-11-25.

This document divides `menhir` into **8 large sections** (`S1`–`S8`) and **30 subsections** (29 active; `S8.1` dissolved 2026-12-14) for planning, issue triage, ownership, and targeted test selection.

- **Alignment with `archolith-atlas`:** `S1`–`S6` and `S8` map 1:1 to the 7 product areas in `../../archolith-atlas` (synced to Menhir `v0.3.15`). `S7` (**Platform, Storage & Release**) splits cross-cutting storage, provider, telemetry, and release/CI work out of `S6` so engineering workstreams have a clear home without creating a competing product taxonomy.
- **How to use it:**
  - Tag new plans, investigations, and workwaves with a primary section (`S1`–`S8`) and subsection (`S1.1`–`S8.3`).
  - Use the listed **Code** and **Test** anchors as the starting point for `workflows/run_and_test.md` targeted verification.
  - Shared-infra changes in `S7` (e.g., `settings.py`, `runtime.py`, `schema.py`, `memory_graph_adapter*`, `pyproject.toml`) escalate to broader/full CI verification.
  - Keep product-capability changes in sync with `../../archolith-atlas` (`npm run check`).
  - **Permanent section audits:** this document owns the parent subsection IDs. Accountable
    review units (`Sx.y.z`), their owned/watched paths and the temporary unassigned baseline
    live in the registry under [`audit/`](audit/README.md) — do not maintain a second
    handwritten file list here. The **Code** anchors below are starting points, not ownership
    assignments; an assignment is never inferred from a filename or an import alone.

---

## Summary Map

| ID | Large Section | Atlas Area | Subsections | Primary Focus |
|---|---|---|---|---|
| **S1** | Ingest & Retain | `ingestAndRetain` | `S1.1`–`S1.9` | Intake, TurnEvidence, scrubbing, async Graphiti extraction, self-binding, decay, pins, erasure |
| **S2** | Typed State & Consolidation | `consolidateState` | `S2.1`–`S2.3` | Scalar perception, Event → Fold → View projections, counting, anchored time, counters |
| **S3** | Retrieve & Decide | `retrieveAndDecide` | `S3.1`–`S3.6` | Dual-lane candidates, scoring/rerank, Oracles, Wardens, context packing, timelines, scalar authority & suppression |
| **S4** | Govern, Curate & Track Work | `governAndCurate` | `S4.1`–`S4.4` | Trust tiers, candidates, promotion, provenance, conflict governance, WorkArtifacts, TODOs, entity merge and split |
| **S5** | Code Graph & Impact | `understandCode` | `S5.1`–`S5.3` | Repo scanning, incremental watcher, blast radius, affected tests, `ANCHORED_TO`, stale advisories |
| **S6** | Interfaces, Auth & Operations | `exposeAndOperate` | `S6.1`–`S6.4` | `menhir serve`, MCP/REST/Hermes, OAuth 2.1, tiers/namespaces, CLI, labs, unattended scheduler/jobs/sagas |
| **S7** | Platform, Storage & Release | *(split from `exposeAndOperate`)* | `S7.1`–`S7.4` | Neo4j/FalkorDBLite, schema/vectors, Graphiti fork & LLM/embed resilience, SQLite telemetry, flags, CI/release |
| **S8** | Research Frontier & Retired | `researchAndRetired` | `S8.2`–`S8.3` | Speculative/parked research, `#399` retired experiments (`S8.1` dissolved into owning sections) |

---

## S1. Ingest & Retain (`atlas: ingestAndRetain`)

Owns how raw episodes, documents, and user prompts enter Menhir, pass secret scrubbing and async extraction, bind canonical self identity, and age, stay pinned, or erase cleanly.

The [S1 migration map](audit/S1-REVIEW.md) links retired audit IDs to their successors. Each file has one owner.

### S1.1 Write intake, scrubbing and preferences (`intakeSurface`)

- [S1.1.3](audit/units/S1.1.3.json) Secret scrubbing, scanning and blocking
- [S1.1.7](audit/units/S1.1.7.json) Scoped preferences
- [S1.1.8](audit/units/S1.1.8.json) HTTP, CLI and MCP entry points
- [S1.1.9](audit/units/S1.1.9.json) Admission, validation and limits
- [S1.1.10](audit/units/S1.1.10.json) Queue, pending writes and temporal storage
- See [ingest tasks](tasks-ingest.md).

### S1.2 Extraction policy, identity and publication (`enrichmentEngine`)

- [S1.2.3](audit/units/S1.2.3.json) Failure classification, retry and budgets
- [S1.2.5](audit/units/S1.2.5.json) Edge invalidation guard
- [S1.2.6](audit/units/S1.2.6.json) Canonical self binding
- [S1.2.7](audit/units/S1.2.7.json) Protocol-2 publish fence
- [S1.2.8](audit/units/S1.2.8.json) Identity match scoring and mention surfaces
- [S1.2.9](audit/units/S1.2.9.json) Policy, clients and endpoints
- [S1.2.10](audit/units/S1.2.10.json) Prompts, payload and repair
- See [self identity](adr/0010-deterministic-canonical-self-identity.md) and [migration](workflows/canonical-self-migration-runbook.md).

### S1.3 Erasure recovery, status and history (`retentionAndErasure`)

- [S1.3.6](audit/units/S1.3.6.json) Erase retry, re-send and damaged requests
- [S1.3.7](audit/units/S1.3.7.json) Refusing writes of erased text and retry keys
- [S1.3.8](audit/units/S1.3.8.json) Erase attempts, checked deletes and namespace member list
- [S1.3.9](audit/units/S1.3.9.json) Erase result record and erase status
- [S1.3.11](audit/units/S1.3.11.json) Failure text
- [S1.3.12](audit/units/S1.3.12.json) History and undo

### S1.4 Turn capture and evidence

- [S1.4.1](audit/units/S1.4.1.json) Capture, role and evidence
- [S1.4.2](audit/units/S1.4.2.json) Graph writes and repositories
- See [turn capture](adr/0001-conversation-turn-capture-surface.md) and [producers](../docs/turn-evidence-producers.md).

### S1.5 Project sync and snapshot processing

- [S1.5.1](audit/units/S1.5.1.json) Selection and bundling
- [S1.5.2](audit/units/S1.5.2.json) Records and protocol
- [S1.5.3](audit/units/S1.5.3.json) CLI and transfer
- [S1.5.4](audit/units/S1.5.4.json) Mode, staging and envelope
- [S1.5.5](audit/units/S1.5.5.json) Receipt and storage
- [S1.5.6](audit/units/S1.5.6.json) Extraction and leases
- [S1.5.7](audit/units/S1.5.7.json) Promotion, shadow and views
- Includes the opt-in `menhir sync` pipeline from S8.1. See `plans/menhir-mcp-snapshot-ingest-2026-09-16.md` and `plans/menhir-snapshot-p3-extraction-design-2026-09-17.md`.

### S1.6 Enrichment queue and pipeline

- [S1.6.1](audit/units/S1.6.1.json) Queue and worker
- [S1.6.2](audit/units/S1.6.2.json) Claims and lifecycle
- [S1.6.3](audit/units/S1.6.3.json) Maintenance and pending state
- [S1.6.4](audit/units/S1.6.4.json) Receipts and skip status
- [S1.6.5](audit/units/S1.6.5.json) Operator tools and output
- [S1.6.6](audit/units/S1.6.6.json) Publication and receipts
- [S1.6.7](audit/units/S1.6.7.json) Context and extraction
- [S1.6.8](audit/units/S1.6.8.json) Failure, finalization and repair
- See [enrichment stalls](workflows/troubleshoot_enrichment_stalls.md).

### S1.7 Lifecycle and retention

- [S1.7.1](audit/units/S1.7.1.json) Decay rules and queries
- [S1.7.2](audit/units/S1.7.2.json) Actions, lifecycle and archive
- [S1.7.3](audit/units/S1.7.3.json) Scope, visibility and policy
- [S1.7.4](audit/units/S1.7.4.json) Actions and storage
- See [memory policy](memory-policy.md) and [your data](../docs/your-data.md).

### S1.8 Erasure execution

- [S1.8.1](audit/units/S1.8.1.json) Requests and dispatch
- [S1.8.2](audit/units/S1.8.2.json) Claims, twins, locks and receipts
- [S1.8.3](audit/units/S1.8.3.json) Evidence purge
- [S1.8.4](audit/units/S1.8.4.json) Erasure queries
- [S1.8.5](audit/units/S1.8.5.json) Rebuild, cleanup and compensation
- [S1.8.6](audit/units/S1.8.6.json) Coordinator

### S1.9 Erasure fences and derived memory

- [S1.9.1](audit/units/S1.9.1.json) Read veto and fence
- [S1.9.2](audit/units/S1.9.2.json) Text and subjects
- [S1.9.3](audit/units/S1.9.3.json) Fence registry and release
- [S1.9.4](audit/units/S1.9.4.json) Provenance and reads
- [S1.9.5](audit/units/S1.9.5.json) Reconstruction

---

## S2. Typed State & Consolidation (`atlas: consolidateState`)

Owns turning grounded statements into auditable, rebuildable typed state via the Event → Fold → View boundary, plus counting, anchored time, and operational counters.

### S2.1 Typed Scalar Perception & Grounding (`scalarPerception`)
- **Scope:** K-sample span-grounded scalar perception, per-kind source-grounding guards (`#411`), approximate/hedged scalar abstention.
- **Code:** `src/menhir/services/typed_scalar_perception.py`, `src/menhir/services/typed_scalar_rules*.py`, `src/menhir/services/perception.py`, `src/menhir/domain/truth/assertion_spans.py`
- **Tests:** `tests/test_typed_scalar_perception.py`, `tests/test_scalar_source_grounding_411.py`, `tests/test_scalar_hedged_abstention.py`
- **Docs / Plans:** `../docs/personal-memory-readiness.md`, `plans/menhir-compositional-scalar-identity-2026-08-05.md`, `plans/menhir-deterministic-first-event-scalar-2026-07-30.md`

### S2.2 Deterministic Fold & Projections (`foldAndViews`)
- **Scope:** Immutable `TypedAssertion` store, deterministic fold algebra, `ScalarStateView` & `ScalarHistoryView` rebuild/repair, counting consolidation, View-evidence lifecycle.
- **Code:** `src/menhir/domain/typed_assertion.py`, `src/menhir/domain/fold_algebra.py`, `src/menhir/infrastructure/typed_assertion_repository.py`, `src/menhir/infrastructure/view_repository.py`, `src/menhir/services/scalar_state_service*.py`, `src/menhir/services/scalar_consolidation.py`, `src/menhir/services/counting_consolidation*.py`, `src/menhir/domain/count_decide.py`
- **Tests:** `tests/test_typed_assertion_repository.py`, `tests/test_scalar_state_view.py`, `tests/test_counting_consolidation.py`
- **Docs / Plans:** `adr/0003-event-fold-view-projection-boundary.md`, `reference/fold-algebra.md`, `workflows/scalar_state_measurement.md`, `plans/menhir-projection-realization-coverage-implementation.md`, `plans/menhir-view-evidence-lifecycle-2026-08-28.md`, `plans/menhir-scalar-counting-plan-2026-10-15.md`

### S2.3 Anchored Time & Experience Counters (`temporalAndCounters`)
- **Scope:** Anchored-time resolution & attachment, experience/failure counters, retrieval entropy probes (`view_entropy`).
- **Opt-in slice (from `S8.1`):** graph verifier sync: `src/menhir/services/verifier_sync.py`, `tests/test_verifier_sync.py` (unit `S2.3.1`, formerly `S8.1.1`).
- **Code:** `src/menhir/infrastructure/anchored_time*.py`, `src/menhir/infrastructure/quantstate_repository.py`, `src/menhir/services/failure_counter_bridge.py`, `src/menhir/services/view_entropy.py`
- **Tests:** `tests/test_anchored_time_attach.py`, `tests/test_experience_counters_task.py`, `tests/test_view_entropy.py`
- **Docs / Plans:** `memory-aggregation-under-uncertainty.md`

---

## S3. Retrieve & Decide (`atlas: retrieveAndDecide`)

Owns candidate generation, relevance scoring, local reranking, read-only Oracles, assertion-boundary Wardens, authority presentation, context packing, and historical/timeline navigation.

### S3.1 Dual-Lane Candidate Generation (`candidateGeneration`)
- **Scope:** Entity hybrid search (BM25 + vector), `file_context` structural neighbor injection, raw source-memory episode lane and observation dedup.
- **Opt-in slice (from `S8.1`):** facet candidate shadow: `src/menhir/domain/facets.py`.
- **Code:** `src/menhir/services/hybrid_retrieval.py`, `src/menhir/services/recall_pipeline.py`, `src/menhir/domain/structural_expansion.py`, `src/menhir/domain/source_memory_spread.py`
- **Tests:** `tests/test_source_memory_lane.py`, `tests/test_structural_anchoring.py`
- **Docs / Plans:** `retrieval-profiles.md`, `reference/menhir-recall-experiment-record.md`

### S3.2 Blended Scoring & Cross-Encoder Rerank (`scoringAndRerank`)
- **Scope:** Preset-weighted relevance scoring (`similarity`, `adjacency`, `recency`, `prominence`, `conflict`), stale-lead handling, digest-pinned local ONNX cross-encoder reranking.
- **Code:** `src/menhir/services/scoring_service.py`, `src/menhir/domain/stale_lead.py`, `src/menhir/services/cross_encoder_rerank.py`
- **Tests:** `tests/test_scoring_service.py`, `tests/test_recall_cross_encoder_rerank.py`
- **Docs / Plans:** `memory-ingest-queries.md`, `domain/retrieval_trace_models.py`

### S3.3 Read-Only Oracles & Combiner (`oracles`)
- **Scope:** The 6 read-only Oracles (`semantic`, `structure`, `scope`, `temporal`, `evidence`, `intent`) and `LogSpaceOracleCombiner`.
- **Code:** `src/menhir/services/retrieval_oracles.py`, `src/menhir/services/oracle_executor.py`, `src/menhir/domain/oracle_combiner.py`, `src/menhir/domain/query_intent.py`, `src/menhir/domain/temporal.py`, `src/menhir/domain/self_reinforcement.py`
- **Tests:** `tests/test_retrieval_oracles.py`, `tests/test_intent_oracle.py`, `tests/test_oracle_combiner.py`

### S3.4 Assertion-Boundary Warden Chain (`wardens`)
- **Scope:** `ExhaustionWarden`, `ScopeWarden`, `OracleAdmissionWarden`, `ContradictionWarden`, and `WardenChain` safety verdicts/traces.
- **Opt-in slice (from `S8.1`):** assertion pipeline: `src/menhir/services/assertion_pipeline.py`.
- **Code:** `src/menhir/domain/warden.py`, `src/menhir/domain/exhaustion.py`, `src/menhir/domain/scope.py`
- **Tests:** `tests/domain/test_warden.py`, `tests/test_warden_safety_matrix.py`, `tests/test_warden_execution_status.py`

### S3.5 Context Packing & Time Navigation (`contextAndNavigation`)
- **Scope:** Startup bootstrap (`read_flagged_memories`, `recall_context_memories`), token-budgeted `build_context`, `recall_history`, and `recall_timeline`. Scalar authority moved to `S3.6` (2026-12-14).
- **Opt-in slice (from `S8.1`):** deferred Beacon memory provider (`#120`): `src/menhir/services/beacon_*.py`, `tests/test_beacon_generation.py`.
- **Code:** `src/menhir/services/recall_service.py`, `src/menhir/services/context_builder.py`, `src/menhir/services/timeline_service.py`, `src/menhir/mcp/recall_query_log.py`
- **Tests:** `tests/test_context_builder.py`, `tests/test_recall_timeline.py`

### S3.6 Scalar Authority & Suppression (`contextAndNavigation`)
- **Scope:** `ScalarAuthorityLayer` presentation & contributor expansion, the scalar view authority decision, current-state intent classification for authority, and suppression of stale facts in recall. Shares its notion of "in effect now" with the `S2.2` fold; checked end to end by `E02`.
- **Code:** `src/menhir/domain/scalar_view_authority.py`, `src/menhir/domain/scalar_view_suppression.py`, `src/menhir/infrastructure/typed_assertion_write_repository.py` (suppression provenance read)
- **Tests:** `tests/test_scalar_view_authority.py`, `tests/test_scalar_view_suppression.py`, `tests/test_scalar_view_suppression_provenance_live.py`

---

## S4. Govern, Curate & Track Work (`atlas: governAndCurate`)

Owns trust separation, provenance inspection, contradiction governance, engineering `WorkArtifact` lifecycles, graph-linked TODOs, and which entities are one person or two.

### S4.1 Trust Tiers, Staging & Provenance (`authorityAndProvenance`)
- **Scope:** `CANDIDATE` staging/review, `PROMOTED` ground-truth authority, `domain/truth/` vocabulary SSOT, `get_provenance` expansion.
- **Opt-in slice (from `S8.1`):** belief domain substrate: `src/menhir/domain/belief.py`.
- **Code:** `src/menhir/domain/truth/`, `src/menhir/services/candidate_service.py`, `src/menhir/infrastructure/candidate_repository.py`, `src/menhir/mcp/tools/ingest/promote_memory.py`, `src/menhir/mcp/tools/ops/get_provenance.py`
- **Tests:** `tests/test_candidate_review_431.py`, `tests/test_promote_memory.py`, `tests/test_recall_provenance.py`
- **Docs / Plans:** `memory-governance.md`, `artifacts-provenance-governance-status.md`, `adr/0009-source-bound-admission-authority.md`

### S4.2 Contradiction Scan, Review & Resolution (`conflictGovernance`)
- **Scope:** Similarity-based conflict scanning, LLM contradiction confirmation, conflict resolution (`keep_both`, `replace`, `discard_new`), operator `review_inbox` and warning acknowledgement.
- **Code:** `src/menhir/services/lifecycle_conflicts.py`, `src/menhir/mcp/tools/conflict/`, `src/menhir/mcp/tools/ops/review_inbox.py`
- **Tests:** `tests/test_conflict_detection_signal.py`, `tests/test_conflict_tools.py`, `tests/test_review_inbox_tool.py`
- **Docs / Plans:** `conflict-resolution-history-proposal.md`, `plans/menhir-conflict-similarity-floor-plan-2026-11-05.md`, `plans/menhir-conflict-suggestion-remediation-2026-08-09.md`

### S4.3 Engineering WorkArtifacts & Graph TODOs (`workArtifactsAndTodos`)
- **Scope:** `WorkArtifact` lifecycle state machine, typed links/supersession, corpus reconciliation & relocation, direct Neo4j `:Todo` nodes and repository-relative locations.
- **Opt-in slice (from `S8.1`):** L4 knowledge artifacts: `src/menhir/domain/artifacts.py`, `src/menhir/services/artifact_service.py`, `tests/test_l4_artifact_loop_integration.py`.
- **Code:** `src/menhir/domain/work_artifact.py`, `src/menhir/infrastructure/work_artifact_repository.py`, `src/menhir/services/artifact_reconciliation_service.py`, `src/menhir/infrastructure/todo_repository.py`, `src/menhir/domain/todo_location.py`
- **Tests:** `tests/test_work_artifact.py`, `tests/test_artifact_reconciliation.py`, `tests/test_todo.py`
- **Docs / Plans:** `workflows/artifact_authoring.md`, `adr/0008-separate-identity-embodiment-and-locator.md`, `plans/menhir-work-artifact-reconciliation-2026-08-11.md`

### S4.4 Entity Identity: Merge & Split (`conflictGovernance`)
- **Scope:** Merging two entities into one, undoing a merge, splitting one entity into two and undoing that, merge eligibility and vetoes, keep-separate and approval decisions, merge proposals and split suggestions, and the operator tools that answer them. Added 2026-12-25 for the merge files that `S6.4.8` held temporarily and `S7.1.5` held with the graph backend port.
- **Boundaries:** `S1.2` scores whether a mention matches an entity, `S4.2` finds near-duplicates by similarity, `S2.3` moves the scalar state a merge or split carries, and `S6.4` owns the saga framework these operations run on.
- **Code:** `src/menhir/services/merge_coordinator.py`, `src/menhir/services/unmerge_coordinator.py`, `src/menhir/services/split_coordinator.py`, `src/menhir/services/merge_proposal_service.py`, `src/menhir/infrastructure/correlation_queries*.py`, `src/menhir/mcp/tools/ingest/review_merge.py`, `src/menhir/mcp/tools/ingest/review_split.py`
- **Tests:** `tests/test_merge_eligibility.py`, `tests/test_unmerge_precondition.py`, `tests/test_split_coordinator.py`, `tests/test_merge_proposal_listing.py`
- **Docs / Plans:** `adr/0006-recoverable-sagas-for-cross-store-mutations.md`

---

## S5. Code Graph & Impact (`atlas: understandCode`)

Owns the deterministic structural code graph in Neo4j and its bridge to semantic memory.

### S5.1 Deterministic Scanner & Watcher (`projectScanner`)
- **Scope:** `ingest_project` repository scanning (files, AST symbols, imports, calls, endpoints, tests, deps), 30-minute incremental mtime watcher, project identity binding & write fence.
- **Code:** `src/menhir/services/project_ingest.py`, `src/menhir/infrastructure/project_scanner*.py`, `src/menhir/services/project_identity_service.py`, `src/menhir/infrastructure/structure_write_fence.py`
- **Tests:** `tests/test_project_ingest_service.py`, `tests/test_structure_watcher.py`

### S5.2 Structure Queries & Coverage-Aware Impact (`impactAnalysis`)
- **Scope:** All 13 `query_structure` modes (`projects`, `overview`, `files`, `imports`, `tests`, `endpoints`, `dependencies`, `cross_refs`, `blast_radius`, `affected_tests`, `symbols`, `context`, `documents`) and index-coverage caveats.
- **Code:** `src/menhir/infrastructure/structure_queries*.py`, `src/menhir/mcp/tools/recall/query_structure.py`
- **Tests:** `tests/test_structure_queries.py`, `tests/test_query_structure_tool.py`

### S5.3 Code Anchors & Staleness (`codeMemoryBridge`)
- **Scope:** Path normalization & `ANCHORED_TO` linking from narratives/diffs, optional file-event hooks (`POST /api/tool-events`), advisory stale-anchor labeling & verification.
- **Opt-in slice (from `S8.1`):** git staleness substrate: `src/menhir/domain/git_staleness.py`.
- **Code:** `src/menhir/infrastructure/structural_anchoring.py`, `src/menhir/services/stale_labeling.py`, `src/menhir/infrastructure/tool_event_repository.py`
- **Tests:** `tests/test_diff_attachment.py`, `tests/test_hook_center_tool_events.py`
- **Docs / Plans:** `../docs/hook-center-tool-events.md`

---

## S6. Interfaces, Auth & Operations (`atlas: exposeAndOperate`)

Owns the single-owner runtime process, all agent/human access surfaces, authentication/tenancy boundaries, CLI, labs, and background scheduling/sagas.

### S6.1 Single-Owner Runtime, MCP & REST (`runtimeAndSurfaces`)
- **Scope:** `menhir serve` canonical runtime owner, `RuntimeProvider` / `BackendClient` protocol seam, Streamable HTTP (`/mcp-http`) and stdio MCP bridge, 9 MCP resources, 68 profiled tools, public REST API, Hermes adapter.
- **Code:** `src/menhir/core/runtime*.py`, `src/menhir/core/backend_*.py`, `src/menhir/mcp/server.py`, `src/menhir/mcp/contracts*.py`, `src/menhir/mcp/tool_profiles.py`, `src/menhir/mcp/resources.py`, `src/menhir/api/routes*.py`, `src/menhir/api/mcp_remote.py`, `integrations/hermes/menhir/`
- **Tests:** `tests/test_mcp_server.py`, `tests/test_tool_profiles.py`, `tests/test_hermes_memory_provider.py`
- **Docs / Plans:** `endpoints.md`, `tasks-mcp.md`, `workflows/backend-first-mcp.md`, `adr/0004-single-runtime-owner-and-backend-first-access.md`
- **Ownership rule (P5, 2026-12-14):** an MCP tool module is owned by the unit of the operation it exposes; S6.1 owns registration, profiles, contracts, resources and transports, and watches tool modules.

### S6.2 OAuth 2.1, Credential Tiers & Namespace Silos (`authAndIsolation`)
- **Scope:** Embedded OAuth 2.1 AS (PKCE S256, CIMD/DCR, rotating refresh tokens), client-policy & bearer tiers, fail-closed allowlists, core-enforced namespace isolation & teardown.
- **Code:** `src/menhir/api/oauth*.py`, `src/menhir/api/client_policy.py`, `src/menhir/api/auth*.py`, `src/menhir/config/oauth.py`, `src/menhir/config/auth_mode.py`, `src/menhir/core/tenancy.py`, `src/menhir/domain/namespace.py`
- **Tests:** `tests/test_oauth_authorize.py`, `tests/test_client_policy_v3.py`, `tests/test_namespace_isolation.py`
- **Docs / Plans:** `../docs/security-posture.md`, `../docs/runbooks/oauth-remote-mcp-checklist.md`, `adr/0005-core-enforced-namespace-isolation.md`, `plans/menhir-namespace-contract-2026-08-09.md`

### S6.3 CLI & Labs (`opsCliAndExplorer`)
- **Scope:** Operator-driven surfaces: `menhir` CLI onboarding/ops commands (`up`, `setup`, `check`, `diagnostics`, `serve-watch`, `console`, `saga`, etc.) and the extraction and shadow-judge lab code that scripts import. The web explorer was removed 2026-12-27. Unattended scheduling and saga recovery moved to `S6.4` (2026-12-14).
- **Code:** `src/menhir/cli/`, `src/menhir/explorer/`
- **Tests:** `tests/test_cli_up.py`, `tests/explorer/test_extraction_lab.py`, `tests/test_explorer_removed.py`
- **Docs / Plans:** `workflows/operations_runbook.md`, `workflows/logging-and-troubleshooting.md`

### S6.4 Unattended Execution & Recovery (`opsCliAndExplorer`)
- **Scope:** Everything that runs with no operator present: runtime scheduler start, the SQLite-leased maintenance scheduler run loop and job factories, scheduler leases, background job tasks, and the recoverable cross-store saga journal and reconciliation. Background-job units watch this subsection's dispatch sites.
- **Code:** `src/menhir/core/runtime_scheduler.py`, `src/menhir/services/maintenance_scheduler*.py`, `src/menhir/services/scheduler_lease.py`, `src/menhir/services/scheduler_tasks*.py`, `src/menhir/services/saga_reconcile_dispatcher.py`
- **Docs / Plans:** `adr/0006-recoverable-sagas-for-cross-store-mutations.md`, `plans/menhir-427-saga-journal-truth-plan-2026-11-12.md`
- **Ownership rule (P5, 2026-12-14):** S6.4 owns the generic saga framework (journal, preflight, dispatcher and routing); a saga's domain-specific write and reconcile modules belong to the unit whose data they write, and S6.4 watches them. The merge, merge-undo and split sagas belong to `S4.4`.

---

## S7. Platform, Storage & Release *(engineering split from `exposeAndOperate`)*

Owns shared infrastructure, storage engines, external-provider boundaries, configuration/flags, and CI/release mechanics. Changes here typically have wide blast radius and trigger escalated verification.

### S7.1 Graph Storage, Schema & Vector Indexes
- **Scope:** Neo4j driver/repository, `MemoryGraphAdapter` composition facade, schema/constraint bootstrap, Neo4j vector indexes (`#574`), and the `#109` FalkorDBLite backend seam.
- **Ownership rule (section audits):** S7.1 owns the storage *seam*: driver and connection, schema and constraints, the composition facades, Cypher dialect, factories and the `falkor_backend/` / `neo4j_backend/` `__init__` facades. A backend module whose queries implement one responsibility (e.g. `_consolidation_cypher_*`, `_turn_evidence_cypher_*`, the verifier repository) is owned by that responsibility's unit, with the other backend's counterpart owned or watched by the same unit. Modules that mix responsibilities are owned within S7.1 by S7.1.9 (composed backend mixins), S7.1.10 (Falkor multi-repository modules) or S7.1.7 (MemoryGraphAdapter mixins), and each consumer watches them; core graph types and package facades are in S7.1.11.
- **Code:** `src/menhir/infrastructure/neo4j.py`, `src/menhir/infrastructure/memory_graph_adapter*.py`, `src/menhir/infrastructure/schema*.py`, `src/menhir/infrastructure/vector_indexes.py`, `src/menhir/infrastructure/graphiti_vector_search.py`, `src/menhir/core/bootstrap.py`
- **Tests:** `tests/test_vector_indexes_574.py` (plus online Neo4j CI lane)
- **Docs / Plans:** `data_models.md`, `plans/menhir-574-vector-indexes-2026-11-09.md`, root `../../../../.agent/plans/menhir-falkordblite-roadmap.md`

### S7.2 Model Providers, Graphiti Fork & Resilience
- **Scope:** `archolith-graphiti-core` pin & extension hooks, LLM/embedding provider adapters (`openai`, `openai_compat`, `anthropic` scaffold), `EmbeddingCache`, `CircuitBreaker`, DNS/request guards, rolling LLM budgets.
- **Code:** `src/menhir/infrastructure/graphiti_client*.py`, `src/menhir/infrastructure/graphiti_llm_adapter.py`, `src/menhir/infrastructure/graphiti_resolution_policy.py`, `src/menhir/infrastructure/llm.py`, `src/menhir/infrastructure/sync_llm.py`, `src/menhir/infrastructure/embedding_cache.py`, `src/menhir/infrastructure/circuit_breaker.py`
- **Tests:** Provider/adapter unit tests + `smoke_test.py`
- **Docs / Plans:** `architecture.md` (`runtime.providers`)

### S7.3 SQLite Telemetry & Configuration / Feature Flags
- **Scope:** SQLite telemetry sidecar (events, failures, lifecycle stats, recall receipts/diagnostics, erasure purge), immutable `MemorySettings` snapshot, and the `feature_flags.py` SSOT registry.
- **Code:** `src/menhir/infrastructure/telemetry/`, `src/menhir/config/settings*.py`, `src/menhir/config/feature_flags.py`, `src/menhir/config/authority_gates.py`
- **Tests:** `tests/test_feature_flag_registry.py`
- **Docs / Plans:** `default-off-features.md`, `plans/menhir-feature-flag-registry.md`

### S7.4 CI, Packaging, Release & Benchmark Alignment
- **Scope:** GitHub Actions CI & PyPI publishing, wheelhouse/Docker release builds, local compose stacks, scripts index, and boundary contracts with `archolith-bench` and private `Archolith/menhir-deploy`.
- **Code:** `.github/workflows/`, `deploy/`, `pyproject.toml`, `docker-compose*.yml`, `scripts/`
- **Tests:** `.github/workflows/tests.yml`, `deploy/lib/verify_wheelhouse.py`, `deploy/release_pipeline.py`
- **Docs / Plans:** `workflows/run_and_test.md`, `scripts-index.md`, `../deploy/README.md`, `../docs/evaluation.md`

---

## S8. Research Frontier & Retired (`atlas: researchAndRetired`)

Keeps non-default, unwired, speculative, and bench-retired work explicitly separated from shipped defaults.

### S8.1 Dissolved (2026-12-14): opt-in slices moved to the sections they serve
- **Why:** grouping by maturity hid each slice's consumers (P3 pilot S8.1.1). Opt-in or unwired status is now recorded per symbol by audit `A01` (LIVE / OPT_IN / UNWIRED), not by section. The ID `S8.1` is kept so it is never reused.
- **Moves:** verifier sync -> `S2.3`; facets -> `S3.1`; assertion pipeline -> `S3.4`; Beacon provider -> `S3.5`; belief substrate -> `S4.1`; L4 knowledge artifacts -> `S4.3`; snapshot sync pipeline (`menhir sync`) -> `S1.5`; git staleness -> `S5.3`. Diagnostic/audit shadows go with the feature they shadow.

### S8.2 Speculative & Parked Research
- **Scope:** Forward designs with no live runtime implementation: L3 semantic overlay, ColdStartBrief & task Oracles, Oracle scheduler/amplification, Intent State View (`Law 3`), cognitive replay, sealed recall & signed admission, adaptive activation topology.
- **Docs / Plans:** `../docs/research/README.md`, `../docs/roadmap/README.md`, `plans/menhir-research-execution-ladder.md`, `plans/menhir-intent-state-view-2026-08-08.md`, `plans/backlog/README.md`

### S8.3 Bench-Tested & Retired Ledger
- **Scope:** Experiments removed from `main` in Oct 2026 (`#399`) after neutral/negative benchmark verdicts (belief/evidence gates, entity-search/pool/diversity flags, event-history lane, scalar shadow/brief experiments).
- **Code / Evidence:** `src/menhir/config/feature_flags.py` (`RETIRED`), `archive/removed-features-2026-10-27.md`, `reference/menhir-recall-experiment-record.md`
