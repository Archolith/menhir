# Architecture Reference

Do not preload this entire file by default. Start with `README.md` and `concept-ids.md`, then open only the
runtime section you need.

This file is the architectural source of truth. Keep operator runbooks, launcher procedures, and troubleshooting steps in `workflows/` docs rather than duplicating them here.

## Quick Index

- Need startup / boot order: read `runtime.overview`, `runtime.shape`, and `runtime.dependencies`
- Need scheduler behavior: read `runtime.ops`, `runtime.dependencies`, and `runtime.roadmap`
- Need provider wiring: read `runtime.providers`
- Need queue / telemetry behavior: read `runtime.ops` and `runtime.storage`
- Need write-time memory projections: read `runtime.projections` and `data_models.md`
- Need package ownership: read `runtime.packages`
- Need who "the user" is / self-entity identity: read `runtime.canonical_self` and `workflows/canonical-self-migration-runbook.md`
- Need operator commands / readiness checks / logs: use `workflows/operations_runbook.md` and `workflows/logging-and-troubleshooting.md`

## Overview

Concept id: `runtime.overview`

`menhir` is a Python service for long-term memory graph research and policy experiments for agent context.

It targets a remote Neo4j (via systemd) + Graphiti stack and is designed to evolve into an MCP-backed
recall/ingest service with the following core loop:

1. Ingest episode text into the graph via Graphiti.
2. Stamp policy metadata (scope, session, source) onto created/touched graph records.
3. Query for similar nodes and build graph-context ranked results.
4. Run lifecycle decay jobs to compress/prune stale memories.

### Event → Fold → Projection

Concept id: `runtime.projections`

Decision record: [ADR 0003](adr/0003-event-fold-view-projection-boundary.md).

