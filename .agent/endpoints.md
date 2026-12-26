# MCP Endpoints / Tools: menhir

Do not preload this entire file by default. Start with `README.md` and `concept-ids.md`, then open only the
tool or resource section you need.

## Quick Index

`recall_memories`, `build_context`, REST `/recall` and `/context`, and canonical backend calls accept
`include_warden_status=false`. Set true for detailed configured/applied guard names, execution state
(disabled/not_run/computed_not_applied/applied/partial/failed), counts and metadata gaps. This option
controls output only, independent of `trace`; it does not activate guards or alter ranked admissions.
Default recall omits the detail. A brief `warden_notice` survives compact/full MCP and REST when
configured checks fail, are unapplied, or have incomplete metadata/verdict/pending coverage. Context
reserves that notice before ranked memories; if it cannot fit, those memories are omitted. Requested
context detail shares the budget and can be omitted with truncation. Recall Lab requests the detail
for its execution/configuration panel. `recall_context_memories` reports `relevant_warden_status` only
on request and keeps `relevant_warden_notice`; its recent bootstrap rows are outside Warden checking.

Ranked recall returns verifier review state through REST and compact/full MCP: flagged results
include `needs_review`, `review_reason`, `review_flagged_at`, and `review_advisory`. `build_context`
renders an instruction to verify the source before asserting flagged prose as current truth, packed
atomically with the memory. This is an advisory; ranking and content are unchanged. Raw source-memory
sections and independent authority layers do not inherit Entity review flags.
Linked ranked memories include `verifier_evidence` in full MCP/REST and, when nonempty, compact MCP.
Context packs each register observation, absolute successful-verification time, and latest probe
status/time with the memory. Failed/unavailable probes retain earlier successful evidence; legacy
probe state is unknown. An observation verifies the register value, not the memory prose, and has
no automatic freshness cutoff or ranking effect.

- Need ingest / queueing tools: read `mcp.tool.add_memory`, `mcp.tool.add_memory_and_track`, `mcp.tool.get_enrichment_status`, and `mcp.tool.list_enrichment_queue`
- Need troubleshooting tools: read `mcp.tool.watch_enrichment`, `mcp.tool.get_episode_trace`, and `mcp.tool.repair_stale_enrichment`
- Need recall / memory tools: read `mcp.tool.read_flagged_memories`, `mcp.tool.recall_context_memories`, and `mcp.tool.recall_memories`
- Need operator / repair tools: read `mcp.tool.list_conflicts`, `mcp.tool.resolve_conflict`, and `mcp.tool.force_scheduler_takeover`
- Need TODO / task tools: read `mcp.tool.add_todo`, `mcp.tool.list_todos`, and `mcp.tool.close_todo`
- Need artifact corpus parity or a source move: read `mcp.tool.audit_artifact_corpus` and `mcp.tool.relocate_artifact_source`
- Need session identity / elapsed time: read `mcp.tool.get_client_context`
- Need project file/import/test graph: read `mcp.tool.query_structure`
- Need lightweight inspection: jump to `mcp.resource.system.*` or `mcp.resource.memory.*`

This server exposes Model Context Protocol (MCP) tools and resources for memory management and recall.

## Surface Boundaries

Use this file for MCP tool/resource contracts and the Explorer HTTP surface that shares the same server.

Do not treat it as the source of truth for every HTTP surface. The runtime now has three distinct access layers:

- Explorer HTTP (benchmark task inspection). Every `/explorer` data route returns 403 to a client with
  a tool allowlist or a namespace pin. Direct loopback requests are the exception: the server does
  not read client identity on them, even when a token is sent. An SSH tunnel to the port counts as
  direct loopback, and so does a local proxy that sends a loopback Host and no `X-Forwarded-For`,
  `X-Real-IP` or `Forwarded` header:
  - `/explorer/recall-lab/bench-runs` — HTML list of discovered LME benchmark runs
  - `/explorer/recall-lab/bench-runs/{run_id}` — HTML run detail with task list and arm scores
  - `/explorer/recall-lab/bench-runs/{run_id}/tasks/{namespace}` — HTML task detail with evidence,
    assertions, views, scores, and derivation classification
  - `/explorer/api/recall-lab/bench-runs` — JSON list of runs
  - `/explorer/api/recall-lab/bench-runs/{run_id}` — JSON run detail
  - `/explorer/api/recall-lab/bench-runs/{run_id}/tasks/{namespace}` — JSON task detail
  - Contract: `bench-inspection/v1` returned in every API response.
  - Non-active runs show artifact-only warnings; only the configured active run (`MENHIR_BENCH_ACTIVE_RUN_ID`)
    attempts live graph queries.
  - All text-carrying fields pass through the same Explorer reveal/redaction policy.
  - Catalog reads from `MENHIR_BENCH_RESULTS_ROOT` (required; fail closed when absent). When unset the
    catalog is `is_configured=False` and the list page shows a configuration warning.

