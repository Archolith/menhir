# Agent operating contract

Menhir is most useful when an agent treats it as two related systems: durable semantic memory and a
structural code graph. The client must supply stable workspace, namespace, project, reader, and file
context instead of asking Menhir to guess them.

Every MCP client receives a short version of this contract as the server instructions
(`src/menhir/mcp/instructions.py`), with or without a pasted AGENTS.md block; keep the two consistent.

## Recommended session flow

1. Bootstrap in two phases. Call `read_flagged_memories` first, then
   `recall_context_memories`, using the same stable `reader_id` and registered `workspace` key.
2. Before exploring code, call `query_structure(query_type="projects")`. If the target is absent, call
   `ingest_project` before trusting an empty structural answer.
3. Use `query_structure` for files, imports, symbols, endpoints, tests, context, and dependencies. Before
   editing a file, call `blast_radius` once for that file; use `affected_tests` to choose focused checks.
4. Use targeted `recall_memories` when a decision, rejected alternative, incident, preference, or constraint
   could change the work, especially when the repository and its Git history do not record the rationale.
   Start with one focused query naming the component and the decision, and rephrase only if evidence is
   missing. Pass `file_context` and `file_context_project` for code-related questions. Recall returns
   summaries and facts, plus a separate `source_memories` section of raw source episodes by default; read
   the linked source excerpts with `get_provenance(node_uuid=...)` when wording or
   rationale matters, and distinguish recorded reasons from inference. When the question needs how
   something changed, the sequence of states, or what it was before, follow with `recall_history`
   (time-ordered matching memories, oldest first).
5. Verify stale anchors against the current file. An incomplete or stale project index makes an empty result
   inconclusive, not proof that no dependency exists.
6. At the end of meaningful work, store durable lessons with `add_memory`. Attach a bounded Git diff when
   code paths matter. Record remaining work as a todo with a repository-relative code reference.
   Use `add_preference` for standing instructions. Supply the indexed project if known.
   Choose `unknown` when unsure and mark scope explicit only when the user stated it.

### Compact recall for chat clients

By default a recall response includes up to 10 raw source memories of up to 2000 characters each; these are
deployment defaults (`MENHIR_FRONTIER_SOURCE_MEMORY_LIMIT`, `MENHIR_FRONTIER_SOURCE_MEMORY_MAX_CHARS`). Chat
clients with tight context can set `MENHIR_RECALL_COMPACT=1` on the server, or pass `compact=true` per call.
Compact mode drops per-item breakdowns and selects at most 5 source-memory hits by default, up to
the deployment limit. An explicit `source_memory_limit` still controls hit selection. Compact mode
cuts snippets to 1000 characters. Cut entries end in "…" and carry `truncated: true`.
Pass `compact=false` to get the full form.

Deployments can set `MENHIR_FRONTIER_SOURCE_MEMORY_SESSION_WINDOW` (default `0`, range
`0..5`) to add up to that many earlier and later turns from the top cosine hit's session. Expansion
requires session spreading to fill every source-memory slot without same-session backfill. Eligible
neighbors share the namespace and source filter, and duplicate UUIDs or normalized snippets are
skipped. These entries carry `is_session_neighbor: true` and are additive to `source_memory_limit`,
including an explicit limit in compact mode. A zero cosine alone does not identify a neighbor;
entries without the marker count toward the compact hit limit (including replies from older servers).
Each neighbor uses the lower of the regular content cap and
`MENHIR_FRONTIER_SOURCE_MEMORY_NEIGHBOR_MAX_CHARS` (default `800`, range `100..4000`), before any
compact-mode truncation.

Source memories are listed oldest first, and each carries a `rank` (1 = closest match to the query); `rank`
is null where no ranking was computed, such as `recall_history`. `build_context` (`POST /api/context`)
packs the ranked memories first, then adds source memories best rank first while they fit the remaining
`max_tokens` budget, skipping any that do not fit; the ones admitted are shown oldest first. With the
default budget of 2000 tokens the ranked memories usually leave little room, so pass a larger `max_tokens`
(up to 10000) when the raw sources matter.