The [ADR 0011 ingest planner](tasks-ingest.md#plan-a-versioned-ingest-migration-adr-0011)
classifies snapshot work from local manifests before any migration. The CLI reads manifests and
the domain planner evaluates coverage and compatibility without constructing the memory runtime.
The receipt exporter reads only aggregate queue counts from an explicitly chosen snapshot database.

The durable write-side boundary is:

```text
immutable, provenance-bearing evidence/events
  -> deterministic fold or reconciliation
  -> disposable, query-sufficient projection/View
  -> recall or a separate authority lane
```

An LLM may perceive typed assertions/events from language at the first boundary; it does not perform
the arithmetic, ordering, latest/predecessor selection, or supersession inside the fold. Raw evidence
and durable assertion/event logs remain the source of truth. Views and scalar/event projections are
additive, rebuildable products, never replacements for their contributors.

The local, not-yet-deployed lifecycle implementation gives current FACT Views a live-provenance
contract: every UUID in `episode_uuids` must resolve to an
`:Episodic` or `:TurnEvidence` node, and the evidence-to-View `MENTIONS` relationship is the automatic
retention authority. Ordinary memory decay does not manage derived Views. Authorized evidence
erasure instead retires dependent current Views, scrubs the erased UUID from retained history, and
resets fold cursors in the same graph transaction; generic recall fails closed on any orphaned View.
Activation remains blocked on schema/backfill coordination plus runtime publication-recovery,
tombstone-key, and generic-repair-dispatch services.

The original July frame described “one View node shape plus N folds.” Current code keeps the useful
invariant—new capabilities should reuse the event-log/projection boundary and shared write/query
infrastructure—but does not require every projection to share one physical Neo4j label or one value
slot. Scalar state/history, event timelines, metrics, and compatibility counters have kind-specific
contracts documented in `data_models.md`.

Batch and incremental execution are two evaluation modes of the same fold laws, not separate pure
and stateful operation families. Event-time ordering, replay/dedup, and anchor+delta reconciliation
are specified in `reference/fold-algebra.md`; precision and abstention policy are specified in
`memory-aggregation-under-uncertainty.md`.

## Technology Stack

Concept id: `runtime.stack`

- Python 3.12+
- Neo4j 2026.11 or newer (remote systemd service via bolt)
- Issue #109's standalone `scripts/falkordblite_compatibility.py` probes temporary local storage
  without changing runtime wiring. See [compatibility results](reference/menhir-falkordblite-compatibility.md):
  basic persistence/search work, but the current Falkor driver does not preserve callback rollback.
  Its `falkordblite_projection_proof.py` helper tests real lifecycle commits and a guarded
  single-query definition-publication candidate; it is isolated experiment code, not runtime wiring.
  Its document candidate reuses the actual writer's payload/MERGE with atomic identity validation
  and real admission/release. A full-project compound candidate also reuses the actual writer,
  validates mtime inputs and asserts completion via a native UDF under a UTC structural-clock
  profile. Production project integration/scale and complete transaction qualification remain open.
  The prepared-materialization and prepared-proof helpers test a bounded numeric payload/certificate
  contract with snapshot and time fences. A source-bound variant now guards real provenance/evidence
  snapshots atomically but still writes synthetic Views. Real View history works only in a
  string-temporal diagnostic. A separate bounded candidate now combines the actual create/supersede
  and scalar provenance writes with real work/receipt labels in one guarded Falkor query, including
  late rollback and replay/race checks. It still requires string temporals and refuses same-value
  refresh/retirement; complete history/certification integration remains unqualified on Falkor.
  The real scalar materializer now hashes the resolved evidence anchors used by the View writer.
  Its Neo4j lifecycle commit must supply a whole-transaction timeout no greater than the View's
  statement budget; explicit transactions cannot install per-statement deadlines after BEGIN.
  Live Neo4j tests cover history/refresh/retirement and rollback after certification rejection.
  The 2026-11-05 architecture review stops further standalone proof expansion by default: resolve
  production time/result semantics, then wire one unreleased Linux path through the existing
  repository and Graphiti construction seams with one managed Lite runtime. Correctness gates
  block supported/default enablement, not internal integration. The T5 materializer has no runtime
  constructor in this checkout; qualify the active legacy scalar path before expanding that cutover.
  The internal `FalkorLiteRepository` now owns one file/server and supplies Graphiti's client on
  the same socket/graph through `build_memory_services(graph_repository=...)`. It is opt-in:
  `menhir setup --backend falkor` or `MENHIR_GRAPH_BACKEND=falkor` selects it, and Neo4j remains
  the default. The TEMPORAL owner has native create/read/complete variants;
  core phase-one schema/readiness now uses native operational index/constraint metadata and shared
  data-default backfills. Failed validation or incomplete backfills refuse writer startup; redundant
  bootstrap is skipped when those requirements remain complete. A controlled-model queued ingestion,
  enrichment and recall slice now runs on that shared graph, including source/provenance reads.
  Graphiti group clones retain the owned physical graph; logical tenancy remains property-scoped.
  Episode lease/retry clocks and claim hydration have explicit native mappings. Feature activation,
  correlation merge/veto queries, scalar transitions and remaining query owners are still open.
  Both Redis clients have explicit zero transport retries.
  Indexed-binding refresh now fuses the shared identity/scan guard and existing conditional update
  in one native command, retaining admission/release and Neo4j callback behavior. Document publication
  likewise combines that guard with the shared entity MERGE/payload in one native command. Project
  publication prepares only the existing project writer, revalidates its mtime inputs and composes
  its writes into one guarded command with exact-one completion and actual edge counts. Literal
  parameters are namespaced; edge clocks have explicit native variants. Remaining scalar, erasure,
  recovery and query parity are open. Active scalar activation/readiness, View lifecycle and
  typed-assertion/fold paths have native clock/vector variants, with shared policy retained.
  The A/B tests cover single-memory erasure preview, deletion, and repair on disposable stores.
  The Falkor projection repository handles per-host upgrade reports, held work, quarantine, and
  generation checks. Cross-engine recovery and full operation parity still need verification.
  Arbitrary callback transactions fail before invocation.
- `archolith-graphiti-core==1.0.1.post1` (Archolith soft fork of `getzep/graphiti`,
  synced to upstream `v1.0.1`; it still imports as `graphiti_core`). Menhir policy uses its explicit
  hooks without runtime monkeypatching. Published from fork tag `v1.0.1.post1` at
  `e267e2ca6792a378f4392295c8d7d053bb290b14`; the locked PyPI wheel SHA-256 is
  `418d5255f6e3290c467486f7179ab9a4ce9ad01d1213cb04ff55599337eaf1ea`.
- llama.cpp (`llama-server`) via OpenAI-compatible API
- provider scaffold for pluggable chat backends (`openai_compat`, `openai`; `anthropic` scaffolded only)
- Langfuse (optional local tracing for OpenAI-compatible llama.cpp calls)
- `pytest` / `pytest-asyncio` for tests
- `fastapi` for the HTTP server
- `python-dotenv` for config loading

## Active Ops Direction

Concept id: `runtime.ops`

Runtime ownership and backend access are recorded in
[ADR 0004](adr/0004-single-runtime-owner-and-backend-first-access.md). Configured namespace
isolation across those surfaces is recorded in
[ADR 0005](adr/0005-core-enforced-namespace-isolation.md).

Deferred enrichment now runs behind a persistent backend runtime, with MCP stdio acting as a client surface.

Direction:

- plain reads stay side-effect free
- `core/runtime.py` (a facade; the code lives in `core/runtime_init.py` for init/start/stop and lifespan, `core/runtime_shutdown.py` for shutdown, `core/runtime_support.py` for runtime state, plus `runtime_core.py`, `runtime_preflight*.py`, `runtime_saga.py`, `runtime_scheduler.py` and `runtime_startup.py`) is now the canonical runtime owner for init, shutdown, and runtime state; `mcp/lifecycle.py` is a thin stdio-client lifespan wrapper plus a small compatibility surface for flagged-memory bootstrap helpers
- runtime preflight now produces an explicit capability snapshot (`neo4j_ready`, `embedder_ready`, `llm_ready`) that the HTTP surface exposes directly for readiness and debugging
- `menhir serve` constructs one immutable `MemorySettings` snapshot and shares it with HTTP auth, the embedded OAuth AS, client-token storage, and the backend runtime; request handlers do not reread OAuth/HTTP environment variables
  - `config/oauth.py` owns `OAuthConfig` and its snapshot/legacy-environment builder
  - `config/feature_flags.py` catalogs feature/control metadata without loading operator values or changing runtime settings. `tests/test_feature_flag_registry.py` and its AST helper enforce current settings/default/name/documentation consistency in the existing offline CI lane; consumer-reference checks are static wiring evidence.
  - `config/auth_mode.py` owns the OAuth > client-token > static > none precedence decision
  - `api/oauth.py` retains token verification and compatibility exports, while config never imports API
- embedded-AS process dependencies (registered-client/code/refresh-token stores, signing key, and rate limiters) are configured from that snapshot before routes serve traffic
  - `api/oauth_refresh_store.py` owns the persistent, hashed, rotating refresh-token store; the grant remains default-off and is exposed through app state without request-time environment drift
  - authorization responses implement RFC 9207 `iss`; URL-form client IDs use the shared SSRF-safe CIMD resolver and a bounded, durable client snapshot, while DCR remains the fallback
  - protected-resource scopes remain Menhir permissions only; `offline_access` is authorization-server-only and never maps to a Menhir tier
- degraded startup is now split cleanly:
  - `degraded_reads_only`: Neo4j + embedder up, Graphiti client built without an LLM client so recall/search still works while enrichment is disabled
  - `degraded_queue_only`: Neo4j only, episodes still persist but Graphiti-backed recall/enrichment are unavailable
  - scheduler ownership only starts when enrichment capability is present
- `mcp/service_access.py` owns MCP backend selection and compatibility helpers, while
  `core/request_context.py` owns the transport-neutral caller session, auth-mode, and tier ContextVars;
  `core/reader_identity.py` owns reader-id normalization, and backend/runtime telemetry comes from
  `infrastructure.telemetry`; `core` therefore imports neither `menhir.mcp` nor the MCP framework
- remote OAuth requests additionally bind their immutable OAuth configuration and verified scopes in
  `mcp/service_access.py`; only an invocation-tier denial becomes an MCP `mcp/www_authenticate`
  tool result, while tenancy, allowlist, argument, and domain refusals remain ordinary errors
- production OAuth authority is client-specific: the exact digest-bound `client_id` selects the
  complete tool decision, and consent cookies approve only that client rather than an application
  suite; overlapping tool sets never imply shared authority or shared approval
- the production access contract fixes one client data-plane endpoint (`/mcp-http`) and product
  roles across host variants: ChatGPT, Codex, and Claude are operator-tier; OpenCode is agent-tier;
  namespace-wide deletion and client credential administration remain separate trust boundaries
  and are explicitly denied (see `deploy/ACCESS_CONTRACT.md`)
- `deploy/scaffold/menhir_app_only.py` is the sole root-owned app-image replacement
  authority: it mechanically classifies immutable bundles, holds the production lock,
  recreates only the Compose `menhir` service, preserves the Neo4j container identity,
  performs authenticated acceptance with a 60-second read-only deploy-probe JWT, and
  atomically commits or restores the prior image and release authority
- all 54 MCP tools declare a title, reviewed safety annotations, and a minimum OAuth scope; startup
  rejects an incomplete or tier-incoherent declaration before the catalog is served
- `core/backend_protocol.py` (a facade composing the section protocols in `core/backend_protocol_{ingest,ops,recall,structure,telemetry,temporal,todos}.py`) + `core/backend_impl.py` now define the backend-first MCP contract
  - `RuntimeProvider` wraps in-process `BuildArtifacts` + telemetry into serializable backend operations
  - `BackendClient` maps the same protocol onto an internal-only HTTP transport at `/api/internal/backend/{operation}`
  - `core/backend_config.py` resolves backend transport credentials without depending on MCP
  - all MCP tools now call `BaseTool.get_backend()` instead of reaching into `BuildArtifacts` directly
  - all MCP resources now call `BaseJsonResource.get_backend()` as well; the old `get_services()` resource/tool bridge has been removed from active MCP wiring
  - ingest provenance now uses an explicit caller-session layer instead of inheriting the runtime process session
  - local backend/provider paths now distinguish:
    - process session: runtime maintenance ownership only
    - caller session: stdio caller, remote MCP caller, or REST caller provenance
  - authenticated HTTP/MCP requests bind a request-scoped caller session via middleware headers/context, and REST/backend routes now reuse that caller session before falling back to generated local request sessions
  - local stdio backend-client mode carries a cached MCP caller session keyed by config rather than reusing runtime ownership state
  - stdio MCP now requires `MENHIR_BACKEND_URL`; it health-checks the backend during lifespan startup and does not own local runtime bootstrap/shutdown at all
  - the public HTTP surface is now intentionally split:
    - `/api/health`, `/api/ready`, `/api/stats`: canonical external runtime/status endpoints
    - `/api/internal/backend/*`: hidden transport layer used by `BackendClient`, not part of the public OpenAPI surface
  - public REST handlers now use the same backend/provider seam as MCP instead of reaching into `built.*` directly; the only deliberate exception is `POST /api/memory?wait=true`, which still touches the local runtime to wait on in-process queue completion after queueing through the backend seam
  - remote MCP scope is now explicit:
    - stdio MCP: tools + resources
    - HTTP-mounted remote MCP: tools only
  - `api/mcp_remote.py` now builds the remote transport through a dedicated tool-only constructor so the public remote contract is narrow by design, not just by omission
- runtime state is tracked through an explicit typed lifecycle state container instead of an ad hoc dict-only bag
  - owned runtime state fields: `built`, `session`, `scheduler`, `init_task`, `startup_runtime_task`, `shutdown_task`, `flagged_bootstrap_reads`
- MCP contract cleanup now has a shared class-based endpoint layer in `mcp/contracts.py` (a facade; `BaseJsonResource` lives in `mcp/contracts_resource.py`, `BaseTextTool` / `BaseJsonTool` in `mcp/contracts_tool.py`)
  - JSON resources register through `BaseJsonResource`, which centralizes telemetry wrapping, JSON rendering, and structured JSON error envelopes
  - all MCP tools now register through explicit `BaseTextTool` / `BaseJsonTool` contracts instead of ad hoc per-file telemetry and formatting
  - `mcp/server.py` and `mcp/tools/__init__.py` are now wiring modules, not compatibility barrels for individual tool handlers
- each bot/client can spawn its own `menhir.mcp.server` process in multi-bot environments, but those stdio processes are now backend clients rather than independent runtime owners
- scheduler-owned jobs now handle stale lease recovery and bounded failed-retry sweeps
- `services/scheduler_tasks.py` (a facade; `consolidate_personal_memory` now lives in `services/scheduler_tasks_consolidate.py`) retains the stable personal-memory scheduler entry point, while
  `services/scalar_consolidation.py` owns typed-scalar dirty selection, paged perception/cursors,
  duplicate-counter retirement, and scalar repair/reconciliation; both counter and scalar phases
  receive the same per-run LLM call counter and budget
- a singleton SQLite lease now ensures only one MCP process runs scheduler jobs at a time; later processes stay in standby
- operators can now force lease takeover from MCP for troubleshooting when a stale/incorrect owner blocks scheduler progress
- queue state remains durable in Neo4j
- failure history is also persisted append-only in SQLite so retry and terminal decisions can be audited after the graph row changes
- malformed Graphiti JSON/schema output is now classified as `manual_review` instead of being blindly retried until the normal attempt cap is exhausted
- future capacity control will reserve llama.cpp throughput for delegate versus memory workloads
- live episode telemetry now carries a coarse `processing_stage` plus finer `processing_substage` and current LLM task metadata so stalled Graphiti calls can be correlated with the LLM task in flight
- The standalone scanner wheel packages the same ProjectScanner sources as the server.
  File selection is one ruleset for local ingest and client scans, owned by
  `infrastructure/project_scanner_selection.py` and applied inside `ProjectScanner.scan`: git
  mode (`ls-files` tracked plus untracked-not-ignored, when the root is in a work tree that does
  not ignore it) or walk mode (root's `.gitignore`), then symlink, secret-name, unrepresentable
  name, collision and 2 MB rules, with `omitted_files` counted by the scanner.
  `infrastructure/project_scanner_calls.py` resolves Python call links: one read of each file for its
  definitions, imports and types, one for its calls. It links only a target it is sure of.
  Local ingest and the watcher pass a `ScanMemory` (`infrastructure/scan_memory.py`): what earlier scans
  read from each file, by content hash, in one SQLite file per project folder under
  `<state dir>/scan-memory`. It is a cache only: a scan gives the same result without it, and it empties
  itself when any scanner source or parser version changes. `scan_memory_links.py` and
  `scan_memory_python.py` decide whose call links to work out again after an edit: outside Python the
  files that looked up a name whose answer changed, in Python the files that reach a changed file through
  imports. A new pass that reads files must go through `ScanMemory.recall`, or it reads every file at
  every scan. A new lookup across files in a call resolver must be noted there, or links go stale;
  `tests/test_scan_memory.py` compares both kinds of scan after random edits. `force=True` empties
  the memory first. Remote clients and the beacon scan without one.
  `services/structure_fill.py` adds the functions that a scan of a large project left out. Each run of the
  scheduler job `fill_large_projects` rescans one project with some more folders, and saves it like any
  other scan. The folders are stored with the save, so a restart needs nothing else. A run ends when a newer
  scan of the project begins (`ScanMemory(stop=...)` asks on every read), and before memory runs out
  (`infrastructure/free_memory.py`). A scan caller must pass on `get_scan_folders`, or its save removes
  what was filled in. `say_what_is_not_filled` adds a `fill` part to the `symbols`, `context` and
  `blast_radius` answers of such a project, and queues what was asked for. A new query that reads
  symbols or their calls must go through it, or an unfilled folder reads as one without functions.
  `snapshot/observation_scan.py` is that scan plus client-only refusals (transfer limits, missing
  parser, unmerged index, unsafe `.gitignore`). `snapshot/observation.py`
  carries every scan field except host-local and server-assigned ones, validates canonical JSON
  and safety bounds on both ends (refusing, never dropping) and `observation_to_scan` rebuilds
  the scan for the server. Observation uploads
  use separate MCP tool names and storage from archives. Validation cannot publish or prune.
- `ingest_project` now writes a deterministic structural graph directly into Neo4j and then queues a best-effort semantic narrative episode for the same project
  - `services/project_ingest.py` owns path validation, scan/write orchestration, bounded narrative
    construction, best-effort episode queueing, and transport-neutral outcomes
  - the MCP tool only supplies backend/caller arguments and formats that outcome
- structural-semantic integration is now active:
  - semantic entities can be linked to structural entities via `ANCHORED_TO`
  - recall can inject file-linked semantic candidates through `file_context`
  - blast-radius queries can surface `related_memories`
- direct graph-managed TODOs now exist as a parallel operator surface:
  - `:Todo` nodes are created directly in Neo4j, not through Graphiti enrichment
  - TODOs can link to structural files (`REFERENCES_FILE`), source episodes (`CREATED_FROM`), and persistent semantic entities (`CONCERNS`)
  - open TODOs are surfaced in hook bootstrap, query context, and blast-radius output
- `domain/retrieval_trace_models.py` is the single owner of shared recall/trace value contracts;
  recall and tracing no longer import each other, and in-repo consumers use the owner directly

## Package Map

The section audit CLI uses `scripts/section_audit/verification.py` to attach
local test outcomes or matching GitHub Actions evidence to pinned snapshots.
Only explicit environment blocks request GitHub access. Validation and
coverage stay offline and use the recorded Git blobs.

Concept id: `runtime.packages`

`scripts/backfill_legacy_retention.py` inventories historical episode flags and source-to-entity
provenance. Its reviewed maintenance write adds only `RETENTION_SOURCE` edges; it cannot infer or
clear a legacy entity's direct flag intent.

```text
src/menhir/
|- __init__.py        Package metadata
|- __main__.py        CLI entry point
|- main.py            Startup dependency checks (Neo4j + LLM endpoint connectivity)
|- core/              build_memory_services(), prepare_memory_runtime(), BuildArtifacts
|- config/            MemorySettings, AuthMode, OAuthConfig (env-backed), MilestoneZeroScope, feature/control metadata
|- domain/            MemoryNode, Edge, MemorySession, IngestResult, recall types (QueryPreset, ScoredMemory, etc.)
|   |- retrieval_trace_models.py  Neutral recall scoring/trace value contracts
|   |- event_history.py  Event History Phase 1: immutable TypedEventAssertion/EventLane contract +
|                       pure latest/predecessor selector (select_event_assertion)
|   |- truth/         Truth package (SSOT for provenance/trust): ReviewState, TruthAttestation, TruthClaim,
|                     WardenLabel, ANCHOR_KINDS, KIND_TO_SIGNAL, DIVERSITY_FAMILY, SOURCE_CONFIDENCE_* constants
|- infrastructure/    GraphBackend, Neo4jRepository, GraphitiClient, MemoryGraphAdapter, schema bootstrap
|   |- neo4j_backend/  Implements backend operations through the Neo4j repositories
|   |- graphiti_extraction_policy.py  facade; topic modules graphiti_extraction_policy_{anchored_time,clients,core,endpoints,instructions,payload,receipt,repair_context,self_binding}.py
|                                  Menhir extraction-receipt/payload/binding policy on the fork's extraction hook
|   |- graphiti_resolution_policy.py  Menhir identity-gate / candidate-filter / pre-resolution adapters + resolver seam
|   |- graphiti_llm_adapter.py        Menhir LLM retry/strict-schema/RequestGuard adapter subclass
|   |- graphiti_vector_search.py      MenhirSearchOperations: Menhir's search primitives through the fork's SearchOperations seam
|   |- graphiti_keyword_search.py     Menhir's keyword ranking for the entity/fact/episode/community lanes on both providers
|   |- keyword_statistics.py          whole-database word counts per keyword lane: paged reads, single flight builds per
|                                     lane and event loop, stale-while-refresh, sets kept in memory only
|   |- graphiti_fulltext_ranking.py   replay seam for those keyword lane rankings (bound by capture_candidates)
|   |- telemetry/store.py  SQLite connection and schema owner
|   |- telemetry/*_store.py  Event, lifecycle, and recall/client persistence families
|   |- view_repository.py  Composition facade over View models, writes, scalar authority, and queries
|   |- typed_assertion_repository.py  Composition facade over assertion writes, reconciliation, and repair
|   |- typed_event_repository.py  Durable TypedEventAssertion append/audit log (Event History Phase 2); head/source-key
|                                idempotency, strict-rank supersession, binding safety, lane read-back
|   |- timeline_read_guards.py  Shared Neo4j/Falkor recorded-timeline read fences and verified receipt joins
|   |- view_query_repository.py  event-lane timeline View methods: record/fetch/list/retire + exact EVENT_HISTORY_ENTRY draw
|- services/          IngestService, RecallService, ScoringService, LifecycleService, MaintenanceScheduler
|   |- scalar_consolidation.py  Typed-scalar backfill, cursor, retirement, and repair runner
|   |- typed_scalar_rules.py  facade; topic modules typed_scalar_rules_{binding,commit,gate,grounding,parse,prompt,proposal,semantics,source,temporal}.py
|                            Deterministic scalar extraction, gating, temporal, and binding rules
|   |- typed_scalar_persistence.py  Assertion persistence and pending-binding repair
|   |- typed_scalar_service.py  Stateful scalar activation and perception coordinator
|   |- event_history_service.py  Deterministic exact-lane event timeline rebuild from the durable assertion log (Phase 2)
|   |- event_history_perception.py  Event History Phase 3: generic LLM extraction/admission seam -> grounded proposals
|   |- event_consolidation.py  Event History Phase 3: backfill :TurnEvidence -> durable assertions via independent
|                             :EventConsolidationWatermark cursor; fail-closed page spine, bounded generic metrics
|   |- event_history_recall.py  Event History Phase 4: pure latest/predecessor classifier + selector (EventQueryRoute)
|   |- event_history_authority.py  Event History Phase 4: structured EventAuthorityVerdict for conservative first-person queries
|   |- recall_service.py  Public RecallService dataclass and API facade (conditional event-history authority layer)
|   |- recall_policies.py  Pure retrieval, temporal, and authority policy helpers
|   |- recall_support.py  facade; topic modules recall_support_{adjacency,core,frontier,pending,rehydration}.py
|                        Rehydration, facet/frontier, adjacency, and post-recall operations
|   |- recall_pipeline.py  Candidate acquisition, scoring, enrichment, and result assembly (source memories ranked by cosine, returned oldest first)
|   |- context_builder.py  build_context: ranked memories first, then source memories admitted one at a time by rank within max_tokens
|   |- ingest_service.py  Public IngestService dataclass and composition facade
|   |- ingest_queue.py / ingest_worker.py / ingest_intake.py  Queue lifecycle, enrichment workers, and intake operations
|   |- ingest_limits.py  Shared memory text and diff size bounds at write entry points
|   |- lifecycle_service.py  Public LifecycleService dataclass and composition facade
|   |- lifecycle_consolidation.py / lifecycle_decay.py / lifecycle_conflicts.py  Focused lifecycle workflows
|- mcp/               FastMCP server (43 tools, 9 resources, SQLite telemetry, structured failure logs, deferred enrichment, scheduler)
|- explorer/          Extraction and shadow-judge lab code, imported only by scripts/

Project tooling:
|- integration_test.py    End-to-end graph + LLM extraction smoke/integration run
|- smoke_test.py          Quick Neo4j connectivity check (no LLM)
|- tests/                 Pytest suite (unit + online markers)
```

Large modules are split into a facade plus topic modules. The facade stays at the original path and re-exports the
original surface, so import paths are unchanged; the code lives in sibling files named `<stem>_<topic>.py`
(for example `infrastructure/graphiti_extraction_policy.py` plus `graphiti_extraction_policy_core.py`). The
same families exist for `memory_queries`, `memory_graph_adapter`, `episode_lifecycle`, `graphiti_client`,
`anchored_time`, `scheduler_tasks`, `maintenance_scheduler`, `api/routes`, `api/auth`, `core/runtime` and others;
list the directory (`<stem>*.py`) to find a family. The moved code reads its own module's globals, so a test that
patches a name must patch the owner submodule, not the facade; patching the facade does not affect code that now
lives in a submodule. One family uses a longer prefix: `cli/setup.py` uses `cli/cli_setup_*.py`.

## Current Runtime Shape

Concept id: `runtime.shape`

The runtime is now split into one persistent owner plus multiple optional client surfaces:

- `menhir serve`
  - canonical runtime owner
  - owns Neo4j/Graphiti services, queue recovery, maintenance scheduler, auth, REST, and remote MCP
- stdio MCP (`menhir.mcp.server`)
  - client-only process
  - requires `MENHIR_BACKEND_URL`
  - exposes tools/resources locally but forwards operations through the backend protocol
- remote MCP (`api/mcp_remote.py`)
  - HTTP-mounted tool-only MCP surface
  - shares the same backend/runtime as REST
- REST (`api/server.py`, `api/routes.py`)
  - canonical external health/readiness/stats and memory API surface

The offline replay and export commands assemble graph repositories through
`cli/replay_endpoint.py`. It provides explicit Bolt and FalkorDBLite file
selectors. [Replay with FalkorDBLite](../docs/runbooks/release.md#replay-with-falkordblite)

Application code uses named `GraphBackend` operations or `MemoryGraphAdapter` delegates for graph
reads and writes. Backend repositories own Cypher, driver access, and graph credentials. A missing
operation raises `GraphOperationNotImplemented` so the caller can report the failure explicitly.
The embedded backend is wired through the internal repository injection seam. Shared queries with
identical behavior live under `infrastructure/base/`. Standard startup selects Neo4j.

Startup modes:

- `full`: Neo4j + embedder + LLM available
- `degraded_reads_only`: Neo4j + embedder available, LLM unavailable
- `degraded_queue_only`: Neo4j available, embedder/LLM unavailable

## Provider Direction

Concept id: `runtime.providers`

An external consumer adapter lives in `integrations/hermes/menhir/`: it implements Hermes Agent's
directory `MemoryProvider` interface and calls Menhir's existing `/api/context`, `/api/recall`,
`/api/ready`, and, only after a separately authored approval turn, `/api/memory` REST endpoints.
It adds **no** Menhir routes, storage, or Graphiti provider dependency. It neither mirrors
transcripts nor manufactures user-tier evidence. Pending write proposals are profile-local files;
their author/session/namespace binding and expiry are enforced by the adapter.
The operator-facing setup and isolation contract is in that adapter's `README.md`.

`menhir` now has an explicit provider scaffold for memory-processing LLM calls:

- `openai_compat`
- `openai`
- `anthropic` (scaffold only)

Current scope:

- `LLMAdapter` is now built through a provider-backed chat backend factory
- `openai_compat` and `openai` use the current OpenAI SDK path
- `anthropic` is still scaffolded but not implemented yet

Important limitation:

- `GraphitiClient` still requires an OpenAI-compatible contract today
- non-OpenAI Graphiti providers are rejected explicitly at startup
- swapping Graphiti extraction to a non-OpenAI-compatible provider will require a dedicated bridge layer, not just an env flip

Practical backend implication:

- the currently supported "hybrid" setup is `OpenAI` or `openai_compat` for Graphiti extraction, plus optional local embeddings / reranking behind the OpenAI-compatible endpoints Graphiti already knows how to call
- the Gemini chat-only backend was removed on the `launch-readiness` branch (2026-09-14): a provider that cannot back Graphiti extraction produced a server that could not ingest, so listing it as a peer of `local`/`openai` was misleading
- when discussing backend cost, treat Graphiti extraction as the billable path

Supported hybrid config shape:

- Graphiti extraction can now target `openai` directly via `OPENAI_API_KEY`/`OPENAI_CHAT_MODEL`/`OPENAI_EMBED_MODEL` plus `GRAPHITI_LLM_PROVIDER=openai`
- Graphiti embeddings can independently target `openai_compat` via `GRAPHITI_EMBED_PROVIDER=openai_compat` and the `LOCAL_LLM_EMBED_MODEL`/`LOCAL_LLM_EMBED_BASE_URL` (or legacy `LLAMA_EMBED_MODEL`/`LLAMA_EMBED_BASE_URL`) endpoint settings — there is no separate `GRAPHITI_EMBED_BASE_URL`/`GRAPHITI_EMBED_API_KEY`/`GRAPHITI_EMBED_MODEL`; those names are not read anywhere in the codebase (SSOT-07)
- if no Graphiti-specific overrides are set, extraction and embeddings inherit from the selected provider defaults for backward compatibility
- there is still no dedicated external reranker integration in the current code; retrieval continues to use Graphiti's built-in search/rerank path plus local graph scoring

Database isolation for provider testing:

- `NEO4J_DATABASE` now selects the target graph database for both the local repository adapter and Graphiti
- use a separate database name (for example `menhir_provider_test`) when testing an alternative provider
- `memory://system/metadata` now reports both the active `neo4j_database` and the selected chat/graphiti providers

The system has a working ingestion pipeline:

0. **Backend startup bootstrap** (`menhir serve`)
   - Initialize the canonical runtime once on backend startup
   - Recover pending work and then run orphan recovery in the background so `/api/ready` can return promptly

0b. **MCP stdio startup** (`mcp.server` lifespan)
   - Require `MENHIR_BACKEND_URL`
   - Probe `/api/ready` before serving stdio MCP
   - Do not initialize or own a second local runtime

1. **Bootstrap** (`prepare_memory_runtime`)
   - Initialize Neo4j repository (lazy driver)
   - Construct Graphiti client from settings: the fork's explicit hooks only, no runtime symbol
     mutation. `Graphiti(...)` gets `llm_runtime=LLMRuntime(...)` over Menhir's LLM transport (not
     `llm_client`), plus `single_episode_extraction_hook`, `identity_gate_hook`,
     `candidate_filter_hook`, `node_pre_resolution_hook`, `batch_edge_dedupe`, and the anchored-time
     `edge_expiry_hook`, `edge_invalidation_hook` and `preserved_edge_attributes`
     (`graphiti_client_construction.py`)
   - `require_graphiti_fork_hooks(Graphiti)` refuses an installed package whose `Graphiti` or
     `add_episode` lacks those fork parameters, and the import guard refuses a mixed install
   - Run Graphiti `build_indices_and_constraints()`
   - Run menhir phase-1 schema bootstrap (indexes + defaults for all policy fields)

2. **Ingestion** (`IngestService.ingest_episode`)
   - Async, session-aware, single-flight (asyncio.Lock serializes Graphiti calls)
   - Calls Graphiti `add_episode()` for LLM-backed entity extraction + resolution
   - The compatibility layer runs Graphiti's typed combined node-and-edge extractor during the
     node phase, then passes its edges through a task-local `ContextVar` to Graphiti's subsequent
     edge phase. This keeps explicit relational values such as `the suburbs` and `downtown` from
     becoming orphaned by separate node extraction. Cached edges are consumed once; custom edge
     schemas and cache misses fall back to upstream edge extraction.
   - An entity-bearing, edge-empty combined extraction gets one bounded corrective pass. Only that
     pass lazily loads the two preceding user/assistant `:TurnEvidence` records from the linked
     turn's namespace and session, delivering them through Graphiti's native `previous_episodes`
     channel so a shorthand reply such as `100 is a good starting point` can recover its subject.
     Repair edges must retain a meaningful literal token from the current message; context-only
     claims copied from prior turns are suppressed. Successful first passes perform neither the
     evidence-context graph read nor an extra model call.
   - Repeated extraction evidence is retained in `results/suburbs_extraction_gate.json`; isolated
     production replay evidence, including stale-edge invalidation and recall, is retained in
     `results/suburbs_extraction_live_smoke.json`.
   - Bounds Graphiti `add_episode()` with a configurable timeout (`MEMORY_GRAPHITI_ADD_EPISODE_TIMEOUT_SECONDS`, default `300s`) so hung extraction requests fail back into retry flow instead of leaving episodes stuck in `ENRICHING`
   - Rejects obviously oversized episode text before Graphiti extraction using a configurable rough token estimate (`MEMORY_GRAPHITI_EPISODE_MAX_ESTIMATED_TOKENS` / `GRAPHITI_EPISODE_MAX_ESTIMATED_TOKENS`, default `12000`, `0` disables the guard)
   - Extracts UUIDs from Graphiti result (episode, entity nodes, edges, episodic edges)
   - Stamps policy metadata via `MemoryGraphAdapter.stamp_ingest_metadata()`:
     - Episodic nodes: strong stamp (scope=SESSION, session_id, user_id, source)
     - Entity nodes: conservative stamp (coalesce, never downgrade PERSISTENT/PROMOTED)
     - Edges: conservative stamp (coalesce scope, weight, source)
   - Returns `IngestResult` with episode_id, status, counts

3. **Retrieval** (`RecallService.recall`)
   - Async two-phase pipeline: Graphiti vector search → graph-based scoring
   - Phase 1: `GraphitiClient.search_scored()` for hybrid node search (BM25 + cosine, RRF reranker)
   - Both lanes are Menhir's, through the fork's `SearchOperations` seam: the drivers override
     `search_ops` with one `graphiti_vector_search.MenhirSearchOperations` instance, which ranks the
     four keyword lanes itself (`graphiti_keyword_search`; the entity lane leaves out code-index
     rows before ranking) and answers the two vector searches from
     Neo4j vector indexes when ONLINE (`vector_indexes`), with a scan fallback (#574)
   - Groups are explicit: `''` is a real group and is passed through as sent, `[]` reads nothing,
     and the fork's `search` refuses `group_ids=None`, so unscoped reads use Menhir's own
     `_unscoped_search` lane (`graphiti_client_search.py`) over every group
   - Optional `file_context` resolves a structural file neighborhood and injects anchored semantic candidates into recall even when vector similarity alone would have missed them
   - Fetches candidate metadata via `MemoryGraphAdapter` Cypher queries; adjacency is read after the time
     fence, over the candidates it kept
   - Filters out SESSION-scoped (by default) and GONE-freshness nodes
   - Phase 2: `ScoringService.score_candidates()` applies pure relevance formula:
     `relevance = similarity + α×adjacency + β×recency + γ×prominence`
   - Five presets (recent, knowledge, emotional, connected, conflict) control α/β/γ weights
   - **Scoring signal status:**
     - γ (prominence) is active — `edge_count` is maintained via `sync_edge_counts()` (M4 complete)
     - δ (conflict boost) is active — `has_conflict` and `conflict_status` flow into `CandidateData`, conflict preset uses δ=0.4 (M5 complete)
     - "emotional" preset has δ=0.0 — no emotional arousal signals flow into scoring yet (deferred post-v1). It differs from other presets only in adjacency/recency balance.
   - Every result carries `RelevanceBreakdown` with all four component scores + preset info
   - Edge weights are only incremented for edges touching returned results (not all candidates)
   - Updates `last_accessed` on retrieved nodes
   - Returns `RecallResult` with a ranked observation lane (`ScoredMemory`) and, when view authority
     is enabled and selected, a distinct structured `authority_layer`
   - The authority layer reports current, expired, or as-of scalar verdicts. It contains the winning
     slot/value/foundation plus bounded, relation-labelled contributors; it is never interleaved
     with or reranked as ordinary observations
   - When event-history authority is enabled (default off), recall also attaches a separate
     `event_authority_layer` (removed 2026-10-28) — a structured first-person latest/predecessor verdict, independent of
     scalar authority and likewise never reranked as an observation (see 4b below)
   - Contributor expansion is available at `GET /api/scalar-authority/{view_uuid}/contributors` with
     explicit pagination, while the inline recall payload remains bounded

4. **Scalar projection lifecycle** (`ScalarStateService`)
   - `TypedAssertion` is the immutable evidence log; `ScalarStateView` is a rebuildable projection
   - Typed-scalar perception requires one response envelope per input episode and audits explicit
     empty coverage separately from malformed, duplicate, or missing envelopes. The k-sample gate
     conservatively groups only same-episode quotes with a real common substring; the committed
     proposal is grounded to that common source span. Span grounding is always internal rather than
     an operator-tunable benchmark flag
   - Stable slot families do not encode ungrounded source-time words (`current_`, `latest_`,
     `previous_`, or `prior_`). Exact interval frequency wording is normalized deterministically
     from its grounded quote, while hedged/approximate values still abstain
   - Consolidation audit events retain a bounded, quote-free proposal identity per sample (source
     key, episode/offsets, slot semantics, normalized value, and world time), allowing omissions,
     parser drops, vote fragmentation, and fold outcomes to be distinguished without copying
     transcript text into telemetry
   - **Removed 2026-10-27** (code on `archive/bucket1-features-2026-10-27`): `MENHIR_SCALAR_DETERMINISTIC_SHADOW` optionally ran the pure deterministic scalar extractor
     once after the existing LLM gate and emits bounded, quote-free exact/aligned agreement and
     router-completeness receipts through consolidation audit. It is default-off, fail-open, and
     observe-only: deterministic output never reaches binding, persistence, projections, authority,
     recall, or the service result. Audit recording also requires
     `MENHIR_PERSONAL_MEMORY_CONSOLIDATION_AUDIT_ENABLED=true`
   - Shadow schema v2 additionally composes deterministic and committed LLM proposals independently
     through the same fail-closed structural sidecar. Raw exact/aligned fields remain unchanged;
     compositional exact/aligned, unresolved, identity-disagreement, unjoinable, and diagnostic LLM
     router-miss counts live under a separate `compositional.diagnostic_vs_llm` section. Bounded
     pair rows contain stable hashes and closed enums only, never open target/subject text. This is
     diagnostic evidence, not a correctness label or promotion gate (`promotion_status` remains
     `not_evaluable`). Stable hashes are pseudonymous join identifiers, not secrets or protection
     against dictionary attacks; audit access controls still apply. Legacy raw summaries retain
     their existing schema-v1-compatible semantic fields inside the schema-v2 envelope.
   - `ScalarHistoryView` (`view_kind="scalar_history"`) is a second projection preserving every
     delta/absolute/correction/expiry in source-time order without computing an absolute value.
     Key prefix `sh_`, `lww_register=False`. Feature flag:
     `MENHIR_PERSONAL_MEMORY_SCALAR_HISTORY_ENABLED` (default off). `rebuild_scalar_projections()`
     rebuilds both state and history atomically; `rebuild_scalar_history()` rebuilds history only
    - Future assertions remain `activation_pending` and are excluded from present-time folds until a
      scheduler pass atomically claims them after `valid_at`
   - Assertion, source-memory, and namespace deletion write `ScalarProjectionRepair` receipts in the
     same graph transaction. A receipt is completed only after the affected subject/namespace view
     has been rebuilt at one concrete evaluation time, so a crash leaves discoverable repair work

4b. **Event history (removed 2026-10-28)**

    > The event-history lane and its recall authority were removed (#399 bucket 3: neutral A/B, and fail-closed authority regressed). The code is on `archive/event-history-2026-10-28`. This section is kept as history and doesn't describe current behavior.

    Event History Phases 1–5 are landed at
    `370eff1` as a **default-off** path. Every event settings/flag defaults off; flag-off behavior is
    byte-compatible and scalar assertion/state/history/authority and wire contracts are unchanged.
    There is no dedicated event endpoint, no default enablement, and no canonical-run gain claim.
    The path:
    - `domain/event_history.py` — immutable `TypedEventAssertion` / `EventLane` contract with three
      identity levels (binding-stable `source_key`, fully-interpreted `assertion_key`, fold-selection
      `lane`) and the pure `select_event_assertion` latest/predecessor selector.
    - `infrastructure/typed_event_repository.py` — durable append/audit log (`:TypedEventAssertion`
      / `:TypedEventAssertionHead`) with idempotent source/assertion keys, strict-rank supersession,
      binding-safety (`binding_mismatch` fails closed), pending→bound adoption, and lane read-back.
    - `infrastructure/view_query_repository.py` + `TimelineKind` — event-lane timeline Views
      (predicate/domain lane discriminator) with exact `EVENT_HISTORY_ENTRY` contributor edges; the
      legacy subject-only timeline API and key stay backward compatible.
    - `services/event_history_service.py` — deterministic rebuild of exactly one event lane from the
      durable log into the disposable View, completing only after a successful View write, exact-edge
      proof, and exact-lane reconciliation.
    - `services/event_history_perception.py` (Phase 3) — generic, offline LLM extraction/admission
      seam: a single completed-acquisition predicate registry (`acquired`), exact-quote/unique-span
      grounding, completed-vs-intent/hypothetical/negation discrimination, and fail-closed admission.
      LLM output is **perception only**; ordering, folding, and selection stay deterministic.
    - `services/event_consolidation.py` (Phase 3) — backfills grounded occurrences from canonical
      user `:TurnEvidence` into durable assertions and rebuilds affected lanes via an **independent**
      `:EventConsolidationWatermark` cursor keyed by namespace in `group_id` (never disturbing the
      scalar/counter cursors), under a fail-closed page spine emitting bounded, generic metrics.
    - `services/event_history_recall.py` + `services/event_history_authority.py` (Phase 4) — pure
      latest/predecessor classifier + selector and a structured `EventAuthorityVerdict` for
      conservative first-person `did I` queries, reasoning only over in-memory assertions.
    - **Conditional recall authority** (Phase 4, default off): `RecallService` probes a recognized
      first-person event route only when `event_history_authority_enabled` is on AND a namespace is
      present, reads assertions via `event_assertions_for_subject_predicate`, and attaches
      `RecallResult.event_authority_layer` — a separate structured verdict, never interleaved with or
      reranked among observations, and never changing the scalar verdict contract.
    - **Transport + lifecycle closeout** (Phase 5): the event authority layer is carried through REST
      `/api/recall` (`event_authority_layer`), the MCP `recall_memories` tool, the
      `ContextBuilderService` context block, and the backend round-trip. The scheduled personal-memory
      job and manual `POST /api/phase3/run` drive event consolidation when enabled and return bounded
      Phase-3 event metrics. Namespace cleanup is event-aware: `delete_namespace_with_scalar_cascade`
      deletes the namespace-keyed event log and the independent watermark, and preserves a shared
      `:TypedEventAssertionHead` that still `HAS_VERSION` to a surviving assertion in another
      namespace (shared-head safety; its deleted CURRENT is repaired by a later idempotent write).
    The flow is: durable `TypedEventAssertion` (source of truth) → deterministic lane fold → event
    timeline View (disposable projection) → pure latest/predecessor selection. `valid_at`
    (world/source time) is the only ordering/selection time; `learned_at` is retained only as
    audit/ingest time and is never authority ordering or fallback. Invalid `valid_at` stays durable
    but cannot enter the View or lead. Exact replay dedups; distinct same-world-time winners fail
    closed as ambiguous; event siblings never supersede by recency. It is production-capable but
    **not enabled by default**.

5. **Lifecycle** (`LifecycleService`)
   - `apply_decay()` — ACTIVE → COMPRESSED → GONE transitions (M4)
   - `edge_count` maintenance via `sync_edge_counts()` (M4)
   - Emotional/conflict data paths wired into scoring (M5)
   - Conflict groups with LLM contradiction confirmation (M5)

6. **Ops hardening** (M6)
   - `CircuitBreaker` with CLOSED/OPEN/HALF_OPEN state machine on Graphiti backends
   - Rolling-window LLM budget caps per session with `retry_after` requeue semantics
   - `ContextBuilderService` — token-budget-aware context packing with tiktoken/heuristic fallback
   - `EmbeddingCache` — SHA256-keyed LRU cache at the OpenAI-compatible client layer
   - SQLite sidecar expansion: `lifecycle_actions` and `memory_revisions` tables
   - Telemetry aggregation: p50/p95 latency, failure summaries, enrichment rate, lifecycle stats

7. **Project ingestion + structural graph**
   - `ingest_project` scans a repo and writes deterministic structural entities for project, directories, files, endpoints, dependencies, cross-project references, and code symbols (classes, functions, methods)
   - structural edges include `CONTAINS`, `DEPENDS_ON`, `TESTS`, `IMPORTS`, `EXPOSES`, `CALLS`, and `DEFINES` (file → symbol)
   - the deterministic scan is intentionally heuristic and currently strongest for Python projects; parser depth for other languages is present but shallower
   - symbol extraction uses the AST; each `:Symbol` node carries `name`, `kind`, `line_no`, `signature`, `docstring`, `parent`, and `decorator`; capped at 200 symbols per file
   - after the structural write, a best-effort narrative episode is queued so Graphiti can extract a semantic overview of the same project
   - scan roots are classified from files (`infrastructure/repo_topology.classify_root`, never `git`). A clone, a plain directory and a live linked worktree are scannable; each is its own project with its own `:ProjectIdentity` (first ingest returns `needs_decision`; only an operator `identity_action=new` mints). Submodules, stale/unresolvable `.git` pointers and missing roots are refused. A worktree sharing a basename with a project recorded at another root is refused unless given a distinct `name` (fork rule). Checkouts of one repository share `domain/repository_identity.remote_key`; no parent pointer is stored. A write whose root kind changed since scan start is refused (`expected_kind`)
   - **incremental diff**: on re-scan, stored `file_mtime` values are compared to current mtimes; only files with changed mtimes have their symbols deleted and rewritten — unchanged files are skipped entirely
   - **heat tracking**: `hot_count` on file/entrypoint/config/test nodes is incremented each time a file appears in the incremental diff; surfaces as `[hot:N]` in `query_structure("files")`
   - **background error surfacing**: fire-and-forget background writes (`_do_write`, `_background_symbol_rescan`) push errors to a server-side deque; `routes.backend_invoke` drains and attaches as `x-yawn-bg-warnings` header; `BackendClient` reads and stores; `BaseTool.execute` appends `[background-error]` lines to the next MCP tool response
   - `ingest_document` ingests a single doc/markdown/text file as a `structure_role="document"` Entity node (keyed on absolute path for uniqueness) and queues a narrative episode for Graphiti semantic extraction
   - available `query_structure` types: `projects`, `overview`, `files`, `imports`, `endpoints`, `tests`, `blast_radius`, `affected_tests`, `dependencies`, `cross_refs`, `symbols`, `context`, `documents`
     - `symbols` — list all classes/functions/methods in a file or directory (uses `:Symbol` nodes)
     - `context` — combined view: file summary + symbols + import graph for one file
     - `documents` — list document entities for a project, with optional path prefix filter

8. **Direct TODO graph**
   - `:Todo` nodes are stored directly in Neo4j as operator-managed durable work items
   - they bypass Graphiti, decay, compression, and semantic recall ranking
   - current integrations:
     - hook bootstrap shows the top open TODOs
     - `ContextBuilderService` appends matching TODOs for a query
     - `query_blast_radius` returns open TODOs linked to impacted files
   - this is currently a parallel graph surface, not part of the canonical memory lifecycle

## Data Flow

Concept id: `runtime.flow`

```text
Episode Text
  -> IngestService.ingest_episode(episode, session, source)
  -> [async lock] Graphiti client.add_episode()
  -> Graphiti performs: entity extraction, resolution, edge creation, episode anchor
  -> IngestService extracts UUIDs from Graphiti result
  -> MemoryGraphAdapter.stamp_ingest_metadata() applies policy fields via Cypher
  -> Returns IngestResult(episode_id, status, nodes_touched, edges_touched)
```

### Canonical self identity

Concept id: `runtime.canonical_self`

Governing decision: [ADR 0010](adr/0010-deterministic-canonical-self-identity.md). The identity
contract is accepted; production activation and historical fork consolidation remain separate
owner decisions.

Menhir defines exactly one authoritative human-self target per **logical** namespace. In
`enforce`, only an exact node declaration may reach that target; ordinary semantic retrieval and
the dedup LLM are fenced away from it. The default `off` mode preserves the legacy resolver.

**Why.** Graphiti resolves an extracted entity by cosine candidate search, escalating to an LLM
when several candidates share a normalized name. That boundary is probabilistic, and for the
entity named `user` it failed in production: the candidate window (15) saturated with exact-name
matches, so the deterministic single-match branch became arithmetically unreachable, every
extraction escalated, and a `duplicate_candidate_id = -1` verdict minted another fork. One
identity ended up split across dozens of nodes, crowding out real memories in recall.

**The contract.** The literal name is never authority. Binding requires trusted evidence that the
ingestion boundary owns:

| Layer | Responsibility |
|---|---|
| `domain/self_identity.py` | the ONE UUID formula, the evidence contract, node-level subject authority |
| `services/ingest_intake.py` | admission gate decides whether a `user`/`manual` claim is grounded |
| `services/enrichment_steps.py` (facade; code in `enrichment_steps_extraction.py`) | reconstructs the identity context from the claimed episode |
| `infrastructure/self_binding.py` | rewrites the proven human across the extraction payload |
| `infrastructure/graphiti_resolution_policy.py` | withholds a bound self and, in `enforce`, isolates canonical self from ordinary resolution |

Evidence survives the asynchronous queue in the episode's persisted `source`. That value is a
gate receipt rather than a caller's assertion: `evaluate_user_tier_claim` requires Menhir-owned
`TurnEvidence` with `role == "user"`, a matching session/namespace, and text grounded in that
turn, and rewrites anything ungrounded to `agent_inference` **before** persistence. This holds
only while `create_pending_episode` has exactly one production writer; a test pins that.

**Logical vs physical.** Identity is keyed by the LOGICAL namespace
(`uuid5(NAMESPACE_URL, "menhir-self:<logical>")`); the Graphiti partition is derived separately by
`namespace_to_group_id`, where logical `default` maps to physical `""`. The extraction context
carries the logical name explicitly so nothing has to reverse that mapping, which is ambiguous.

**Binding seam.** After combined extraction has built nodes, edges and the episode index map --
and after the relationless-repair pass, which replaces all three -- but before Graphiti acquires
candidates. The rewrite covers the node UUID, both edge endpoint directions and the index map as
one unit, with rollback: a node rewritten while its edges still point at the discarded UUID would
orphan the episode's facts.

**Automatic-memory contract (owner decision, 2026-09-06; `automatic-memory-v1`).** Identity is
deterministic; semantic interpretation remains fallible. Ordinary personal facts, summaries,
attributes, lifecycle merging, scalar/event extraction and recall remain automatic. No owner
signature or global hydration shutdown is part of this candidate. The rejected certification
alternatives in PRs #46–48 are not dependencies.

| Question | Responsible boundary |
|---|---|
| Who authored the admitted turn? | Menhir-owned turn evidence and exact projection lineage. |
| Which endpoint identifies that author? | A Menhir-created node declared before any model output. |
| What facts appear to involve that author? | Model inference, which may misread reported speech or negation. |

**Production transport is projection-only.** The claim query atomically checks exactly one
`ADMITTED_ON` user/declarant turn, matching content, normalized namespace and projection lineage,
and no diff. `begin_extraction_receipt` allocates the author node and issues the sole production
`EXPLICIT_SELF_SUBJECT` declaration naming that node. An extracted name, UUID, grammatical form,
quote parser or model-selected marker never issues the declaration. The author handle is offered
for every eligible `enforce` projection, including negative and adverb-prefixed statements.

After the last extraction/repair, `_bind_subject_endpoint` validates the exact marker, current
Graphiti episode attribution and index entry. It discards the model's marker carrier, including
its properties, and substitutes a copy of the already-declared Menhir node. Both edge directions
and the index map are redirected; the existing binder converts that node to the canonical UUID and
scrubs marker text. The prepared payload is published only after the entire operation succeeds.
An unused author endpoint does not fabricate a semantic fact or a mention on an unrelated episode.

**Targeted abstention, not certification.** An unmarked self alias in a mixed-marker or first-person
turn gets at most one corrective extraction. Any remaining ambiguous aliases and their incident
relationships are withheld before ordinary resolution; other relationships continue. Raw episode
text survives, suppression counts are logged, and fully withheld output is an intentional empty
result rather than an endless retry. First-person matching is a refusal hint only: it cannot bind a
node or certify another node as ordinary. A bare application `user` in mixed personal prose may be
withheld; source-qualified `application user` and third-person-only `user` remain ordinary. Explicitly
named reported speakers remain ordinary too. There is no claim of exhaustive natural-language
reference resolution or of zero attribution errors.

The old affirmative-clause/quote scanner and predicate-token authority rules are removed. A model
can still attach a reported speaker's fact to the author handle incorrectly: that is a traceable
semantic error, not permission to create or select the canonical identity. Existing episode/edge
provenance remains available for inspection. Summaries are model-derived context, not owner-confirmed
truth; `fact_source=original` means extractor-originated, not human-approved.

Canonical identity stays out of exact/similarity/LLM/override candidate selection. Ordinary nodes
cannot resolve onto canonical self in `enforce`. The production adapter checks that the Menhir
policy hooks are installed on the Graphiti instance before dispatch, refusing a partially wired
client rather than falling back to the probabilistic writer. The AST census pins the single
declaration at receipt construction.
`off` and `observe` retain legacy prompts, hydration and resolution, with no endpoint injection.

This is a small follow-up to PR #45's pinned identity baseline, not the larger signed-assertion or
selective-provenance proposals. Historical forks and any historical summary contamination remain
separate. Typed-scalar/event and lifecycle semantic interpretation are unchanged and do not provide
independent proof that a model's fact is true or correctly attributed.

**Persisting the canonical node.** Graphiti saves a resolved node with `SET n = $entity_data`,
which REPLACES the property map. The bypass therefore commits the STORED canonical node when one
exists, and only falls back to the extracted node on a genuine `NodeNotFoundError`. A transient
driver error -- or a missing driver, which is the same failure through a different door -- must
fail the (retryable) episode rather than degrade into a sparse overwrite that erases markers,
provenance, flags and summary. On creation the extracted node is stamped with
`is_self`, `entity_role` and the logical namespace, because the generic ingest metadata stamp
supplies none of them.

**Canonical candidate isolation.** In `enforce`, an undeclared node cannot reach canonical self
through the ordinary resolver either. A searchable extracted node already carrying canonical
UUID/markers is refused before search. Candidate lists are then filtered (including
`existing_nodes_override`) to remove the active namespace's deterministic self UUID and every
structurally marked self node. Without that second fence, endpoint closure could retain an
ordinary entity named `user` and Graphiti's unique-exact branch could silently grant it canonical
authority despite the binder declining it. Both the declared extracted node and a stored
canonical node must also match the logical namespace's physical `group_id`; cross-group reuse is
a retryable failure.

**Canonical merge immunity.** Correlation must not undo a correct resolver result. The shared
merge-ineligibility predicate treats either `is_self=true` or case-normalized
`entity_role='self'` as a hard veto, so classifier checks and direct repository callers agree. The
final mutation statement repeats both marker predicates to close the preflight-to-write race, and
the rule applies whether canonical self is proposed as survivor or absorbed node.

**Rollout.** `canonical_self_binding_mode` (`MENHIR_CANONICAL_SELF_BINDING_MODE`) is
`off | observe | enforce`, default `off`. Unrecognized values fall back to `off`.
Observe never applies a production declaration and carries only a declaration-presence bit rather
than the opaque producer-supplied node identifier. `off` and `observe` do not apply canonical
candidate isolation, and real observe extraction does not receive a subject marker because that
would change its prompt. This preserves exact pre-change behavior and non-mutating diagnostics,
but means observe cannot forecast marker compliance. For this single-owner service, activation is
gated by the production-model corpus against the exact release image plus the post-deploy synthetic
canary; a discarded shadow extractor is built only if either exposes a concrete need.
Telemetry emits only the closed source kinds `user`/`manual`; every other caller-controlled source
string is reported as `other`.

**Consolidation is not a runtime operation.** `ensure_self_entity` creates or updates only the
canonical target; pre-existing forks are reported as `SELF_FORKS_REQUIRE_MIGRATION` and never
absorbed. The former `_absorb_self_entity_forks` bulk-rewired and `DETACH DELETE`d forks as a side
effect of an ordinary write, and dropped fork-to-canonical edges as "split artifacts"; it has been
removed, and its Cypher must not be revived as a migration template.

### Turn-evidence capture (ADR 0001)

Concept id: `runtime.turn_evidence_capture`

A separate, selective evidence path that feeds the Phase 3 personal-memory consolidation with real
user-authored input (distinct from the curated-memory ingest above). See
`.agent/adr/0001-conversation-turn-capture-surface.md` and
`.agent/plans/turn-capture-claude-hook.md`.

```text
Claude Code UserPromptSubmit (scripts/hooks/menhir_turn_evidence.py)
  -> deterministic, LLM-free triage: store only candidate prompts (number/money/possession/
     preference/decision/correction); drop boring ones. The MODEL never decides what is captured.
  -> POST /api/turn-evidence (agent tier), idempotent on turn_key
  -> :TurnEvidence {role:'user', declarant:'user', triage_reason[], ...}   (NOT :Entity/:Episodic)
  -> Phase 3 (consolidate_personal_memory) prefers user :TurnEvidence over the legacy user:-prefix
     Episodic path; perception -> fold_algebra -> View
  -> raw :TurnEvidence never enters normal recall; only derived Views do
```

Key rules: capture is selective (not transcript logging); the declarant is captured by the
lifecycle hook, never inferred from prose; the hook is stdlib-only, non-blocking (Menhir down =>
log + exit 0), and silent. Debug visibility: `perception_report.build_phase3_report` /
`format_phase3_report` render a "TurnEvidence Capture" section (totals, triage counts,
`phase3_records_selected`). Live hooks use server receive time as world time. Replay/import
producers may additionally supply `occurred_at`; scalar validity and evidence-projection reference
time use it, while dirty discovery and cursors continue to use server `recorded_at`.

## External Dependencies

Concept id: `runtime.dependencies`

- Neo4j endpoint:
  - `NEO4J_URI`, `NEO4J_DATABASE`, `NEO4J_USER`, `NEO4J_PASSWORD`
- local OpenAI-compatible endpoint settings:
  - `LLAMA_BASE_URL`, `LLAMA_API_KEY`
  - `LLAMA_CHAT_MODEL`, `LLAMA_EMBED_MODEL`
- direct OpenAI settings:
  - `OPENAI_API_KEY`, `OPENAI_CHAT_MODEL`, `OPENAI_EMBED_MODEL` (there is no `OPENAI_BASE_URL` -- not read anywhere; SSOT-07)
- Graphiti-specific backend selection:
  - `GRAPHITI_LLM_PROVIDER` (aliases: `MEMORY_GRAPHITI_PROVIDER`, `GRAPHITI_PROVIDER`) -- selects the provider only; there is no separate `GRAPHITI_LLM_BASE_URL`/`GRAPHITI_LLM_API_KEY`/`GRAPHITI_LLM_CHAT_MODEL` (endpoint/key/model come from the selected provider's own settings above, e.g. `OPENAI_*` or `LOCAL_LLM_*`/`LLAMA_*`)
  - `GRAPHITI_EMBED_PROVIDER`, `GRAPHITI_RERANKER_PROVIDER` (each inherits `GRAPHITI_LLM_PROVIDER` when unset) -- likewise no separate `GRAPHITI_EMBED_BASE_URL`/`GRAPHITI_EMBED_API_KEY`/`GRAPHITI_EMBED_MODEL`
- Local model endpoints are plain OpenAI-compatible URLs (`LOCAL_LLM_BASE_URL`, `LOCAL_LLM_EMBED_BASE_URL`). Menhir does not start, wake, queue, or keep alive a model process; the operator's serving layer (llama.cpp, Ollama, LM Studio, vLLM, or a proxy in front of them) owns that. The former `cth.mcp.scheduler` client was removed on the `launch-readiness` branch (2026-09-14).
- Langfuse (optional observability):
  - `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`
  - when configured, both direct `LLMAdapter` calls and Graphiti's OpenAI-compatible clients are traced

## Storage

Concept id: `runtime.storage`

Primary storage is Neo4j.

- Graph nodes/edges are managed through Graphiti abstractions + `MemoryGraphAdapter` policy layer.
- Schema extensions and property contracts are tracked in `data_models.md`.
- **Before modeling a new feature**, read `model.primitives` in `data_models.md`. Four
  general rules govern how objects, subordinates, declarations and locators relate;
  they are not specific to todos or artifacts, and rediscovering them per feature is
  how duplicate vocabulary gets introduced.
- Graphiti prompt JSON serialization handles Neo4j temporal values natively in the fork
  (`graphiti_core.prompts.prompt_helpers.to_prompt_json`).

### Work-artifact corpus reconciliation

Concept id: `runtime.storage`

File state and semantic state have different authorities, and the seam between them is three
modules with no overlap:

- `domain/artifact_reconciliation.py` — pure. Route table, raw-byte hashing, authored-metadata
  reader, and the match planner that turns "what is on disk" plus "what the graph holds" into
  actions. No Neo4j, no filesystem, no Git, which is what makes the whole match matrix testable
  offline.
- `infrastructure/artifact_corpus_scanner.py` — reads files and asks Git. Produces entries; decides
  nothing.
- `services/artifact_reconciliation_service.py` — the single corpus collector, used by
  `menhir artifacts` (audit / validate / reconcile), the `audit_artifact_corpus` MCP tool, and the
  startup recovery pass. `scripts/migrate_work_artifacts.py` is now a thin wrapper over it rather
  than a second collector, which is the drift that caused the corpus split it repairs.

Audit is read-only. Apply re-derives the plan and refuses unless the caller supplies the digest of
the ledger they approved, so an approved plan cannot be applied to a state it was not approved
against. Detectors may relocate and refresh sources; lifecycle, supersession, retyping and
relationships stay behind explicit MCP operations.

Each graph repository has one `ArtifactReconciliationCursor` containing the last commit reached by
a clean apply. Audit uses that cursor as its default Git rename-evidence base and exposes both the
stored cursor and selected base in the digest-bound report. `--from-commit` overrides evidence only.
Apply compares the stored cursor again before writing and advances it with compare-and-set only when
there are no conflicts or skipped writes and Git supplied an observed commit.
If Git cannot evaluate the selected cursor-to-HEAD interval, audit marks the evidence base invalid
and apply refuses before artifact mutation; zero rename records are not treated as proof that no
rename occurred.

An authored UUID may identify a `WorkArtifact` that exists without an embodiment. Audit reads those
semantic identities separately from source snapshots and proposes `ATTACH_SOURCE`, not
`REGISTER_ARTIFACT`. The conditional write creates only `ArtifactSource` plus `EMBODIED_IN`; graph
type disagreement, an existing source, or a claimed locator refuses without changing semantic
artifact properties.

Sources with no repository identity are queried separately and only when relevant to the scanned
paths or declared artifact UUIDs. They participate in the digest and collision checks but never in
path- or hash-based automatic matching. A document-declared owner UUID produces the explicit
`ADOPT_SOURCE_REPOSITORY` action; otherwise audit emits `UNSCOPED_SOURCE_REPOSITORY`. Apply assigns
the repository through the same conditional source relocation used for normal moves, preserving the
source node and refusing a stale locator, stale integrity, or newly occupied destination.

Operational sidecar storage:

- MCP/server telemetry is persisted in SQLite at `<workspace_root>/.agent/mcp_telemetry.db` by default (resolved by `infrastructure/paths.py` from the workspace root, not a hardcoded project path)
- this SQLite file is the first place to inspect when estimating real usage, queue pressure, failure rates, and likely LLM cost
- `mcp_events` records operation timings plus serialized input/result sizes
- `failure_events` records structured enrichment/scheduler failures
- `episode_task_events` records per-episode LLM task events (phase, kind, model, endpoint, episode task id) and is now populated directly from ingest-side Graphiti LLM usage instrumentation
- `llm_usage_events` records one terminal row per instrumented provider-client call, correlated by
  `call_id`. It preserves provider-reported input, output, total, cached-input, and reasoning-output
  tokens plus the raw usage payload, duration, operation, endpoint, model, run, and episode. Counts
  are never estimated; completed calls without provider usage remain explicitly measurable as
  `missing_usage_calls` in aggregates.
- async OpenAI-compatible chat/response/embedding calls, synchronous scalar
  chat, and synchronous View embedding all use the same instrumentation boundary. An
  episode-scoped callback attaches ingest provenance; a process-wide fallback captures scheduler
  and maintenance calls without double-writing episode calls.
- token telemetry is the durable usage source. Monetary cost remains a derived report concern so
  historical token evidence is not rewritten when provider price schedules change.
- debug/lifecycle traces now persist to a dedicated `lifecycle_events` stream in the same SQLite sidecar so MCP boot, runtime init, queue transitions, and pre/post Graphiti call boundaries can be inspected without relying on transient stderr logs
- nothing writes the `recall_lab_runs` and `extraction_lab_runs` tables any more. The first start of
  0.4 deletes the history older versions saved (#895).
- startup reconciliation now recovers orphaned/stale `ENRICHING` rows before normal queue resume, but rows that have already exhausted retry budget are failed instead of being recycled into dead `PENDING`
- graceful MCP runtime shutdown now releases any `ENRICHING` rows owned by the current worker, again failing exhausted rows instead of requeueing work that no worker can claim
- `failure_events` now distinguish malformed Graphiti output (`graphiti_invalid_output`, manual review) from oversized preflight rejection (`graphiti_preflight_rejected`, terminal), so retry sweeps stop wasting budget on those cases

## Roadmap State

Concept id: `runtime.roadmap`

The project is in **post-v1 hardening** mode (M0-M7 complete):

- Keep API and policy surface intentionally narrow.
- Scoring, lifecycle, consolidation, conflict governance, and ops hardening are all complete.
- Defer post-v1 automation and full traversal-query language until base behavior is stable.
- MCP server is live with deferred enrichment, SQLite telemetry, maintenance scheduler, circuit breakers, LLM budget caps, context builder, and embedding cache.
- Current focus is follow-on hardening and operator ergonomics: replay tooling, richer runbooks, metrics/SLO visibility, capacity controls, and larger-scale validation.

### Scoped preferences (#1747)

`add_preference` queues a normal memory. Scanner proposals enter through `add_candidate` and
require review. Recall looks up scope for the final ranked hits and source episodes in one batch.
A preference from another project is context only. Noticing telemetry remains separate.

### Lean proof publication (#1880, #1881)

The scanner fingerprints declaration source and module preamble. Single-step publication compares stored declarations even if the mtime is unchanged. Folder publication includes fingerprints in folder digests. An unchanged Lean symbol keeps its identity. A changed source loses outgoing proof evidence in the symbol transaction. A removed endpoint marks dependent callers pending. Only a trusted caller supplies compiled evidence to structure_proofs.publish_compiled_proofs. Use read_compiled_proof for freshness checks, including during incomplete publication. See tests/fixtures/lean_rescan for the opt-in Neo4j regression.

### Bulk Lean proof refresh

Use structure_proof_bulk.refresh_bulk with an independently checked Manifest, source revision, export revision, graph-issued scan generation and trusted artifact SHA-256. Supply a repeatable source factory ordered strictly by symbol structure path, including sources with no targets. The preflight checks the complete input. An incremental digest also checks each batch before commit. The budget counts both sources and links. A transaction always contains a complete source, and missing source hashes or targets roll it back. The replacement owns local PROOF_USES with optional in_statement only. It leaves STATEMENT_USES alone and rejects external or unrecognized proof edge properties.

The writer registers and renews the structural writer slot, then checks claim, generation and ownership inside each transaction. While proof_loading is present, read_compiled_proof returns no usable proof answers. Raw Cypher can see intermediate batches. Normal knowledge reads remain available. On interruption, replay the same complete stream from the beginning. A changed stream needs a new completed scan. A retry takes a new token and fences off older attempts. A different revision yields projected evidence without verified targets. A trusted caller remains responsible for validating the export and source checkout.

### Selective repair of a published Lean artifact

Use `structure_proof_bulk.repair_sources` for a bounded set of declarations that need replay from an existing bulk publication. A trusted caller supplies the same complete manifest, revisions and artifact as the original load, plus the requested structure paths and latest completed scan generation. The function checks the whole ordered stream once, captures the selected rows, and submits them in one transaction. Its result counts source rows and target pairs submitted, including unchanged pairs. Include a source with no targets to remove its last obsolete link.

The writer checks the worktree claim, scan generation, active artifact and source hashes. An incomplete load blocks repairs. A repair keeps the original artifact generation so unrelated results remain usable and projected evidence stays projected. Split oversized selections. Use a full refresh for a new artifact or changed manifest. This reduces database writes while input validation still scales with the entire manifest.
