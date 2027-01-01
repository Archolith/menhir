# Tasks: MCP

Use this file when the work is about tool selection, resource usage, bootstrap reads, or operator actions.

## Common Tasks

### Pick the right tool
- read first:
  - `mcp.group.ingest`
  - `mcp.group.processing`
  - `mcp.group.recall`
  - `mcp.group.operator`
- then open:
  - [endpoints.md](endpoints.md)
  - [mcp-tools.yaml](mcp-tools.yaml)

### Stage and apply a local observation

Operators can run `menhir sync --check --observation` locally to inspect structural metadata
before opting into `menhir sync --send-observation PROJECT_KEY`. The latter requires a server
with `MENHIR_SNAPSHOT_RECEIVE_MODE=receive` and agent-tier access (the observation tools are
agent tier; source-archive snapshot staging stays operator). Use an opaque quota key of
1–128 ASCII letters, digits, underscores or hyphens. The CLI handles observation chunks and
sends an envelope with the host label, scan root path and scan start time (Unix nanoseconds);
`--name` and `--host-label` override the project name and host label (defaults: directory name
and sanitized hostname). Never send source as a fallback. A `VALIDATED` result confirms the
staged metadata passed validation, and the CLI then applies it through
`apply_project_observation`, so the project is published and searchable — validation alone
does not publish it. Applying is idempotent per upload, and an observation whose scan start
is not after the last applied one is refused as stale (`observation.stale_order`), so send a
fresh scan. Once applied, the project is a remote project (`remote:<host-label>` identity
host): the structure watcher, background rescan and Beacon evidence skip it, and local ingest
refuses it.

### Query project structure safely
- start with `query_structure("projects")`
- if the target repo is not listed, run `ingest_project(path="<absolute repo path>", name="<project-name>")` before using `overview`, `files`, `tests`, or `blast_radius`
- do not assume `No files found ...` or `No test mappings found ...` means the repo is empty until you have confirmed the project is ingested
- if an answer says `NOT INDEXED YET`, the server fills that part in next: search the code for now, and ask again a
  few minutes later
- if an answer says that functions are kept only for some folders, search the code for callers elsewhere, or add
  the folder: `ingest_project(path=..., function_folders=[...])` with every folder wanted, since it replaces the list
- the structure watcher only refreshes already-ingested repos; it does not discover new repos automatically

### Bootstrap context for an agent
- read first:
  - `mcp.tool.read_flagged_memories`
  - `mcp.tool.recall_context_memories`
  - `mcp.tool.recall_memories`
  - `mcp.tool.recall_history`
- then open:
  - [endpoints.md](endpoints.md)
- register and pass one stable explicit workspace key at project/session start; do not infer it from the current working directory
- call `read_flagged_memories(reader_id=..., workspace=...)` and then `recall_context_memories` with the same reader/workspace; receipts do not cross workspace selections
- For REST startup, use the same server pin or `X-Menhir-Namespace` header on both
  `GET /api/bootstrap/flagged` and `POST /api/bootstrap/context`. The POST body can confirm
  the scope, but setting a namespace only in the body does not match the receipt.

### Choose between recall tools