Public REST:
  - `/api/health`
  - `/api/ready`
  - `/api/stats`
  - `POST /api/recall` — ranked memories plus structured scalar authority. Each result includes
    `temporal_facts`; `valid_at`/`invalid_at` are source/world time, while
    `created_at`/`expired_at` are Menhir belief time. Up to two superseded facts are included by
    default, after the current ones and only in slots those leave free. Set `include_invalidated=true`
    when a consumer needs all superseded source-time evidence for previous/later/changed comparisons;
    this enriches already-selected memories and does not add invalidated candidates. A result or a
    source memory whose text states a value that has changed since carries `changed_values`
    (`subject`, `name`, `old_value`, `old_date`, `new_value`, `new_date`, `rank`; at most three
    changes per recall, the ones closest to the question), and the fact that states it carries
    `later_value` (`rare coins owned: later 37`). Both are absent otherwise, and for an `as_of` question. A recall
    without a namespace labels only values of the default one, like the scalar verdicts.
    `MENHIR_RECALL_CHANGE_LABELS_ENABLED=false` returns the output from before. When event-history authority
    is enabled (default off) and a namespace is present, may also attach `event_authority_layer` (removed 2026-10-28) (a
    structured first-person latest/predecessor verdict; see the Event-history surface section below).
  - `/api/turn-evidence` (agent tier) — selective `:TurnEvidence` capture (ADR 0001); see `data_models.md` and `architecture.md`. A write an erase forbids answers 410 (`code: erased`, never retry) or, while the erase runs, 503 with `Retry-After: 5` (`code: erase_in_progress`); both carry a `reason` (ADR 0028)
  - `POST /api/phase3/run` (agent tier) — run one personal-memory View consolidation pass over an explicit namespace (real LLM, all bias guards on); black-box surface for the `archolith-bench menhir-phase3` benchmark. When event history is enabled (default off), also runs event consolidation over an independent `:EventConsolidationWatermark` cursor and reports bounded Phase-3 event metrics (`event_namespaces_processed`, `event_namespaces_failed`, `event_assertions_recorded`, `event_assertions_created`, `event_views_rebuilt`, `event_llm_calls`). The response also reports effective `counter_enabled`, lane-specific `scalar_llm_calls`, and `event_dirty_after` (null when events are off; otherwise a one-row read beyond the event watermark). A processed namespace count alone does not prove that all event pages completed.
  - `GET /api/phase3/status` (readonly) — scalar-dirty flag (scalar turns left past the cursor at the configured perceiver version; false when the scalar lane is off) + `:TurnEvidence` count
  - `GET /api/views` (readonly) — current counter Views (each with value `history`/`superseded`) and `subject='perception'` abstention receipts, split
  - `POST /api/phase3/reset` (agent tier) — tear down a throwaway namespace: graphiti partition (Views + watermark) PLUS namespace-keyed `:TurnEvidence`; refuses the default/shared namespace. The reply carries `op_id` when the reset has its own erase id
  - public memory endpoints. `POST /api/memory` takes an optional `role` (`user`, `assistant`, `tool`, `agent`, `system`, matched exactly; anything else is a 422, or a 400 through the internal backend bridge) naming the speaker of `episode`. Menhir never infers the speaker from the text, so a `user:` prefix grants nothing; a grounded episode takes its role from its turn evidence (#271). A namespace that cannot be a graphiti group id (a dot, surrounding spaces) or a non-blank `occurred_at` that is not ISO-8601 is a 400, whatever the role or `store_only`. The MCP `add_memory` and `add_memory_and_track` tools take the same `role` (an invalid value is refused with a `Cannot store memory` message before any write).
- Internal backend transport:
  - `/api/internal/backend/*`
  - used by `BackendClient`
  - not part of the public OpenAPI contract
- Remote MCP over HTTP:
  - tool-only
  - narrower than stdio MCP by design
  - every tool descriptor includes a title, input schema, reviewed MCP safety annotations, and a
    minimum OAuth `securitySchemes` scope (`menhir:read`, `menhir:write`, or `menhir:admin`)
  - an OAuth invocation-tier denial returns `isError=true` with
    `_meta["mcp/www_authenticate"]`; tenancy, allowlist, and domain refusals do not

Practical rule:

- use `endpoints.md` for MCP tools/resources
- use `architecture.md` plus `workflows/backend-first-mcp.md` for public REST, internal backend transport, and remote-vs-stdio boundary decisions

## Event-history surface: no dedicated endpoint

> **2026-10-28: removed.** The event-history lane and its recall authority were removed (#399 bucket 3: neutral A/B, and fail-closed authority regressed). The code is on `archive/event-history-2026-10-28`. This section is kept as history and doesn't describe current behavior.

There is **NO dedicated event-history endpoint, tool, resource, or response contract** for Event
History Phases 1–5 at `370eff1`. The landed code (`domain/event_history.py`,
`infrastructure/typed_event_repository.py`, `infrastructure/view_query_repository.py` event-lane
methods, `services/event_history_service.py`, `services/event_history_perception.py`,
`services/event_consolidation.py`, `services/event_history_recall.py`,
`services/event_history_authority.py`) is reachable only through `MemoryGraphAdapter` delegates and
the existing, default-off recall/phase3 surfaces. There is no consumer-facing way to query event
histories or verdicts directly.

Event history is **default off** — no dedicated endpoint and no default enablement. When enabled, the
event surface rides existing transports rather than adding new ones:

- **Recall authority (default off):** when `personal_memory_event_history_authority_enabled` is true
  AND a namespace is present, `POST /api/recall` may attach `event_authority_layer` (a structured
  first-person latest/predecessor `EventAuthorityVerdict`, separate from `authority_layer`); the MCP
  `recall_memories` tool and the `ContextBuilderService` context block carry the same field. When off
  (the default) the field is absent, preserving flag-off wire output.
- **Consolidation / phase3 run (default off):** when `personal_memory_event_history_enabled` is true,
  the scheduled personal-memory job and the manual `POST /api/phase3/run` run event consolidation over
  an independent `:EventConsolidationWatermark` cursor and report bounded Phase-3 event metrics
  (`event_history_enabled`, `event_namespaces_processed`, `event_namespaces_failed`,
  `event_assertions_recorded`, `event_assertions_created`, `event_views_rebuilt`, `event_llm_calls`).

Do not mistake the adapter-only seam or these default-off transport attachments for product
enablement: there is no dedicated event-history consumer surface today.

## Authentication (HTTP API)

`BearerAuthMiddleware` (`src/menhir/api/auth.py`) guards every `/api/*`, `/mcp/*`, and
`/mcp-http` request except the exempt paths `/api/health` and `/api/ready`.

Token tiers (sent as `Authorization: Bearer <key>`):

| Env var | Tier | Notes |
|---------|------|-------|
| `MENHIR_OPERATOR_KEY` | `operator` | full access (Claude, Codex, human operator) |
| `MENHIR_AGENT_KEY` | `agent` | scoped agent access (Qwen, Gemini, Reasonix) |
| `MENHIR_READONLY_KEY` | `readonly` | dashboards / read integrations |
| `MENHIR_API_KEY` | — | **back-compat alias for the operator key**: if `MENHIR_OPERATOR_KEY` is unset, `MENHIR_API_KEY` becomes the operator token. If both are set, `MENHIR_OPERATOR_KEY` wins. |

Behaviors that surprise callers:

- **No keys set => auth disabled.** If none of operator/agent/readonly (or the api_key
  alias) is configured, the middleware passes every request through (local dev mode).
  This is how a throwaway/benchmark instance runs unauthenticated.
- **Keys are read from the process environment**, not only `.env`. On this workstation the
  real keys live in the **Windows user environment**, so an empty `.env` (or `ENV_FILE`
  pointing at an empty file) does **not** clear them — you must export the key vars empty
  to disable auth for a local instance.
- **`/mcp/` and `/mcp-http`** also accept the key via `?api_key=` query param (for
  connectors that cannot set headers); it is stripped from the scope after validation.
- Invalid/missing token on a protected path returns `401 {"code": "unauthorized"}`.
- **`tools/list` is scoped to the caller's tier** (`TierFilteredFastMCP` in
  `src/menhir/api/mcp_remote.py`): `readonly` sees 29 tools, `agent` 49, `operator` all 78.
  Invocation was already gated in `contracts.py`; filtering the advertised catalog too is
  defense in depth, and it stops small models from spending prompt budget on — and
  mis-selecting from — tools they cannot invoke. An **empty** tier (local stdio trust,
  CT-002; or no-auth loopback) is deliberately **not** filtered, matching the invocation gate.
  The remote surface uses the MCP SDK's `FastMCP` (`mcp.server.fastmcp`), which has no
  tool-transform hook, so the gateway's pinning in `mcp/server.py` is reimplemented here as
  **tool-search mode**: `tools/list` returns the pinned tools (`ALWAYS_VISIBLE_TOOLS`) plus
  `search_tools` and `call_tool`. Off by default; on per request with the
  `X-Menhir-Tool-Search: 1` header or `?tool_search=1`, or server-wide with
  `MENHIR_REMOTE_TOOL_SEARCH=1` (header, then query, then env). Search and `call_tool` run over
  the same tier- and allowlist-filtered catalog as `tools/list`, and `BaseTool.execute` still
  gates the call. Direct `tools/call` of an unlisted but permitted tool keeps working.

### Production client policy (OAuth)

In production, each OAuth `client_id` must appear in the digest-bound client policy
(`MENHIR_CLIENT_POLICY_PATH` + `MENHIR_CLIENT_POLICY_DIGEST`, loaded by
`src/menhir/api/client_policy.py`). The policy fixes the client's exact scopes, its
`maximum_tier`, and its tool allowlist. Versions 1 and 2 spell the allowlist out as
`allowed_tools`/`denied_tools`. Version 3 builds it from named tool profiles
(`src/menhir/mcp/tool_profiles.py`, mirrored in `mcp-tools.yaml`):

| Profile | What it covers |
|---------|----------------|
| `core` | recall, context, structure, provenance, `add_memory`, `add_preference`, everyday todos |
| `curate` | flagging, promotion, deletion, candidates, conflicts, artifacts, todo lifecycle, ingest |
| `operate` | stats, entropy, enrichment and scheduler control |
| `admin` | `list_clients`, `mint_client`, `revoke_client`, `delete_namespace` |

A v3 client lists `profiles`, plus optional `allow` and `deny` tool names. Resolution:

- Profile tools above the client's `maximum_tier` are left out and logged at INFO. An
  explicit `allow` above the tier fails the load.
- The policy's top-level `profile_catalog` pins the catalog version it was written for.
  Tools added to a profile in a later catalog are withheld from it and logged as a WARNING;
  startup continues. A policy pinned to a catalog newer than the build fails the load.
- A v3 client's `scopes` must equal its tier's: readonly `menhir:read`, agent adds
  `menhir:write`, operator adds `menhir:admin`.

The `access_contract.products` map is the deployment's own: any product names, each with
a role of `readonly`, `agent` or `operator` (v2 allows only `agent` and `operator`). Every
client of a product must sit at that tier, and in v3 a product client never resolves an
`admin` tool. Clients outside any product, such as an operator CLI, may hold `admin`.

Changing a client's tier changes its scopes, so the client must reauthorize: refresh
tokens carry the old scopes and are refused. Changing only its tools takes effect once the
server restarts with the new policy, and existing tokens keep working.

When a build adds MCP tools, a v1/v2 policy fails startup until every client decides them.
`scripts/update_client_policy.py <policy>` prints what it would add (operator: allowed
unless operator-denied; agent: allowed only if in the agent set; readonly: denied) and the
new `MENHIR_CLIENT_POLICY_DIGEST`; `--out <file>` writes it after loading it as startup
does. For v3, `--profile-catalog N` re-pins the catalog so newer profile tools are granted.
Deploy the new file and the new digest together.

Agent Smith client-metadata documents advertise the scopes the policy gives that client,
falling back to the built-in table when the client is not in the policy.

Throwaway/benchmark recipe (unauthenticated, local only):

```bash
export ENV_FILE=/path/to/empty.env   # don't load the real .env
export MENHIR_OPERATOR_KEY="" MENHIR_AGENT_KEY="" MENHIR_READONLY_KEY="" MENHIR_API_KEY="" # gitleaks:allow — deliberately empty
# -> BearerAuthMiddleware disables; bind to 127.0.0.1 only.
```

## Tools

Group ids: `mcp.group.ingest`, `mcp.group.processing`, `mcp.group.conflicts`, `mcp.group.recall`, `mcp.group.operator`, `mcp.group.context`, `mcp.group.stats`, `mcp.group.todos`, `mcp.group.structure`

### `add_preference`
Concept id: `mcp.tool.add_preference`

Save a lasting instruction as an ordinary preference. Requires write access, core catalog 10.
Supply `text` and `applies_to` (general, project, situation or unknown). Include the indexed
`project` where observed and a `situation` only for a conditional rule. Set `explicit=true`
only when `user_statement` quotes a scope the user actually specified. Use this for corrections too.
An unmatched project is unknown. A repeat in two distinct indexed projects can generalize
identical wording within one `namespace`. This never creates a startup pin.

When calling `recall_memories`, pass `file_context_project` even without a file to check applicability.
Read `preference_scope` on both ranked and source hits. If `applies_here` is false, treat the
preference as context only. Check any situation against the current task.

### `add_memory`
Concept id: `mcp.tool.add_memory`

Queue a memory for enrichment. Use this to remember facts, preferences, decisions, or anything worth keeping.
- **`text`** (str): The memory content to store. Be specific and self-contained. **Canonical key** — use this in new code.
- **`content`** (str, optional): Alias for `text`. Accepted for backward compatibility. Precedence: `text` > `content`.
- **`summary`** (str, optional): Alias for `text`. Accepted for backward compatibility. Precedence: `text` > `content` > `summary`.
- **`source`** (str, optional): Where this memory came from (default: `claude-code`).
- **`diff`** (str, optional): Git diff to attach as code-change context. Pass `git diff HEAD` or `git show <hash>` output after a commit so Graphiti can reason about what changed alongside the memory text. Ideal for refactors, bug fixes, and feature additions where the code change is inseparable from the decision. Very large diffs are truncated before Graphiti extraction.
- **`flagged`** (bool, optional): Permanent retention. **USER-ONLY — never set this unless the user
  explicitly asked in this session.** See the warning under `flag_memory`; the flag propagates to
  every entity extracted from the episode, including pre-existing shared ones. Default `false`.
- **`role`** (str, optional): Speaker of `text`, exactly one of `user`, `assistant`, `tool`, `agent`, `system`. Same contract as `POST /api/memory` `role`; a matching linked turn evidence overrides it. An invalid value returns `Cannot store memory: invalid role ...` and nothing is written. Checked on every path, but has no effect for `type="TEMPORAL"` with `valid_at` (no extraction).
- Response now appends a one-line queue snapshot: `queue_depth`, current `active_enriching` count, and scheduler state.

### `add_memory_and_track`
Concept id: `mcp.tool.add_memory_and_track`

Queue one memory and return enrichment status updates until `READY`, `FAILED`, or timeout.
- **`text`** (str): Memory content to ingest.
- **`source`** (str, optional): Source provenance label.
- **`diff`** (str, optional): Optional git diff attached to the episode as change context.
- **`timeout_s`** (float, optional): Max seconds to wait for completion (default: 60).
- **`poll_interval_s`** (float, optional): Status polling interval in seconds (default: 1).
- **`role`** (str, optional): Speaker of `text`, exactly one of `user`, `assistant`, `tool`, `agent`, `system`. Same contract as `POST /api/memory` `role`; a matching linked turn evidence overrides it. An invalid value returns `Cannot store memory: invalid role ...` and nothing is written.
- Output includes stage/progress/step telemetry plus live LLM task counters (`attempt` and `total`).
- Output begins with `queued_summary` so callers can see queue depth, active enrichment count, and scheduler state immediately after enqueue.
- Very large memories can now fail early with `episode_preflight_too_large` instead of spending retry budget inside Graphiti extraction.
- **`diff`** (str, optional): Git diff to attach as code-change context — same semantics as `add_memory`. Use when you want live enrichment tracking alongside the code change that motivated the memory.
- Diffs are appended to the episode body with a separator before Graphiti extraction; very large diffs are truncated before send.

### Staging structural observations

The operator tools `begin_project_observation`, `put_project_observation_chunk`,
`get_project_observation_status`, `abort_project_observation` and
`apply_project_observation` use the snapshot receive gate and separate staging
storage. Begin negotiates schema 1 before the client sends bytes, and now
requires `host_label`, `root_path` and `scan_started_at` (positive integer,
Unix nanoseconds), with optional `name` defaulting to the last component of
`root_path`; the envelope is validated before anything is reserved. The server
binds the handle to the authenticated caller. VALIDATED confirms the sealed JSON
passed schema and digest checks; validation alone does not publish — the
project key only groups uploads for quotas.

An observation is at most 32 MB. When a client's scan encodes to more, it rescans under a lower
symbol cap and sends every file, import and test link with fewer functions, tests' first.

`apply_project_observation` takes `upload_id` (operator tier) and applies a
validated, sealed observation to the structure graph without reading the client
checkout. It is idempotent per upload: repeating the call returns the stored
outcome without applying again, and the staged bytes are dropped once a verdict
is stored. Refusal codes: `observation.unhosted` (repository not hosted),
`observation.stale_order`, `observation.name_owned`, `observation.stale_scan`,
`observation.frozen`, `observation.invalid`, `observation.not_validated` (no
validated sealed upload with an envelope) and `observation.apply_in_progress`
(a concurrent apply holds the upload). Ordering is never-backwards: an applied
observation records its `scan_started_at` as the identity's
`last_observation_at`, and a later apply not after the stored value is refused
(`StaleObservation`, surfaced as `observation.stale_order`); local ingest passes
no observation time. An applied project has identity host
`remote:<host_label>`: the structure watcher skips it (status `remote`), as do
the background symbol rescan and Beacon evidence capture, and local ingest
refuses it — it is updated only by observation upload.
See [remote sync](../docs/post-install.md#send-structural-metadata-only).

### `ingest_project`
Concept id: `mcp.tool.ingest_project`

Scan a project directory and ingest its deterministic structure into the graph.
- **`path`** (str): Absolute path to the project root.
- **`name`** (str, optional): Project-name override.
- **`force`** (bool, optional): Re-scan even if the stored fingerprint matches.
- Writes structural entities and edges directly, then queues a best-effort semantic narrative episode for Graphiti extraction.
- Current parser quality is strongest for Python projects; dependency/import/endpoint detection for other stacks is heuristic and intentionally incomplete.

### `ingest_document`
Concept id: `mcp.tool.ingest_document`

Ingest a single document or text file into the memory graph.
- **`path`** (str): Absolute path to the file (.md, .txt, .rst, .adoc, or any text file).
- **`project`** (str, optional): Project/namespace label. Defaults to the parent directory name. Use the same value as the associated `ingest_project` call to co-locate the document with its project's structural graph.
- Creates a `structure_role: "document"` Entity node in Neo4j (queryable via `query_structure("documents", project=...)`).
- Queues the file content as a narrative episode for Graphiti semantic extraction (first 4000 chars).
- Content excerpt (first 2000 chars) is stored on the entity node for quick lookup.
- File path uniqueness: `structure_path` is the resolved absolute path, so two docs with the same name in different directories always produce separate nodes.

### `host_repository`
Concept id: `mcp.tool.host_repository`

Mark a remote repository as hosted (operator tier). See [hosted repositories](../docs/hosted-repositories.md).
- **`remote_url`** (str): Remote repository URL.

### `unhost_repository`
Concept id: `mcp.tool.unhost_repository`

Mark a hosted repository as no longer hosted (operator tier). See [hosted repositories](../docs/hosted-repositories.md).
- **`remote_url`** (str): Remote repository URL.

### `list_hosted_repositories`
Concept id: `mcp.tool.list_hosted_repositories`

List hosted repositories (readonly tier). See [hosted repositories](../docs/hosted-repositories.md).
- **`include_unhosted`** (bool, optional): Include repositories later unhosted (default false).

### `add_candidate`
Concept id: `mcp.tool.add_candidate`

Stage a low-trust memory/friction candidate for human review — not recalled until
approved with `review_candidate` (or the Explorer's candidate approval flow).
- For a suggested preference, use the scope fields from `add_preference` and send
  `source_projects` as a list of {project, sessions, inferred} records. Unknown projects are null.
  Session counts describe evidence. They never count as extra projects.
- **`content`** (str): The candidate content to stage for review.
- **`source`** (str): Source label for where this candidate originated.
- **`cluster_id`** (str): Cluster identifier for grouping related candidates.
- **`label`** (str): Human-readable label for this candidate.
- **`kind`** (str, optional): Type of candidate (default: `memory`).
- **`candidate_type`** (str, optional): Candidate classification (default: `other`).
- **`type`** (str, optional): Memory type (default: `SEMANTIC`).
- **`evidence_strength`** (str, optional): Strength of supporting evidence (default: `REPEATED`).
- **`distinct_sessions`** (int, optional): Number of distinct sessions providing evidence (default: 0).
- **`first_seen`** / **`last_seen`** (str, optional): ISO dates when first/last observed.
- **`notes`** (list[str], optional): Supporting notes or context.
- **`source_confidence`** (float, optional): Confidence level from 0.0 to 1.0 (default: 0.5).
- Returns confirmation with the candidate uuid, cluster_id, and review status.

### `list_candidates`
Concept id: `mcp.tool.list_candidates`

Read-only list of candidates awaiting review, newest activity first (#431).
- **`namespace`** (str, optional): Silo. Empty spans all, and each candidate shows its
  `namespace=`. A pinned client always gets its own silo.
- **`limit`** (int, optional): Max rows (default 20, clamped to 1..100).
- **`source`** (str, optional): Filter on the `add_candidate` source label.
- Each candidate shows uuid, label, kind, type, source, evidence, sessions, last seen, a
  content excerpt and up to three notes. The list opens with a line marking its text as
  unreviewed and untrusted.

### `review_candidate`
Concept id: `mcp.tool.review_candidate`

Approve or reject one candidate (operator tier, #431).
- **`uuid`** (str): The candidate's uuid.
- **`decision`** (str): `approve` or `reject`.
- **`namespace`** (str, optional): Silo. A candidate that exists in another silo is refused;
  the backend write is scoped in the same statement, so the read is never the authority.
- `approve` embeds the candidate's name (candidates are written without `name_embedding`, the
  property vector recall reads) and writes it with the `PERSISTENT` flip in one statement,
  then runs the contradiction check consolidation uses. The embed (bounded at 30 s) and the
  check are best-effort: the reply says when the name could not be embedded and how many
  possible contradictions were found.
- `reject` deletes the candidate. No suppression is recorded, so the same emitter can stage
  it again.
- A candidate that is already approved, rejected or missing reads as not found.

### `review_merge`
Concept id: `mcp.tool.review_merge`

Answer one identity proposal (operator tier). Menhir records when two people may be the same
entity, from a `merge_proposal` pending action and/or an ingest-time `p` proposal on a MENTIONS
surface; `review_inbox` lists these under "Possible duplicate people".
- **`keep_uuid`** (str): The uuid of the person to keep (the survivor).
- **`merge_uuid`** (str): The uuid of the person absorbed into `keep_uuid`.
- **`decision`** (str): `approve` | `keep_separate` | `clear`.
- **`namespace`** (str, optional): Silo. Both entities must be visible `person` entities in one
  silo; a pair the caller's silo cannot see is refused (`not_found`). The backend op is scoped in
  the same statement, so the read is never the authority.
- `approve` requires an open proposal for this exact pair right now; it runs the journaled merge
  saga and reports the operation id. `keep_separate` records a durable decision so the pair is
  never merged (it also reports an in-flight or already-committed op id rather than implying the
  pair is now safe). `clear` removes the stored decision and works even when one entity has since
  gone.
- A merge can be undone with `scripts/unmerge.py` (list reversible merges, then reverse one by
  op id).

### `review_split`
Concept id: `mcp.tool.review_split`

Answer one split suggestion or change one identity split (operator tier). Menhir suggests that one
`person` entity may be two people when its relations to the user conflict, for example brother and
uncle, or brother and coworker with no episode in common. `review_inbox` lists these under "People
who may be two".
- **`entity_uuid`** (str): The person the suggestion or split is about.
- **`conflict_key`** (str): The conflicting pair of relations, as `review_inbox` shows it.
- **`decision`** (str): `same_person` | `clear` | `split` | `undo`.
- **`namespace`** (str, optional): Silo. An entity the caller's silo cannot see is refused
  (`not_found`).
- **`episode_uuids`** (list[str], optional): For `split`, the mentions that belong to the NEW
  person. Required for `split`; all of an entity's mentions can be found with `get_provenance`.
- **`new_name`** (str, optional): For `split`, the new person's name. Required for `split`.
- **`op_id`** (str, optional): For `undo`, the split operation to undo. Without it, `entity_uuid`
  lists that entity's standing split op ids through the refusal `op_id_required`.
- **`execute`** (bool, optional): Preview only unless exactly `true` (default `false`). `split`
  and `undo` preview by default; `same_person` and `clear` always act immediately.
- `same_person` requires that conflict to exist right now (`no_suggestion` otherwise) and stops it
  being listed. `clear` removes that record. `split` previews the mentions, facts and claims that
  move to the new person and what stays on the original because it cites both sides or has no
  source; pass `execute=true` to move them. `undo` previews and then reverses a committed split by
  `op_id`.
- An argument that does not belong to the chosen decision is refused by name
  (`invalid_argument`). Refusals carry uuids, codes and counts only, never the new name.
- Limits:
  - the original's summary may describe both people until it is next rewritten;
  - if a picked episode is enriched again, or a late write lands after the split, new evidence can
    attach to the original;
  - do not split while Menhir versions are mixed: an older process blocks on an unfinished split;
  - a claim not yet attached to the original when the split is prepared stays with the original;
  - if the new person is merged away before its claims moved, the claims stay with the original
    until that merge is undone;
  - an undo is refused once the new person gained anything the split did not put there;
  - undoing an older merge into the original is refused while the split stands;
  - suggestions are computed on read from the newest 2000 mentions that carry a relation word and
    the newest 2000 facts between the user and a person. An ended fact is not evidence.

### `get_enrichment_status`
Concept id: `mcp.tool.get_enrichment_status`

Inspect one episode's enrichment status, with optional wait for completion.
- **`episode_uuid`** (str): Episode UUID to inspect.
- **`wait`** (bool, optional): Poll until terminal state or timeout.
- **`timeout_s`** (float, optional): Max wait seconds when `wait=true`.
- **`poll_interval_s`** (float, optional): Poll interval in seconds.
- Output includes stage/progress/step telemetry, `processing_substage`, heartbeat, current LLM task metadata, and per-episode LLM task counts.

### `watch_enrichment`
Concept id: `mcp.tool.watch_enrichment`

Follow one enrichment live and return only observed deltas until terminal state or timeout.
- **`episode_uuid`** (str): Episode UUID to watch.
- **`timeout_s`** (float, optional): Max wait seconds before returning latest observed state.
- **`poll_interval_s`** (float, optional): Poll interval in seconds.
- Output is delta-oriented and optimized for live troubleshooting, including `processing_substage` and current LLM task metadata when observed.

### `get_episode_trace`
Concept id: `mcp.tool.get_episode_trace`

Return a compact debug bundle for one episode by combining the live queue row with telemetry-sidecar history.
- **`episode_uuid`** (str): Episode UUID to inspect.
- **`limit`** (int, optional): Max task/failure/lifecycle events to include per stream (default: 20, max: 50).
- Returns compact JSON with:
  - `current` live processing fields
  - `task_events[]` from `episode_task_events`, populated from ingest-side per-episode LLM usage events
  - `failure_events[]` filtered to the episode
  - `lifecycle_events[]` filtered to the episode
- Use this when `watch_enrichment` is too coarse and you need to know whether a job was claimed, queued, failed, or released without scraping logs.
- Recent failure rows may now include `graphiti_invalid_output` for malformed JSON/schema output and `graphiti_preflight_rejected` for oversized memories blocked before Graphiti was called.

### `get_beacon_evidence`
Concept id: `mcp.tool.get_beacon_evidence`
Required tier: `readonly`

Menhir as a Beacon memory provider. Returns a `beacon-memory-evidence-1.1` document for one
indexed project, read from the structure graph only (no filesystem, no git, no writes). Its
`binding` names the repository and the git commit the project was indexed from, so Beacon can
refuse to publish it against any other checkout.
- **`project_id`** (str): The project's stable Menhir id (`structure_project_id`), as `ingest_project` reports it.
- **`repository`** (str): Instead of `project_id`, the checkout's `origin` URL (compared as Beacon
  compares it: host, non-default port, path; no scheme, no `.git`, lowercase). Exactly one of the
  two is required. Several indexed checkouts of the repository are an error listing each
  `project_id`, name and root; none is an error.
- Returns the evidence as JSON text. Errors (nothing served) when the id is unknown or
  ambiguous, the index is partial or being written, the project was indexed without git or
  from a checkout with uncommitted changes, or it was re-indexed during the read.

### `get_provenance`
Concept id: `mcp.tool.get_provenance`
Required tier: `readonly`

Show a memory/View node's receipts: the source episodes it was built from, plus its
first-class evidence anchors, so you can verify a summary/claim against its sources.
Pass a `node_uuid` from a recall result (e.g. a View/counter node) to expand it into the
episodes that `MENTIONS` it. Read-only.
- **`node_uuid`** (str): UUID of the node to expand.
- **`content_chars`** (int, optional): Max characters of each episode's content to return
  (0–5000, default: 500).
- Returns JSON with the node's name/view_kind, its source episodes
  (uuid/source/content/created_at), `SUPPORTED_BY` evidence, and `ANCHORED_TO` structural
  paths.

### `list_enrichment_queue`
Concept id: `mcp.tool.list_enrichment_queue`

List episodic processing rows with stale-state hints for queue troubleshooting.
- **`state`** (str, optional): `active`, `all`, `pending`, `enriching`, `ready`, or `failed` (default: `active`).
- **`limit`** (int, optional): Max rows to return (default: 25, max: 200).
- Row diagnostics include stage/progress/steps and current-attempt LLM task count.

### `repair_stale_enrichment`
Concept id: `mcp.tool.repair_stale_enrichment`

Inspect and optionally repair stale `ENRICHING` episodes (expired or missing lease).
- **`dry_run`** (bool, optional): Preview only when true (default: true).
- **`limit`** (int, optional): Max stale rows to inspect (default: 100, max: 500).
- Recovery only requeues rows that are still retryable; exhausted rows are failed instead of being reset to dead `PENDING`.

### `force_reenrich`
Concept id: `mcp.tool.force_reenrich`

Force a failed episode back into enrichment and track it live.
- **`episode_uuid`** (str): UUID of the failed episode to re-enrich.
- **`wait`** (bool, optional): Poll until enrichment completes or times out (default: true).
- **`timeout_s`** (float, optional): Max seconds to wait when `wait=true` (default: 300).
- **`poll_interval_s`** (float, optional): Poll interval in seconds (default: 2).
- Resets `processing_attempts` and `processing_error`, pushes the episode to the front of the enrichment queue.

### `force_release_enrichment_lease`
Concept id: `mcp.tool.force_release_enrichment_lease`

Force-release one ENRICHING episode lease.
- **`episode_uuid`** (str): UUID of the episode to release.
- **`requeue`** (bool, optional): Whether to requeue the released episode (default: true).
- Exhausted rows are failed instead of being requeued.

### `list_conflicts`
Concept id: `mcp.tool.list_conflicts`

List grouped memory conflicts for operator review.
- **`status`** (str, optional): `unresolved`, `resolved`, `auto-resolved`, or `all` (default: `unresolved`).
- **`limit`** (int, optional): Max groups to return (default: 25, max: 200).
- Returns compact JSON grouped by `conflict_group_id`, with ordered members (`older` / `newer`) and a machine-usable `suggested_resolution` object.

### `resolve_conflict`
Concept id: `mcp.tool.resolve_conflict`

Resolve one conflict group using explicit operator intent.
- Resolution, verification readback, and edge bridging stay within the caller's pinned namespace, including for a mixed legacy group.
- **`group_id`** (str): Conflict group id.
- **`action`** (str): One of `keep_both`, `replace`, or `discard_new`.
- **`keep_uuid`** (str, optional): UUID to retain for `replace` / `discard_new`.
- **`remove_uuid`** (str, optional): Optional UUID to remove for `replace` / `discard_new`. When omitted, all non-`keep_uuid` members are removed.
- **`dry_run`** (bool, optional): Preview the exact mutation plan without writing (default: `false`).
- **`allow_promoted_removal`** (bool, optional): Override PROMOTED-node protection for destructive resolution (default: `false`).
- Dry-run and apply responses are compact JSON.
- Dry-run output includes deterministic preview fields (`nodes_resolved`, `nodes_gone`, `group_clear_count`, `bridge_count_estimate`).
- Apply output includes verification fields (`group_cleared`, `remaining_unresolved_in_group`, `journal_op_id`).

### `scan_for_conflicts`
Concept id: `mcp.tool.scan_for_conflicts`

Scan persistent entity nodes for similarity-based conflicts.
- **`limit`** (int, optional): Max nodes to scan (default: 500).
- New pairs are written as `pending_llm_review` — run `run_llm_conflict_review` afterwards to confirm.

### `run_llm_conflict_review`
Concept id: `mcp.tool.run_llm_conflict_review`

Run LLM contradiction confirmation on `pending_llm_review` conflicts immediately.
- **`limit`** (int, optional): Max groups to process, and max LLM calls (default: 20).
- Each pending member is compared with the rest of its group. A confirmed member becomes
  `unresolved` (visible in `list_conflicts`); a member whose every pair is rejected leaves the group
  as `false_positive`, and a group left with one member is dissolved.

### `requeue_conflicts_for_llm_review`
Concept id: `mcp.tool.requeue_conflicts_for_llm_review`

Re-queue conflict groups for LLM contradiction confirmation.
- **`from_status`** (str, optional): Source status to re-queue (`unresolved`, `false_positive`, `auto-resolved`). Default: `unresolved`.
- **`limit`** (int, optional): Max groups to re-queue (default: 200).

### `force_scheduler_takeover`
Concept id: `mcp.tool.force_scheduler_takeover`

Force this MCP process to take scheduler lease ownership for troubleshooting.
- **`reason`** (str, optional): Short operator reason for audit context.

### `pause_scheduler`
Concept id: `mcp.tool.pause_scheduler`
Required tier: `operator`

Stop the maintenance scheduler loop without restarting the process. Prevents background
enrichment retries, stale-lease recovery, and conflict jobs from running. In-flight
enrichment already leased by a worker continues to completion. Use `resume_scheduler` to
restart the loop.
- Returns scheduler state after pause (`was_running`, `scheduler_running`, `lease_acquired`).

### `acknowledge_warning`
Concept id: `mcp.tool.acknowledge_warning`
Required tier: `operator`

Silence an operator warning (`provider_auth`, `provider_billing`, `failed_episodes` or
`conflicts`) in `add_memory`, `add_memory_and_track`, `recall_context_memories`,
`read_flagged_memories` and `build_context` output. The ack covers the current incident only: a
provider warning comes back after the condition clears and recurs, `failed_episodes` comes back
when an episode fails after the ack, and `conflicts` comes back when a conflict is confirmed, or
has waited over 24h for LLM review, after the ack. `failed_episodes` and `conflicts` count every
silo, so a namespace-pinned caller does not see them. `get_memory_stats` keeps listing acknowledged warnings while they are active.
- `subject`: LLM call kind (`chat`, `embedding`, `response`) for provider kinds; empty acks all.
- Returns what was acknowledged, or that nothing was active.

### `resume_scheduler`
Concept id: `mcp.tool.resume_scheduler`
Required tier: `operator`

Restart the maintenance scheduler loop after a `pause_scheduler` call. Attempts to
re-acquire the scheduler lease and restart background jobs (enrichment retries,
stale-lease recovery, conflict jobs, structure watcher).
- Returns scheduler state after the resume attempt (`start_succeeded`, `scheduler_running`,
  `lease_acquired`, `lease_blocked_reason`).

### `read_flagged_memories`
Concept id: `mcp.tool.read_flagged_memories`

Read flagged memories for startup bootstrap context.
- **`reader_id`** (str, optional): Stable bot/client identifier used for bootstrap gating (default: `default`).
- **`limit`** (int, optional): Max flagged memories to return (default: 10, max: 50).
- **`workspace`** (str, optional): Empty selects `general` pins only. A key selects `general` plus the exact normalized `workspace:<key>` pins.
- This call records that `reader_id` has read the current flagged-memory version for that exact bootstrap selection.
- Returns compact JSON with `items[]` containing summary-sized flagged memory entries for bootstrap efficiency.
- Derived Views are returned only when current, not retired, and fully backed by live `:Episodic` or `:TurnEvidence` contributors; internal, superseded, candidate, gone, and orphaned Views are excluded.

### `recall_context_memories`
Concept id: `mcp.tool.recall_context_memories`

Read non-flagged startup context (relevant + recent) after flagged bootstrap.
- **`reader_id`** (str, optional): Stable bot/client identifier used for bootstrap gating (default: `default`).
- **`query`** (str, optional): Optional natural-language query for relevant context retrieval.
- **`preset`** (str, optional): Ranking strategy for relevant retrieval. One of `knowledge` (default), `recent`, `connected`, `emotional`, `conflict`.
- **`limit`** (int, optional): Max relevant results to return (default: 5).
- **`recent_limit`** (int, optional): Max recent context rows to include (default: 5).
- **`namespace`** (str, optional): Exact recent/relevant memory silo. Recent retrieval excludes every structural node.
- **`workspace`** (str, optional): Explicit bootstrap selection; empty selects `general` pins only. It is never taken from `namespace`.
- Requires a matching `read_flagged_memories(reader_id=..., workspace=...)` receipt for the current scoped flagged-memory version.
- Returns compact JSON with `relevant[]` and `recent[]` arrays using summary-sized memory items; `relevant[]` also includes similarity for scored hits.

### `recall_memories`
Concept id: `mcp.tool.recall_memories`

Search memories by semantic similarity. Returns ranked results with relevance scores.
- **`query`** (str): What to search for. Natural language works best.
- **`preset`** (str, optional): Ranking strategy. One of `knowledge` (default), `recent`, `connected`, `emotional`, `conflict`.
- **`limit`** (int, optional): Max results to return (default: 5).
- **`file_context`** (str, optional): File path whose structural neighborhood should inject linked semantic candidates.
- **`file_context_project`** (str, optional): Optional project disambiguation for `file_context`.
- **`trace`** (bool, optional): Observe-only diagnostics. On the default fused path, records BM25 and cosine ranks without changing returned ordering; failures are warnings, not recall failures.
- **`include_invalidated`** (bool, optional): Attach every superseded fact of the returned memories. By default at most two are shown, in short, after the current ones, and none that `changed_values` already covers.
- `changed_values` on a result or a source memory lists, as sentences, values its text states that have changed since: `user's rare coins owned: 20 on 1 Jan 2026, later 37 on 1 Feb`. It says what was stated when, not that the memory is wrong. A change is spelled out once per response; a repeat names only the later value (`rare coins owned: later 37`). Within a memory, lines and facts that still hold come first.
- Returns compact JSON with top results, short summaries, a compact score breakdown (`sim`, `adj`, `rec`, `prom`), and explicit `retrieval_score`, `retrieval_score_kind`, and `relevance_basis`. Legacy `relevance` is retained for compatibility. It reports rank position, not how well a memory matches the query, and `relevance_basis=rank_score_threshold_not_similarity` says so.

### `recall_history`
Concept id: `mcp.tool.recall_history`

List saved memories matching a subject in time order (oldest first).
- **`query`** (str): Subject to match. Natural language works best.
- **`namespace`** (str, optional): Silo to scope the operation to. Empty = default/global behavior.
- **`limit`** (int, optional): Max memories to return (default: 30, max: 50).
- Read-only drill-down: no access updates, no ranking changes.
- Returns compact JSON with `query`, `count`, and `memories[]` (`time`, `content`, `uuid`, `source`). A `note` is set (with empty `memories`) when no embedded memory matched — run `scripts/backfill_episode_embeddings.py` for pre-flag memories.

### `recall_timeline`
Concept id: `mcp.tool.recall_timeline`

Navigate a recorded-time thread of saved memories on demand: page around an instant, a window, a memory, or a semantic seed, optionally restricted to one subject's thread, with typed scalar histories. Order is RECORDED time (episode `valid_at`).
- Exactly one of `at` / `window_from`+`window_to` / `around` / `cursor` / `query` is required when any is given; `subject` is a filter that combines with every mode and alone means the latest page of the subject thread.
- **`at`** (str, optional): ISO instant to split the timeline around.
- **`window_from`** / **`window_to`** (str, optional): ISO instants bounding an ascending window.
- **`around`** (str, optional): Memory uuid anchoring the page.
- **`cursor`** (str, optional): Opaque cursor from `prev_cursor` / `next_cursor` (tenant/thread-bound).
- **`query`** (str, optional): Semantic seed; the timeline anchors on the best-matching memory.
- **`subject`** (str, optional): Entity name or uuid restricting the timeline to that thread.
- **`direction`** (str, optional): `before`, `after`, or `both` (default).
- **`limit`** (int, optional): Max entries per page (default: 10, max: 50).
- **`detail`** (str, optional): `headline` (default) or `full`.
- **`facts`** (bool, optional): Attach RELATES_TO facts to entries (default: false).
- **`history_view`** / **`history_offset`** / **`history_limit`**: page one typed-history view at an offset (default: latest page, 10 entries).
- Read-only: no access updates, no ranking changes.
- Returns compact JSON with `thread`, `count`, and `entries[]` (`recorded_at`, `headline`, `uuid`, `source`, `is_anchor`, optional `content`/`facts`), plus `prev_cursor`/`next_cursor` when more pages exist, the `subject` when resolved, and `histories[]` (typed scalar/event pages) for subject threads. A `note` is set when a `query` seed matched nothing.

### `get_entity_profile`
Concept id: `mcp.tool.get_entity_profile`

Get what is currently known about one entity (a person, place, or thing): its current facts, values with their change history, past facts, disputes and names. Computed live on each call; read-only.
- **`subject`** (str, required): Entity name or uuid to profile.
- **`namespace`** (str, optional): Silo to scope this operation to, subject to the client's configured pin.
- **`changes`** (str, optional): `latest` (default: newest change per value) or `all`.
- Read-only: nothing is stored and no access is updated.
- Dates: `since` / `changed_at` / `ended_at` are dates the change is stated to have happened; `since_said_at` / `said_at` / `ended_said_at` are only when it was mentioned (a date known only from when it was said is never shown as a change date). `state_incomplete` means the entity changed under the read — retry later.
- REST: `POST /api/entities/profile`. Returns the profile as plain JSON (`uuid`, `name`, `kind`, `names[]`, `facts[]` with `replaces[]`, `past_facts[]`, `values[]`, `ended_values[]`, `disputed_facts[]`, `disputed_values[]`, `relations[]`, `mention_count`, `first_seen`, `last_seen`, `state_incomplete`, `truncated[]`). A bad argument or an unknown or ambiguous subject is a client error.

### `list_entities`
Concept id: `mcp.tool.list_entities`

List the ordinary entities Menhir knows about in one namespace, optionally of one kind, so a client can find who and what Menhir knows about and then call `get_entity_profile`. Read-only.
- **`namespace`** (str, optional): Silo to scope this operation to, subject to the client's configured pin.
- **`kind`** (str, optional): One `entity_kinds` kind (e.g. `Person`); omitted lists every kind, including untyped entities. A kind outside the known set is a client error.
- **`limit`** (int, optional): Page size, 1..200 (default 50).
- **`cursor`** (str, optional): Opaque token from a previous page's `next_cursor`; omitted starts at the first page. A malformed cursor is a client error.
- Read-only: nothing is stored and no access is updated.
- Returns JSON with `entities[]` (`uuid`, `name`, `entity_kind`, `is_self`, `mention_count`, `last_seen`) in case-insensitive name order (uuid breaking ties), and `next_cursor` (`null`/omitted on the last page). `mention_count` counts distinct visible episodes that mention the entity; `last_seen` is the latest such episode's `valid_at`. Retired, candidate and structural nodes are hidden.
- REST: `POST /api/entities/list`.

### `get_scalar_view_items`
Concept id: `mcp.tool.get_scalar_view_items`

Drill into a scalar View from recall's `authority_layer` (a count or a current value) and page the items it was built from.

- **`view_uuid`** (str, required): The verdict's `view_uuid`.
- **`offset`** (int, optional): Offset into the items (default: 0).
- **`limit`** (int, optional): Max items per page (default: 20, max: 50).
- Namespace-scoped (subject to the client pin); a View in another silo returns no items. Occurrences stay hidden when counting is off.
- Read-only: no access updates, no ranking changes. REST: `GET /api/scalar-views/{view_uuid}/items`.
- Returns `view_uuid`, `kind` (`scalar_state`, `scalar_history`, or null when nothing is found), `total`, `offset`, `next_offset`, and `items[]` (`assertion_id`, `relation`, `operation`, `value`, `quote`, `valid_at`, `evidence_tier`, `episode_uuid`).

### `flag_memory`
Concept id: `mcp.tool.flag_memory`

Flag a memory node for permanent retention. Flagged nodes survive lifecycle decay; startup injection is separately controlled by `bootstrap_scope`.

> **USER-ONLY. Agents must never flag on their own initiative.** Flagging is a
> permanent-retention decision reserved for the user. Do not call `flag_memory`, and do not
> pass `flagged=true` to `add_memory`, unless the user explicitly asked for it in the current
> session. "This seems important" is not approval. If something looks flag-worthy, store it
> unflagged and *say so* — the user can flag it. Note that the flag also propagates: a flagged
> episode calls `propagate_user_flag` over every entity extracted from it, and entity resolution
> dedupes those onto long-lived hub entities, so one unsanctioned `flagged=true` write can pin
> pre-existing shared nodes that nobody chose to pin.

- **`node_uuid`** (str): The UUID of the memory node to flag.
- **`bootstrap_scope`** (str, optional): `general`, `workspace:<key>`, or `none`. Omit to preserve the existing selector; `none` clears startup injection but keeps retention.
- Use for: long-term preferences, critical operator instructions, architectural decisions that should always be present at session start, and anything the agent should never forget regardless of how old it is — **when the user asks**.
- Do not make every pin `general`. Use workspace pins for project-specific startup guidance and null/`none` for retention-only facts.

### `unflag_memory`
Concept id: `mcp.tool.unflag_memory`

Remove the permanent-retention flag from a memory node. The node becomes subject to
normal lifecycle decay again unless re-flagged.
- **`node_uuid`** (str): The UUID of the memory node to unflag.

### `promote_memory`
Concept id: `mcp.tool.promote_memory`
Required tier: `operator`

Promote a PERSISTENT memory to PROMOTED: operator-curated, verified ground truth (SSOT-08).
Distinct from `flag_memory` (marks a memory as important to the user, but still an
ordinary claim) — PROMOTED means "this is verified and cannot be false." A promoted node
is immune to being merged into/out of another identity during correlation, its confidence
is pinned at 1.0, and conflicting future claims route to manual review instead of an
ordinary symmetric conflict.
- **`node_uuid`** (str): UUID of the memory node to promote. Must currently be PERSISTENT
  scope (SESSION/CANDIDATE have not earned durability yet). Get this from `recall_memories`
  results.
- Idempotent: promoting an already-promoted memory succeeds.

### `retire_memory`
Concept id: `mcp.tool.retire_memory`
Required tier: `operator`

Hide a memory from default recall without changing anything else. Visibility only: edges,
typed assertions, scalar Views, counts, history and erasure reach are untouched. `recall_history`
and `recall_timeline` still list it, labelled `retired: true`; decay, TTL deletion and merging skip
it. Refused (distinct codes) for Views, CANDIDATE memories, PENDING/ENRICHING episodes, and
flagged or retention-protected memories.
- **`node_uuid`** (str): UUID of the memory to retire.
- **`reason`** (str, optional): Why it is retired.
- Idempotent: retiring a retired memory succeeds and keeps its first `retired_at`.

### `restore_memory`
Concept id: `mcp.tool.restore_memory`
Required tier: `operator`

Undo `retire_memory`: the memory returns to exactly its prior visibility.
- **`node_uuid`** (str): UUID of the memory to restore.
- Idempotent: restoring a memory that is not retired returns `not_retired`.

### `delete_memory`
Concept id: `mcp.tool.delete_memory`

Delete a specific memory node and all its relationships.
- **`node_uuid`** (str): The UUID of the memory node to delete.
- Also deletes facts/entities derived only from it. Shared ones are stripped of the erased episode
  and flagged `rederive_pending`; their text is blanked at erase time and hidden from recall until
  the `derived_rederive` job rebuilds it from the remaining sources. Reasons include `prepare_failed` (did not run) and `erased_incomplete` (items without provenance, a missing twin, an entity held by another unfinished operation, or saved search queries that could not be checked).
- The reply ends with `Erase id: <id>.` when the erase has its own id. REST `DELETE /api/memory/{uuid}`
  returns it as `op_id`.

### `delete_memories`
Concept id: `mcp.tool.delete_memories`
Required tier: `operator`

Erase up to 100 ids, each exactly as `delete_memory` erases one: the same ownership guard, erase
path and messages. This is how the `default` namespace is cleared, since `delete_namespace` refuses it (#476).
- **`node_uuids`** (list[str]): 1-100 canonical uuids (memory, entity, TurnEvidence turn or
  typed-assertion ids). More than 100, or any invalid id, refuses the whole call with nothing run.
- **`namespace`** (str, optional): An id proven to be in another silo is refused; pinned clients
  have this forced.
- **`dry_run`** (bool, optional): Defaults to **true**, which reports what each id resolves to
  without erasing. Pass false to erase.
- Returns `results` (one per distinct id: `id`, `reason`, `message`, plus `op_id` when the erase
  has its own id) and `totals` by reason. Ids
  run sequentially, and a failure on one id does not stop the rest. Once the 90 s budget is spent,
  the remaining ids are reported as `not_run`.

### `list_namespace_memories`
Concept id: `mcp.tool.list_namespace_memories`
Required tier: `operator`

Read-only. Pages a namespace's erasable records and returns the ids `delete_memories` accepts.
Silo membership uses the erase's own rule (namespace, else group_id, blank = `default`), so
`default` covers all its stored spellings. Never lists structure rows, artifacts, Todos,
WorkArtifacts, evidence projections or Graphiti twins.
- **`namespace`** (str, optional): Defaults to `default`. Pinned clients have this forced.
- **`kind`** (str, optional): `memory` (default), `turn_evidence` or `typed_assertion`.
- **`limit`** (int, optional): Page size, 1-100 (default 50).
- **`after_id`** (str, optional): The previous page's `next_after_id`.
- **`source`** (str, optional): Memories from this source only.
- Results are ordered by id, not time. `next_after_id` is null on the last page.

### `delete_namespace`
Concept id: `mcp.tool.delete_namespace`
Required tier: `operator`

Tear down a throwaway/eval namespace silo. Refuses the default/shared namespace and a name with
spaces around it.
Includes the namespace's TODOs and WorkArtifacts and their unshared subordinates; not the
structure graph. Results carry `by_label`, `complete` and `incomplete_reasons` (reason codes).
`complete` is the field to check: an empty `incomplete_reasons` does not prove the erase was
complete. Dry runs also list `not_covered`. A real erase also returns its `op_id`. If content is
left behind, the call fails with a message naming the erase an operator must finish (REST 500
`erasure_unfinished`; the MCP error code is `internal`).
- **`namespace`** (str): The namespace silo to delete.
- **`max_nodes`** (int, optional): Safety gate — refuses deletion if the namespace has
  more nodes than this (default: 200).
- **`force`** (bool, optional): Bypass the `max_nodes` gate (default: false).
- **`dry_run`** (bool, optional): Report the node count and would-delete decision
  without deleting anything (default: false).
- This is a blast-radius guard, not a backup — deletion is still irreversible once it
  proceeds. Take a real backup first for anything you can't afford to lose.

### `erase_status`
Concept id: `mcp.tool.erase_status`
Required tier: `operator`

Read back one erase's recorded progress and outcome, using the `op_id` its reply gave. Read-only:
reports what the journal records and changes nothing. Backend operation `erase_status`; there is
no named REST route (only the internal backend bridge) and no CLI command.
- **`op_id`** (str): The erase id its reply gave. Required; blank is refused.
- **`namespace`** (str, optional): Restrict visibility to this namespace. Empty means any
  namespace (not the default silo); a pinned client has this forced.
- Reply: `found` and `erase`, with `op_id`, `target`, `status` (`finished`,
  `closed_unfinished`, `unfinished`, `needs_operator`, `not_started` or `unknown`), `result`, `result_recorded`, `started_at`,
  `finished_at`, `next_retry_at` and `next_step`.
- `closed_unfinished` means an operator closed the erase with `menhir saga clear-review` before
  its purge was confirmed, so some text may remain.
- Refusals: `invalid_argument` for a blank `op_id`; `not_found` when no erase with that id is
  visible to the caller.

### `close_memory`
Concept id: `mcp.tool.close_memory`
Required tier: `operator`

Mark a TEMPORAL memory as completed. Stops surfacing it in hook output; once completed,
the memory is suppressed from hook reminders and will be compressed by lifecycle shortly
after its `target_date` passes.
- **`uuid`** (str): UUID of the TEMPORAL memory node to complete.

### `recover_orphans`
Concept id: `mcp.tool.recover_orphans`

Recover stale SESSION nodes globally, then delete expired demoted SESSION nodes and eligible
empty orphan episodes. Requires operator access in both local and HTTP modes.
- **`max_age_hours`** (float, optional): Minimum age for SESSION consolidation only (default: 4.0).
  The expired-TTL sweep uses `ttl_expires < now`, regardless of this argument. Empty-episode
  cleanup only targets READY, unflagged, edgeless episodes older than seven days
  with empty content.
- **`dry_run`** (bool, optional): Read-only preview of all three phases (default: false).
  Returns `session_nodes_found`, `ttl_expired_nodes_found`, and `empty_orphan_episodes_found`
  separately. An expired node may be rescued by promotion, so counts are not exact outcome
  predictions; all-zero counts mean execution has no eligible work on an unchanged graph.
- Execution returns the canonical consolidation counters, including `demoted`.

### `add_todo`
Concept id: `mcp.tool.add_todo`

Create a persistent TODO item that survives across sessions. TODOs are stored as `:Todo` nodes in Neo4j and are never enriched or decayed.
- **`text`** (str): The TODO description. Be specific and actionable.
- **`code_ref`** (str, optional): One or more file paths with optional lines, e.g. `src/api/routes.py:42`.
- **`priority`** (str, optional): `low`, `normal`, or `high` (default: `normal`).
- **`episode_uuid`** (str, optional): UUID of an episodic memory that triggered this TODO. Creates a `CREATED_FROM` edge.
- **`structure_project`** (str, optional): Project name for scoped `REFERENCES_FILE` linking. Supply it when paths are shared across projects.
- **`namespace`** (str, optional): Silo to scope the TODO to. Empty means the shared `default` silo — a stored TODO always carries a non-null namespace.
- Response includes `uuid`, priority tag, linked files, and an explicit reason for every unresolved or ambiguous location. A file edge is created only for one unique visible match per normalized location.
- See `model.todo` in `data_models.md` for the full node schema and edge semantics.

### `list_todos`
Concept id: `mcp.tool.list_todos`

List TODO items filtered by status.
- **`status`** (str, optional): `open` (default) or `closed`.
- **`limit`** (int, optional): Max results (default: 25, cap: 200).
- **`namespace`** (str, optional): Silo to scope to. Empty lists every silo (historical behavior). Supplying one narrows to that silo plus the shared `default` bucket.
- Returns a formatted table with uuid, priority, code_ref, content snippet, and creation/close dates.
- Content is truncated at 100 chars; when any row is truncated the output points at `get_todo`.

### `get_todo`
Concept id: `mcp.tool.get_todo`

Read one TODO in full — the content `list_todos` truncates, plus its graph context.
- **`uuid`** (str): UUID of the TODO.
- **`namespace`** (str, optional): Silo to enforce. Empty looks up by uuid alone; supplying one refuses a TODO outside that silo and the shared `default` bucket. The namespace is reported either way.
- Returns priority, status, dates, age/stale flag, `code_ref`, all linked files
  (`REFERENCES_FILE`), the originating episode (`CREATED_FROM`), the entities named in the
  content, the normalized `:TodoLocation` records, inbound semantic links
  (`MENTIONS_TODO`/`ADDRESSES_TODO`/`RESOLVES_TODO`/`REOPENS_TODO`), and the untruncated body.
- Returns "TODO &lt;uuid&gt; not found" when no such node exists.

### `get_artifact`
Concept id: `mcp.tool.get_artifact`

Read one work artifact — a plan, review, investigation, implementation report or handoff.
- **`artifact_uuid`** (str): The artifact's stable uuid.
- **`namespace`** (str, optional): Silo to enforce. Empty looks up by uuid alone.
- Returns type, title, status, namespace, dates, embodiment locators (`EMBODIED_IN`), the
  code locations the document discusses (`HAS_LOCATION`), and the shape verdict.
- When the document's `Status:` header could not be mapped, reports the raw header and the
  reason, so an artifact holding its type's initial status because nobody could read its
  header stays distinguishable from one that genuinely is in that state.

### `list_artifacts`
Concept id: `mcp.tool.list_artifacts`

List work artifacts, most recently updated first.
- **`artifact_type`** (str, optional): `plan` | `review` | `investigation` |
  `implementation_report` | `handoff`. Empty lists every type.
- **`status`** (str, optional): Lifecycle status filter, e.g. `APPROVED`.
- **`namespace`** (str, optional): Silo. Empty lists every silo; supplying one narrows to
  that silo plus the shared `default` bucket.
- **`limit`** (int, optional): Max rows (default 25, max 200).
- Notes how many rows hold an unmapped status, rather than presenting them as declared.

### `list_artifact_questions`
Concept id: `mcp.tool.list_artifact_questions`

List design questions recorded on artifacts, in the order their author wrote them.
- **`artifact_uuid`** (str, optional): Restrict to one artifact. Empty spans all.
- **`status`** (str, optional): `open` (default) | `answered` | `deferred`.
- **`namespace`** (str, optional): Silo, read off the owning artifact rather than a
  namespace copied onto the question.
- **`limit`** (int, optional): Max rows (default 25, max 200).
- Answers "what design questions remain?" and "which plans are blocked?" without reading
  markdown. Each question carries an addressable `question_uuid`.

### `review_inbox`
Concept id: `mcp.tool.review_inbox`

One read-only view of everything waiting on the owner's decision.
- **`namespace`** (str, optional): Silo. Empty (or whitespace) spans all, and each candidate
  line then shows its `namespace=`. A pinned client always gets its own silo, in-process and
  over the stdio bridge, because `list_candidates` now declares `namespace` too. Scoped TODOs
  and questions include the shared default silo (the header says `<ns>+default`); conflicts,
  failed enrichments and candidates are that silo only.
- **`per_category`** (int, optional): Items per section (default 5, clamped to 1..25).
- Sections: unresolved conflicts, failed enrichments, candidates, possible duplicate people,
  people who may be two, stale open TODOs, open artifact questions. Each has a count, items, and
  an `Act with:` line. All but stale TODOs fetch one more row than the cap, so `N+` means more
  than `N` exist.
- Stale TODOs differ: they are filtered from one page of the first 200 open TODOs, ordered by
  priority then age. Below a full page the count is exact (`N+` past the cap, as above). On a
  full page stale TODOs can sit beyond it, so the count reads `at least N`, and a page with
  none stale reads `unknown` and points at `list_todos` rather than claiming `none`.
- The two people sections also differ: their scans are capped, so when a cap is hit the count
  reads `at least N`, and a capped scan that found nothing reads `unknown` rather than `none`.
- Each section's read is bounded at 13s. A failing or hung section renders
  `unavailable (<ExceptionType>)` (`TimeoutError` for a hang) and the rest still render. A
  server without the merge-proposal or split-suggestion op shows only that section as
  unavailable.
- The candidates section and both people sections open with a line marking their text as
  unreviewed and untrusted. They point at `review_candidate`, `review_merge` and `review_split`
  to act.

### `get_artifact_relationships`
Concept id: `mcp.tool.get_artifact_relationships`

Show an artifact's declared relationships in both directions.
- **`artifact_uuid`** (str): The artifact's stable uuid.
- Returns outgoing and incoming `REVIEWS`/`IMPLEMENTS`/`INFORMS`/`SUPERSEDES`, plus
  `ABOUT` subjects and `REFERENCES_TODO` todos.
- Every edge was explicitly declared; menhir never infers artifact relationships from
  prose. An absent edge means nobody declared it, not that no connection exists — which is
  what the empty result says rather than implying the artifact is unconnected.

### `link_artifacts`
Concept id: `mcp.tool.link_artifacts`

Declare a relationship between two artifacts.
- **`source_uuid`** (str): The artifact making the claim.
- **`target_uuid`** (str): The artifact being claimed about.
- **`relation`** (str): `reviews` | `implements` | `informs`.
- Legality is decided against both artifacts' **stored** types, so a caller cannot assert
  its way past the constraint. Refusals return a reason rather than raising.
- `supersedes` is deliberately not accepted here — see `supersede_artifact`.

### `supersede_artifact`
Concept id: `mcp.tool.supersede_artifact`

Record that one artifact replaces another.
- **`new_uuid`** (str): The replacing artifact. Must not be `SUPERSEDED` or `DEFERRED`.
- **`old_uuid`** (str): The artifact being replaced.
- Writes the `SUPERSEDES` edge and moves the old artifact to `SUPERSEDED` in one statement:
  an edge pointing at an artifact still marked `APPROVED`, or a `SUPERSEDED` artifact with
  no record of what replaced it, are both states the graph must never hold.
- Same-type only. An already-terminal artifact is refused rather than re-superseded, so the
  recorded replacement stays the one that applied.
- A terminal replacement is refused too, so `SUPERSEDES` never forms a cycle (#678). Record a
  chain oldest first: once v3 supersedes v2, `supersede_artifact(v2, v1)` is refused and v1
  stays live. Supersede v1 with v3 directly instead.

### `transition_artifact`
Concept id: `mcp.tool.transition_artifact`

Move an artifact to a new lifecycle status.
- **`artifact_uuid`** (str): The artifact to move.
- **`to_status`** (str): Target status.
- Checked against the artifact's stored type and current status, so steps cannot be
  skipped: a `PROPOSED` plan cannot jump to `IMPLEMENTED`.
- A concurrent change refuses as stale; read the artifact again before retrying.
- `SUPERSEDED` requires `supersede_artifact(new_uuid, old_uuid)`, which records the
  replacement edge and terminal status together. Plain transition refuses it.
- A refusal names the statuses that *are* reachable from the current one.

### `audit_artifact_corpus`
Concept id: `mcp.tool.audit_artifact_corpus`

Report whether a repository's work-artifact corpus matches the graph. Read-only.
- **`repo_path`** (str): Absolute path to the working tree to audit.
- **`repository`** (str, required): Repository name recorded on sources. It is never
  inferred from the worktree directory name.
- **`from_commit`** (str, optional): Override the persisted reconciliation cursor for this audit's
  Git evidence interval. It does not replace or advance the stored cursor.
- Returns the stored cursor, selected evidence base, parity counts, plan digest, and bounded lists
  of conflicts and lane/lifecycle contradictions. The full action ledger stays in CLI JSON output
  — a chat transport is the wrong place to send several hundred action records.
- `evidence_base_valid: false` means Git could not compare that commit with the checkout. Audit still
  writes nothing, but apply refuses until a valid `--from-commit` is supplied.
- Writes nothing. Applying anything requires the digest and an operator running
  `menhir artifacts reconcile --repository <name> --apply`.

### `relocate_artifact_source`
Concept id: `mcp.tool.relocate_artifact_source`

Move one artifact source's locator after a file moved. Agent tier.
- **`artifact_uuid`** (str): The artifact you believe currently lives at `old_path`.
- **`old_path`** (str): Repository-relative path recorded on the source today.
- **`new_path`** (str): Repository-relative path the document now lives at.
- **`repository`** (str, optional): Repository name recorded on the source.
- **`expected_old_integrity`** (str, optional): SHA-256 the caller believes is current.
  Supplying it makes the write refuse stale input.
- **`observed_integrity`** (str, optional): SHA-256 of the file at its new path.
- Identity survives: the artifact UUID, the source record, and every relationship are
  untouched; only the locator changes.
- Refused when the old path belongs to a different artifact, when it identifies more than
  one source, or when the destination is already claimed. Each refusal names which.
- **This is the escape hatch, not the routine path.** Ordinary moves are picked up by the
  file-event hook or by the next corpus audit. Use this for an audited ambiguity, or a move
  where Git evidence is unavailable.

### `close_todo`
Concept id: `mcp.tool.close_todo`

Mark a TODO as closed.
- **`uuid`** (str): UUID of the TODO to close.
- Returns confirmation or "not found or already closed".

### `supersede_todo`
Concept id: `mcp.tool.supersede_todo`

Close a TODO and record the TODO that replaced it, atomically. Menhir has no update path:
editing a todo means closing it and adding a replacement. Use this instead of `close_todo`
whenever the new todo IS the edited version of the old one, so the refile lineage survives
as a `SUPERSEDED_BY` edge rather than as prose in some memory.
- **`old_uuid`** (str): TODO being replaced. Must be open and have no successor already.
- **`new_uuid`** (str): Replacement TODO. Must be open, and in the old todo's namespace or
  the shared `default` bucket.
- Returns confirmation, or a specific reason: `old_todo_not_found`,
  `old_todo_already_superseded`, `old_todo_not_open`, `new_todo_ineligible`, or
  `cannot_supersede_itself`.
- Read the lineage back through `get_todo`, which prints `superseded by: <uuid>` and
  `supersedes: <uuid>` lines, scoped to your namespace.
- `superseded_by` is a LIST. More than one successor means concurrent supersessions
  raced; `get_todo` prints a warning and the lineage is ambiguous until one edge is
  removed. Note the namespace rule is the INVERSE of `supersede_artifact`'s: here the
  NEW todo must be in the OLD one's silo (or `default`), where for artifacts the OLD
  must be in the NEW one's.

### `resolve_todo`
Concept id: `mcp.tool.resolve_todo`

Close a TODO and record the memory that resolved it, atomically. Use instead of `close_todo`
when a stored memory is the evidence the work is done: `close_todo` moves status and writes
no edge, so a todo closed that way cannot answer "why did this close?".
- **`todo_uuid`** (str): TODO to close. Must be open.
- **`memory_uuid`** (str): Memory that resolved it. Must be a durable, non-structural memory
  in the todo's namespace or the shared `default` bucket.
- Returns confirmation, or the reason it was refused.

### `reopen_todo`
Concept id: `mcp.tool.reopen_todo`

Reopen a closed TODO and record the memory that reopened it. Clears `closed_at` and returns
any linked reminder to open.
- **`todo_uuid`** (str): TODO to reopen. Must be closed, and must NOT be superseded --
  reopening a superseded todo would leave an open node still pointing at its replacement.
  To revive superseded work, act on the successor instead.
- **`memory_uuid`** (str): Memory that reopened it, same eligibility as `resolve_todo`.
- Returns confirmation, or the reason it was refused.

### `link_memory_to_todo`
Concept id: `mcp.tool.link_memory_to_todo`

Point a stored memory at a TODO. Direction is always inward -- a memory references the todo,
never the reverse -- so knowledge stays in the memory and the todo stays operational.
- **`memory_uuid`** (str): The referencing memory. Must be durable and non-structural.
- **`todo_uuid`** (str): The TODO being referenced.
- **`relation`** (str): `mentions` or `addresses`. Neither moves status: closing is
  `resolve_todo`, which writes its own edge.
- Returns confirmation, or the reason it was refused.

### `close_stale_todos`
Concept id: `mcp.tool.close_stale_todos`

Close stale TODO items that have been open for too long.
- **`older_than_days`** (int, optional): Close todos open for more than this many days
  (default: 60, max: 365).
- **`dry_run`** (bool, optional): Preview only — don't actually close any todos
  (default: true).
- Returns a summary of closed or previewed stale todos, including up to 10 UUIDs.

### Choosing Between Recall Tools

| Situation | Tool |
|-----------|------|
| Session start — bootstrap pinned context | `read_flagged_memories` then `recall_context_memories` |
| Mid-task targeted search for specific knowledge | `recall_memories` |
| How something changed / sequence of states / what it was before | `recall_history` |
| Building a token-budgeted context block for injection | `build_context` |
| Knowing how long since last memory interaction | `get_client_context` |

`recall_context_memories` is a two-phase bootstrap tool — it requires a prior `read_flagged_memories` call for the same `reader_id` and returns both `relevant[]` and `recent[]` arrays. Use it at session start to hydrate context efficiently.

`recall_memories` is a standalone semantic search — no bootstrap dependency, returns ranked results with score breakdowns. Use it mid-task when you need targeted retrieval for a specific question.

`recall_history` is a read-only drill-down over raw saved memories strictly in time order (oldest first). Use it after `recall_memories` when a question needs how something changed, the sequence of states, or what it was before.

### `build_context`
Concept id: `mcp.tool.build_context`

Build a token-budget-limited context string from recalled memories.
- **`query`** (str): Natural language query to recall relevant memories.
- **`max_tokens`** (int, optional): Token budget for the returned context (default: 2000).
- **`preset`** (str, optional): Recall preset — `knowledge` (default), `recent`, `session`.
- **`session_id`** (str, optional): Optional session ID for session-scoped recall.
- **`include_scores`** (bool, optional): Include relevance scores in output (default: false).
- Uses tiktoken when available, falls back to heuristic estimation with conservative budget fraction.
- Returns assembled context, token estimate, estimation mode, memory count, and truncation status.
- TODO injection: open TODOs whose content keyword-matches the query are pre-fetched before the memory packing loop. Their token cost is pre-reserved from `max_tokens` so the total payload stays within budget. Matched TODOs are appended as a `### TODOs (N matching)` section at the end of the context string.

### `get_client_context`
Concept id: `mcp.tool.get_client_context`

Return caller identity and elapsed time since last memory access.
- No parameters.
- Returns `client_id`, `client_name`, `session_id`, `session_started_at`, `last_accessed`, and `elapsed_since_last_access` (formatted as `Nm`, `N.Nh`, or `Nd`).
- Shows `(first session)` when no prior access exists for this session.
- Shows `_No caller session bound_` in local/unauthenticated mode.
- Use at session start to orient temporal context without a full recall query.

### `query_structure`
Concept id: `mcp.tool.query_structure`

Query the structural code graph for project layout, files, imports, tests, and endpoints.
- **`query_type`** (str): One of `projects`, `overview`, `files`, `imports`, `tests`, `endpoints`, `dependencies`, `cross_refs`, `blast_radius`, `affected_tests`, `symbols`, `context`.
- **`project`** (str, optional): Project name — required for all query types except `projects`.
- **`path`** (str, optional): File path filter for `files`, `imports`, `tests`, `blast_radius`, `affected_tests`, `symbols`, and `context` queries. For `blast_radius` and `affected_tests`, accepts comma-separated paths.
- Faster and more context-efficient than globbing/grepping for structural questions.
- `blast_radius`: traces direct importers, transitive importers, and affected tests for changed files. Lists the 20 nearest transitive importers and counts the rest. "Cross-project impact" lists the projects that depend on this one; the projects this one depends on are listed separately, as not impacted. Says when some imports could not be followed, so files may be missing. For Python it also names the changed functions whose callers are not certain, and those whose name nothing uses.
- `affected_tests`: returns the minimal test set for changed files with ready-to-run commands, one per stack (pytest, vitest, cargo and so on), each run from its stack root. A stack with a changed file but no selected test gets its full suite. Files with no known test runner are listed. Says when the index is partial or some imports could not be followed, so the list may be short.
- `symbols`: list all classes/functions/methods in a file (exact path), directory prefix (trailing `/`), or whole project.
- `context`: combined view — file summary + symbols + import graph for one file. Replaces 3 separate queries.
- `files` output includes `[hot:N]` tag when a file has been modified N times since last full scan.
- Use `ingest_project` to scan a project directory into the graph; a background watcher auto-refreshes every 30 minutes.

### `rate_recall`
Concept id: `mcp.tool.rate_recall`
Required tier: `agent`

Report how useful a prior recall/context result was — an operational quality signal for
the usage dashboard. Self-reported (`agent_inference` grade); never affects memory heat,
promotion, or ranking, so rate honestly. Call shortly after acting on a
`recall_memories`/`recall_context_memories`/`read_flagged_memories`/`build_context` result.
- **`score`** (str): One of `useful` (you cited/reused specific content), `partial`
  (confirmed/narrowed direction but needed other sources), `noise` (irrelevant/stale/wrong),
  or `unused` (not consulted).
- **`recall_id`** (str, optional): The `recall_id` token from the recall response. If
  omitted, rates the most recent unrated recall in this session.
- **`reason`** (str, optional): Short note on why.
- Returns confirmation of the rated recall, or an error if no matching recall exists.

### `get_memory_stats`
Concept id: `mcp.tool.get_memory_stats`

Return operational health summary for the memory system.
- **`since_hours`** (int, optional): Lookback window in hours (default: 24).
- Returns 6 sections: ingestion rate, recall latency (p50/p95), failure summary, enrichment queue depth, circuit breaker state, and lifecycle summary.
- The enrichment p95 is graded against `MENHIR_ENRICHMENT_P95_TARGET_SECONDS` (default 120; `0` turns the grade off). 120 s comes from the Phase 2b enrichment SLO (CHANGELOG 2026-03-29: "95% of episodes READY within 120s", a spot-check on the live Neo4j + llama.cpp stack in `post-v1-todo.md`); it isn't derived from a measured baseline and assumes no particular model or provider. Set it to your own measured p95 plus headroom.

### `view_entropy`
Concept id: `mcp.tool.view_entropy`

D0 view-reachability probe: for each current View, the rank + token footprint at which
recall returns the View's own canonical surface. Deterministic, label-free, LLM-free;
reads without bumping access stats (`update_access=False`). Reachability only — it does
not validate that the View's value is correct or current (that is the belief-gate's axis).
- **`namespace`** (str, optional): Silo to probe. Empty = the default/shared namespace set.
- **`kind`** (str, optional): View kind filter (`counter`, `timeline`). Empty = all kinds.
- **`top_k`** (int, optional): Search depth per View before declaring it unreached (default: 20).
- **`max_views`** (int, optional): Max Views probed per call (default: 50).
- Returns `summary` (views_probed, reached/unreached, median rank, median tokens-to-view) plus per-View rows.
- Healthy = rank 1 / ~one surface of tokens; a rising rank or `reached=false` means the recall path is burying current state.

### `mint_client`
Concept id: `mcp.tool.mint_client`
Required tier: `operator`

Mint a new per-client token; returns the raw token ONCE. Requires the per-client token
tier to be enabled (`MENHIR_CLIENT_TOKENS_ENABLED=1`).
- **`client_name`** (str): Human-readable name for the client.
- **`tier`** (str, optional): `operator`, `agent`, or `readonly` (default: `readonly`).
- Returns `client_id`, `client_name`, `tier`, and the raw `token` (shown only this once).

### `list_clients`
Concept id: `mcp.tool.list_clients`
Required tier: `operator`

List registered (non-revoked) per-client tokens (no token material). Requires the
per-client token tier to be enabled.
- No parameters.
- Returns `clients[]` with `client_id`, `client_name`, `tier`, and `created_at` per entry.

### `revoke_client`
Concept id: `mcp.tool.revoke_client`
Required tier: `operator`

Revoke a client token by `client_id`. Requires the per-client token tier to be enabled.
- **`client_id`** (str): The client identifier to revoke.
- Returns `client_id` and `revoked` (bool).

## Resources

### `memory://system/dependency-health`
Concept id: `mcp.resource.system.dependency_health`

Lightweight dependency checks that do not require full memory runtime init.
- Currently reports Neo4j socket reachability from `NEO4J_URI`.
- Use this first when MCP memory tools fail early and you suspect the remote Neo4j service is down.

### `memory://system/metadata`
Concept id: `mcp.resource.system.metadata`

Server runtime metadata and high-level graph counts, including compact scheduler and queue metrics.

### `memory://recent`
Concept id: `mcp.resource.memory.recent`

Most recently accessed or created memory nodes (limited to 10) using the compact memory shape.

The local, not-yet-deployed implementation uses the same fail-closed View policy as bootstrap
recall: a current, non-retired View requires complete live provenance. Explicit UUID inspection
remains available for operator/audit use. Coordinated schema activation, reconciliation, and writer
deployment are still required before this describes production behavior.

### `memory://system/lifecycle-trace`
Concept id: `mcp.resource.system.lifecycle_trace`

Recent lifecycle/debug events captured by the MCP SQLite sidecar.
- Returns compact JSON with recent `component`, `event`, `state`, optional `episode_uuid`, and decoded `details`.
- Intended for MCP boot, runtime-init, queue, and Graphiti request-boundary debugging.

### `memory://system/processing-queue`
Concept id: `mcp.resource.system.processing_queue`

Compact processing-queue snapshot for lockup debugging.
- Returns compact JSON with:
  - `count`
  - `queue_depth`
  - `max_attempts`
  - `counts.pending`
  - `counts.enriching`
  - `counts.stale_enriching`
  - `counts.exhausted_pending`
  - `items[]` rows with `state`, `stage`, `substage`, `attempts`, `owner`, `heartbeat_at`, `llm_last_task_at`, plus derived `stale_lease`, `exhausted_pending`, and `status_hint`.
- Intended for quick operator checks when `list_enrichment_queue` is too slow or you need a machine-readable view of stale/exhausted rows.

### `memory://node/{node_uuid}` (Template)
Concept id: `mcp.resource.memory.node`

Resolve a single memory node by UUID using the detailed memory shape.

### `memory://scope/{scope}` (Template)
Concept id: `mcp.resource.memory.scope`

List memories filtered by scope (`SESSION`, `PERSISTENT`, `PROMOTED`) using the compact memory shape.

### `memory://search/{term}` (Template)
Concept id: `mcp.resource.memory.search`

Recall memories for a natural-language search term using the knowledge preset and compact scored result entries.

### `memory://type/{memory_type}` (Template)
Concept id: `mcp.resource.memory.type`

List entity memories filtered by type using the compact memory shape.

## Hook Integration

The memory system integrates with Claude Code's hook system via the `menhir hook run` CLI command. Hooks are configured in `~/.claude/settings.json`.

### Active Hooks

| Event | Command | Behavior |
|-------|---------|----------|
| `UserPromptSubmit` | `hook run --frequency 10` | Recalls memories every 10 turns; emits write nudges on correction signals every turn |
| `Stop` | `hook run --event stop --frequency 10` | Emits a memory save checkpoint reminder every 10 turns at session end |
| `PostCompact` | `hook run --event postcompact` | Always runs after context compaction; uses `compact_summary` from stdin as the recall query to inject relevant memories into the fresh context window |

### PostCompact Behavior

When Claude Code compacts the conversation context, the `PostCompact` hook fires with the generated `compact_summary` in stdin. The hook:
1. Parses `compact_summary` as the recall query (falls back to `"recent session context and active work"` if too short)
2. Fetches flagged memories and open TODOs (fast path, no HTTP server needed)
3. Runs a full context recall against the memory graph using the summary as the query
4. Injects the result into the fresh context window

No frequency gate — this hook always runs regardless of turn count.

### Hook Output Format

Every hook injection (UserPromptSubmit and PostCompact) produces a structured block containing:
1. **Temporal line** — current UTC time and elapsed since last session access
2. **`### TODOs (N open)`** — up to 5 open TODOs, sorted by priority then age. Always present when any TODOs exist, regardless of prompt content
3. **`### Pinned`** — flagged memories (always injected)
4. **`### Context (query="...")`** — semantically relevant memories for the current prompt (only when prompt is long enough and services are available)
5. **Memory Write Reminder** — emitted when the prompt contains correction or confirmation signals

Open TODOs are injected automatically on every turn where recall fires — no query needed. This makes them visible to the agent without explicit `list_todos` calls.
