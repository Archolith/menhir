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