`build_context` and `POST /api/context` also take two optional settings. `limit` (1 to 50) is how many
memories recall may return before packing; the `max_tokens` budget still applies. `counted_verdict_limit`
(0 to 50) caps counted answers so their places go to evidence. Leave either out to keep the default.
The MCP tool refuses values outside these ranges, and the REST route answers 422.

## Write discipline

- Store durable facts, decisions, corrections, verified failures, and reusable operator knowledge.
  Write a decision together with its reason and the alternative rejected.
- Do not store secrets, raw credentials, transient progress narration, or facts that have not been checked.
- For a recall-critical semantic write in the local-stdio MVP, choose `add_memory_and_track` as the
  original write. Plain `add_memory` is fire-and-forget and provides no immediate-recall guarantee.
- `add_memory` returning `PENDING` means the write was accepted, not that it will certainly finish.
  If the receipt says enrichment is pending queue recovery, the memory is already saved.
  Keep the returned episode ID. Never call `add_memory_and_track` afterward to wait on that write:
  it takes new text, not an existing episode ID, and would queue another write.
- To make a write safe to retry, give it an `idempotency_key` unique to that memory (keys are
  shared by every client of the namespace, so include something random or specific). If the call
  errors or times out before a receipt comes back, repeat it exactly: same tool, same arguments,
  same key. The retry returns the first write's episode instead of storing the memory twice. The
  same key with any other text or option is refused, and so is a retry through the other tool,
  since `add_memory_and_track` lacks some of `add_memory`'s options. If the receipt says the first
  write failed, repair that episode rather than writing again. `TEMPORAL` writes take no key.
- A write refused as `erased` was not stored because its content was erased. Do not retry it; use a
  new key only if the user wants it stored again. A write refused as `erase_in_progress` was not
  stored either; repeat the same call later.
- Use `TEMPORAL` with `valid_at` for time-bound reminders. Use workspace/namespace fields explicitly; a
  workspace bootstrap key, a semantic namespace, and a structural project key are different identifiers.
- Destructive and administrative tools require stronger authority than recall. Use the least-privileged
  client tier that can perform the task.

## Local-stdio tracked-write workflow

Make one original call, with the intended authorized namespace:

```text
add_memory_and_track(
    text="The billing service uses PostgreSQL 16.",
    namespace="billing",
    timeout_s=60.0,
    poll_interval_s=1.0
)
```

The tool returns a text summary and observed transitions; it is not a streaming subscription.
Its supported options are `text`, `source`, `timeout_s`, `poll_interval_s`, `diff`,
`turn_evidence_uuid`, `namespace`, and `role`. It does not accept an existing episode ID, `type`,
`valid_at`, `flagged`, or `bootstrap_scope`. Do not invent those parameters.

Preserve the returned `episode_id`. The status tools call that argument `episode_uuid`:

```text
get_enrichment_status(
    episode_uuid="<returned episode_id>",
    namespace="billing",
    wait=True,
    timeout_s=60.0,
    poll_interval_s=1.0
)
```

Use the same authorized namespace and client. This is an observation of the existing write,
not a second write. `watch_enrichment` is another observation tool when available. A restricted
client may not expose either tool: follow its actual tool list, scope, and allowlist, report that
completion is unverified, and do not switch identities or expand permissions to work around it.

Interpret the observed result, not an assumed outcome:

| Result | Meaning and next action |
| --- | --- |
| `PENDING` | Queued work was observed; completion and worker health are not established. |
| `ENRICHING` | The stored state records a claimed job; this is not proof a worker is alive. |
| `READY` | Enrichment reports completion; verify the needed fact through recall/context separately. A query is not guaranteed to retrieve it. |
| `FAILED` | Enrichment reports a failed attempt/state, not deletion or necessarily permanent failure. Inspect the existing episode and use authorized repair/retry, not duplicate ingestion. |
| `timed_out: True` | The observation window expired; it did not cancel the queued write or prove it failed. Continue observing the same episode. |
| `not_found`, `UNKNOWN`, or tracking unavailable | Completion is unverified. A missing/failed status read does not prove the accepted write failed. Preserve its receipt; do not resubmit based only on this observation. |

An empty immediate recall after plain `add_memory` is not evidence that the write failed or that
no memory exists. Likewise, a status read is not a relevance test. Do not claim recall succeeded
until the needed fact actually appears in an authorized recall/context result.