Startup context's flag inspection and stale-TODO warning use the same storage namespace as
its relevant/recent reads, including client pins. An omitted namespace remains unfiltered;
`workspace` selects bootstrap pins and is not a storage namespace. The full effective-scope
receipt feature (#116) is deferred for MVP; these corrections do not add a scope receipt.

- **Session start bootstrap** → `read_flagged_memories` then `recall_context_memories` (two-phase, returns flagged + relevant + recent)
- **Mid-task targeted search** → `recall_memories` (standalone semantic search, no bootstrap dependency)
- **How something changed / sequence of states** → `recall_history` (time-ordered drill-down, oldest first)
- **What was known at a time / how a thread unfolded** → `recall_timeline` (recorded-time navigation: at/window/around/cursor/query, optional subject thread, typed histories)
- `recall_history`, `recall_timeline` and `get_scalar_view_items` are in the `core` profile
  (`src/menhir/mcp/tool_profiles.py`). A keyless local agent gets them (#439). A client under a
  version 3 client policy gets them only if its policy selects `core`; an older policy that
  lists tools by name may leave them out (#430).
- **Token-budgeted context block** → `build_context` (packs memories + TODOs within a token limit)
- **How long since last access** → `get_client_context` (no recall, just identity + elapsed time)

### Preserve namespace presence during the default-silo transition

These examples describe the transport-to-backend boundary, not a new default-silo mode
or the final storage selection. A client
pin is resolved from trusted request context before applying read filters. With
`MENHIR_CLIENT_NAMESPACES`, use `client=default` for the default silo; an empty
assignment is ignored. Named pin values keep their case.

| Boundary | Existing handling |
| --- | --- |
| REST named reads, e.g. `POST /api/recall` and `GET /api/scalar-views/{view_uuid}/items` | The pin wins. Without a pin, a nonempty body or query value wins over the header and reaches the route's existing downstream selection. A missing, JSON-null, or empty body value (or omitted/empty query) falls back to the trimmed `X-Menhir-Namespace` header, then to no filter. A whitespace-only body or query string is truthy at this boundary; it is not the header fallback. |
| Registered MCP reads, e.g. `build_context` | The schema defaults an omitted namespace to an empty string and rejects JSON null. After schema validation, a pin wins. For this tool, omitted and empty reach the backend as no filter; nonempty strings are forwarded. The tool-search proxy uses the same registered tool. MCP resources do not have that argument; scoped resources use the pin and global-only resources can refuse it. |
| Internal REST dispatch and Python clients | For internal recall dispatch, a pin overrides the input. Without a pin, dispatch preserves the original presence and value of the JSON namespace field when calling the backend; it does not use the named routes' namespace-header fallback. The standalone SDK omits `None` fields, but its explicit empty strings survive on the wire. The bundled `BackendClient` recall delegates send JSON null by default and preserve explicit empty. This does not prove all generated or external clients omit unused arguments. |

The REST Pydantic model has `model_fields_set` before value-only scope selection;
the MCP JSON argument mapping has presence before the SDK applies schema defaults.
Do not globally change the interpretation of empty to default-only. For the next
slice, inventory deployed/generated clients that may serialize an empty default,
then choose a backward-compatible or versioned contract per endpoint. Resolve
ambiguous pin configuration separately before accepting a different pin syntax. Keep the
explicit target requirements and refusals on destructive operations unchanged.
Verify cache and receipt scope independently: startup workspace/reader receipts
are not storage scope, and timeline cursors derive their scope from the group
filter. The in-tree Hermes provider omits namespace on `/context` and `/recall`,
uses its configured namespace on writes, and caches context by session and
query. That fixed-scope cache would need an explicit scope key or invalidation
if the integration gains selectable reads. Changing alias bindings or cursor
scope requires a separate compatibility check with older cursors, authorized
scope and subject. Do not reuse unfiltered keys for explicit default.

### Decide: TODO or memory?
- **TODO** (`add_todo`): explicit task with open/closed lifecycle, optionally file-linked. Use when the item needs to be tracked and deliberately closed.
- **Memory** (`add_memory`): fact, decision, preference, or observation to recall and reason about. Use when the item informs future work but has no completion state.
- Rule of thumb: task board → TODO. Notebook → memory.

### Store a memory with code-change context
- call `add_memory` with `diff=<git diff output>` after a commit
- the diff is appended to the episode body so Graphiti can reason about what changed alongside the memory text
- use for: refactors, bug fixes, architecture changes, anything where the code change is inseparable from the decision

### Inspect runtime health without full init
- read first:
  - `mcp.resource.system.dependency_health`
  - `mcp.resource.system.metadata`
  - `mcp.resource.system.lifecycle_trace`
- then open:
  - [endpoints.md](endpoints.md)
  - [architecture.md](architecture.md)

### Investigate one episode deeply
- read first:
  - `mcp.tool.get_episode_trace`
  - `mcp.tool.watch_enrichment`
  - `mcp.resource.system.processing_queue`
- then open:
  - [endpoints.md](endpoints.md)
  - [tasks-debugging.md](tasks-debugging.md)

### When MCP tools fail or return errors

MCP tools need the HTTP backend (`menhir serve`, default port 8100). The stdio bridge (`python -m menhir.mcp.server`) connects to it and doesn't start one, so if the backend is down every MCP tool call fails.

Diagnostic steps:
1. Check `memory://system/dependency-health` — lightweight Neo4j socket check, does not require full runtime init
2. If Neo4j is unreachable: the remote `menhir-neo4j.service` on the host specified by `NEO4J_URI` is likely down
3. If Neo4j is up but tools still fail: `menhir serve` is not running — start it before retrying

The CLI hook (`menhir hook run`) bypasses the HTTP backend entirely and talks directly to Neo4j. Hook output may still work even when MCP tools are failing.

`menhir serve` runs the maintenance scheduler in-process once enrichment is ready (not under `MENHIR_BENCHMARK_MODE`). If it isn't running, enrichment stalls, but recall and ingest queuing still work.

## Recall Quality and Confidence Floor

### Legacy RRF floor (MIN_SIMILARITY_THRESHOLD = 0.15)

Recall filters the default vector lane at raw Graphiti RRF < 0.15 **before scoring**. This is not cosine similarity. Results now expose `retrieval_score_kind` and `relevance_basis=rank_score_threshold_not_similarity` so consumers do not misread the legacy tier as calibrated confidence.

- Junk/gibberish queries return zero results instead of "best of bad options"
- No amount of adjacency, recency, or prominence can override a sub-threshold score
- Borderline matches (score 0.15-0.30) still pass through but get `relevance: low`

If `recall_memories` returns empty for a real query, the query text may be too vague or orthogonal to stored content. Try rephrasing with more specific domain terms.

### Relevance tier labels

Every recall result includes a `relevance` field based on its retrieval score, which is a
rank score and not cosine similarity:

| Tier | Retrieval score | Meaning |
|------|-------------------|---------|
| high | >= 0.70 | Ranked near the top of the search |
| medium | 0.40 - 0.69 | Moderate match, contextually useful |
| low | 0.15 - 0.39 | Weak match, may be tangential |

The tier is based on that score alone, not the final combined score (which adds adjacency/recency/prominence boosts).

### When recall returns suspicious results

Flag these patterns and investigate:

1. **Junk returns high relevance** — should not happen after the confidence floor. If it does, check whether Graphiti's RRF reranker is returning inflated similarity scores for BM25-only matches (no cosine). This can happen if the embedding model is down and Graphiti falls back to bm25-only mode.

2. **Real query returns empty** — likely the query is too vague or uses terms not present in any stored memory. Check with a more specific query. Also check if Graphiti is reachable (degraded mode returns empty).

3. **Same entity always tops results** — may indicate stale `last_accessed` boosting recency, or an entity with extremely high edge_count dominating prominence. The scoring weights are preset-tunable.

4. **Structural entities in recall results** — should not appear in normal recall (they are filtered by scope). If you see file/symbol/directory nodes in recall output, the enrichment pipeline may be assigning wrong scope values.

5. **Conflicting memories both returned** — by default, memories in an unresolved conflict are hidden on plain questions about the present. Questions about the past, and questions that check whether something is still true, return them with `conflict` among their `warden_labels`, which is expected. Use `resolve_conflict` to decide between them.

### Reporting bad recall results

When you encounter recall results that don't make sense:

1. Note the query text, the returned entity names/scores, and what you expected instead
2. Store a memory with `add_memory(text="Recall quality issue: <query> returned <bad results>, expected <better results>")`
3. Check the `breakdown` field if available — the per-lane scores (sim/adj/rec/prom) reveal which lane is pushing a weak result up
4. If the issue is systemic (many queries affected), check Graphiti health and whether vector search is falling back to bm25-only

## Machine-Readable Helpers

- [mcp-tools.yaml](mcp-tools.yaml)
- [processing-states.yaml](processing-states.yaml)