When the write requires options supported only by `add_memory`, use that original write followed
by status observation of its returned episode ID, subject to the supported feature contract and
client permissions. `add_memory(type="TEMPORAL", valid_at="YYYY-MM-DD")` is different: it writes
a time-bound memory directly and bypasses graph enrichment. Do not require a queued episode or
an enrichment `READY` transition for that path. Retention/flag semantics remain governed by the
separate MVP retention work; this workflow does not certify them.

## Menhir as a Beacon memory provider

> **Deferred after the MVP (#120).** `get_beacon_evidence` and `menhir beacon generate` ship in
> 0.3.0 but are not part of the supported MVP surface; their behavior may change.

Beacon builds beacons; Menhir answers what it has indexed. The read-only MCP tool
`get_beacon_evidence(project_id | repository)` returns a `beacon-memory-evidence-1.1` document for one
indexed project, bound to the repository and git commit it was indexed from. Beacon calls it:

```bash
beacon build --repo . --memory https://memory.example.com/mcp-http --memory-project <project_id>
```

`project_id` is the project's stable Menhir id (`structure_project_id`); `ingest_project` reports
it (`Scanned shop (project_id=...)`). Instead of an id the caller may pass the checkout's
`repository` origin: Menhir serves the one indexed project that recorded it, and when several
checkouts of that repository are indexed it refuses and lists each one's id, name and root. Identity
lives only in Menhir's graph -- Menhir writes no identity file into the checkout. Menhir serves evidence
only from a complete index of a clean checkout: index after committing, or the tool refuses
("indexed from a checkout with uncommitted changes"). A new commit with no file changes keeps the
index and moves only the recorded commit. The tool reads the graph only -- no filesystem, git or
writes -- and is available to readonly, agent and operator clients.

The older `menhir beacon generate` path below is kept until Beacon's end-to-end lane runs
against this provider.

## Beacon generation (issue #120)

`menhir beacon generate PROJECT --repo ABSOLUTE_ROOT --beacon-python PATH` generates
`beacon.generated.yaml` in the repository root from Menhir-held indexed project knowledge.
Generation is conservative and fails closed: it requires an intact, complete index whose
recorded root matches the requested repository, a scan fingerprint, an indexed project
description, and at least one indexed canonical document. It never invents purpose, commands,
guardrails, or concepts to fill schema fields. The description must come from the
first paragraph of `.agent/README.md`, `CLAUDE.md` or, failing both, the root `README.md`: a
repository with none of them is refused (the `"<stack> project"` placeholder the overview shows
for such projects is display text, not indexed purpose).

The evidence document Menhir hands to Beacon labels the project `experimental`, not `current`,
and Beacon carries that through to the manifest's `project.status`. That is the only status the
evidence contract lets Menhir set: Beacon's projection (at the pinned revision) hard-codes
`status: current` on the structure concept, its sources, and every canonical doc. Read those as
"current as of the cited scan fingerprint and git HEAD", not as a claim about the checkout now.
Menhir bookends its graph reads with the structure-writer revision and rechecks the graph, the
filesystem, and the repository's git HEAD/origin immediately before publication, but arbitrary
repository editors do not share that lock. The artifact is therefore a verified point-in-time
projection of its cited scan fingerprint and HEAD, not a claim that the checkout remains current
after publication. An empty commit is a change: it moves the HEAD the manifest cites, so a refresh
after it republishes even though the scan fingerprint is unchanged.

- The output is always the sidecar `beacon.generated.yaml`, never a hand-authored `beacon.yaml`.
- Initial generation refuses an existing output. Refresh requires `--refresh` plus
  `--expected-sha256` matching the existing generated file; foreign or hand-edited outputs are refused.
- The Beacon package lives in a separate interpreter (`--beacon-python`) because Menhir and Beacon
  require incompatible `archolith-mcp-framework` versions. Install the same contract revision CI
  uses: `pip install "git+https://github.com/Archolith/beacon.git@1cc3352b90004f3b76f1c5ed49ee4235c606a52f"`.
  That revision provides `beacon build --menhir-evidence`; the PyPI `0.1.0` package does not.
  Menhir never imports Beacon directly; every artifact is serialized and validated by Beacon's own
  parser and validator before publication.
- The published manifest passes `beacon validate` with zero errors and serves through Beacon's stdio
  server (`BEACON_MANIFEST_PATH=<path> beacon`).
- The Beacon child runs with a minimal allowlisted environment (PATH, the OS runtime, home, temp,
  locale, `PYTHONUTF8`-class switches). Menhir's own secrets (`NEO4J_PASSWORD`, API keys, auth
  tokens) never reach `--beacon-python` or the git it spawns.
- Expected refusals (`re-ingest first`, freshness or CAS refusals, an unusable interpreter, a
  Beacon build/validate failure) print one `beacon generate refused: ...` line and exit with
  code 2; a traceback means an unexpected error.
- **First ingest after a scanner schema bump is a full re-scan** of every project: the
  schema version is part of the scan fingerprint, so stored fingerprints are invalidated. That
  re-scan indexes the `.agent` orientation docs as `document` entities (and prunes them again
  when the files are removed), so overview entity counts change once per project. Generation
  refuses until that re-ingest has happened (`re-ingest first`).

## Failure behavior

- If Menhir is unavailable, do not pretend its history or structural graph was checked. Continue only when
  the task can safely rely on current local evidence, and state the limitation.
- If a project is missing from `query_structure(query_type="projects")`, ingest or re-ingest it before
  relying on project-scoped queries.
- If recall marks a file anchor stale, inspect the current file before acting on the memory.
- If tool discovery is incomplete, use the MCP client's tool discovery mechanism instead of inventing a
  tool name or argument.

## After a server deploy

- A Menhir started with `MENHIR_STARTUP_SCOPE=production` serves `/readyz`; other startup scopes do not.
  Anyone can read its status. `build.version`, `build.commit` and `build.mcp_metadata_sha256` appear only
  for a caller sending a bearer access token the MCP endpoint would accept. The built-in authorization
  server issues those only through the authorization code and refresh token grants, so use a token from a
  client's OAuth sign-in.
- The same caller also gets a `provider` block. `provider.degraded` lists `provider_quota_exhausted`
  when the LLM or embedding provider refused for billing (or a breaker is hard-open for it), and
  `provider_auth_failure` when it rejected the credentials. Neither changes `status` or the 200/503
  code: the server still answers recall from keyword search, and a restart does not fix billing. The
  billing breaker probes the provider again every 5 minutes and closes once a call succeeds, so adding
  credit needs no restart. The block reads the flags and breakers of the process that answers the
  request. `menhir serve` runs one worker, and that worker also runs the ingest queue and the
  maintenance scheduler, so the block reflects ingest and recall. A deployment that splits HTTP from
  ingest across processes would see only the HTTP process's state there.
- After a deploy, set `MENHIR_READYZ_TOKEN` to such a token and run
  `python scripts/release/check_served_metadata.py <base-url>` (add `--expect-commit <sha>`) to confirm
  the server serves the instructions and tools this package expects. The script sends the token only over
  HTTPS or directly to loopback, never through a proxy in plain text.
  The script is not in the wheel: run it from a checkout with menhir installed at the version the
  server should run, since it computes the expected digest locally. If the server runs with snapshot
  receive mode on, pass the same mode with `--snapshot-mode`. Exit codes: 0 match, 1 a compared field
  differs, 2 the check could not be made.
- MCP clients read server instructions and the tool list when they connect, so they pick up changes only
  after reconnecting. `/clear` in Claude Code does not reconnect; restart the session or reconnect the MCP
  server.
- To see which build a connection was opened against, read `serverInfo.version` from `initialize`. A
  release image reports the version plus the first 12 characters of its commit as SemVer build metadata,
  for example `1.2.3+43e693f6b821`; a server without `MENHIR_RELEASE_COMMIT` reports the version alone.
  If it differs from `/readyz`'s `build.commit`, the connection predates the deploy: reconnect.

## Ready-to-copy default

The maintained, paste-ready instruction block is
[`templates/AGENTS.menhir.md`](templates/AGENTS.menhir.md). Keep it short in consumer repositories and link
back here for explanation instead of duplicating the full Menhir reference documentation.
