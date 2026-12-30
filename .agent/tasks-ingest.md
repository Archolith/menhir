# Tasks: Ingest

Use this file when the work is about how memories enter the system, move through enrichment, or are stamped into graph state.

## Common Tasks

For the default-silo migration, see the
[TurnEvidence historical identity checks](workflows/turn_evidence_identity_checks.md)
before changing retry keys or storage bindings.

### Plan a versioned ingest migration ([ADR 0011](https://github.com/Archolith/menhir/pull/1040))

Slice 1 of [#469](https://github.com/Archolith/menhir/issues/469) delivers a file-only operator
command. It reads a local snapshot manifest, reports the coverage the manifest can substantiate,
and optionally compares it with a target contract. The preserved LongMemEval-S pilot supplies
legacy aggregate evidence. Missing stage receipts stay unknown, including for READY episodes.

The planner uses source identity and namespace, a semantic version and input digest for each stage,
and upstream dependencies to classify potential work. A version change suggests a candidate action
for review. Reuse requires recorded complete coverage and compatible upstream inputs. Keep the
coupled Graphiti path as one unit until its replay seams are proven. The planner has no apply path,
graph schema change, or live ingest gate.

Verify with synthetic manifests covering compatible, changed, disabled, incomplete, and unknown
stages, then run the CLI against the preserved pilot without contacting Neo4j or a model.

```bash
menhir ingest-plan SOURCE.json
menhir ingest-plan SOURCE.json TARGET.json
```

Both forms emit JSON. A successful command exit means the report was generated. Check
`compatibility.stage_counts.blocked` and each stage's reason before acting on the report.
The command never opens inventory paths referenced by the manifest.

Native manifests use integer `manifest_schema_version: 1` and require `generation`,
`dataset_sha256`, `namespaces`, the producing `menhir_version` and `graphiti_version`,
`graph_schema_version`, and a `stages` object. See the schema in
[`ingest_manifest.py`](../src/menhir/domain/ingest_manifest.py).
Each stage declares `version` (the semantic contract) and `inputs_sha256` (the digest of applicable
external inputs, such as effective settings, prompt versions, ordering, evaluation time, and the
revision of any relevant candidate universe). An omitted stage or digest without supporting
evidence should never be inferred from a build ID. Omit the whole stage if the contract is unknown.
Record `enabled: false` separately from evaluated coverage.

Source coverage is scoped to that stage, generation, contract and input digest. A reportable
coverage object includes a work `unit`, the `expected` count and `outcomes` counts that sum to
`expected`. Count each unit once as `complete`, `no_output`, `unknown`, `stale`, `failed`, or
`blocked`. Target contracts must omit coverage because they describe the intended state; the planner rejects a target that declares it.
The planner groups Graphiti extraction, resolution, and temporal writes as one stage. A blocked
or disabled dependency blocks its enabled downstream stages. Dataset, namespace, or graph schema
changes block reuse, as does a source receipt inventory that withheld a namespace during an
active erasure. Coverage with `expected: 0` never counts as complete. Model-call estimates stay unknown whenever work is proposed or blocked.

`ingest-plan` checks version changes against the registered compatibility decisions in
`menhir.services.ingest_stage_contracts` (`CompatibilityRegistry`, `domain/ingest_compat.py`). A stage
or graph schema version change with no decision blocks that stage and its dependents. A
`compatible` decision still requires matching inputs and coverage. A migrating decision sets the
action and is reported with its evidence. `propagates=False` keeps dependents from being forced into
work, but only when the inputs are unchanged. Graphiti version changes stay blocked. Calling
`plan()` without a registry keeps the older behavior, where a version change only suggests
candidate work. For adding a decision when a stage version changes, see the release checklist in
`docs/runbooks/release.md`.

The preserved pilot uses `1.0.0-adr0011-baseline`. Its aggregate counts and validation result
are reported as legacy observations. Use that file as the source. It contains no portable proof of
per-stage compatibility.

### Capture receipts during ingest

The first runtime boundaries are queue-node creation and the worker's source-memory embedding
write. Keep receipts on the existing episode. Write each receipt in the same graph statement as
its artifact so retries and conditional-write failures cannot create a receipt on its own.
Reuse the scrubbed episode and stored vector as the retained artifacts. This boundary needs no
second copy of text, prompt, response, or vector.

Test duplicate submission, failed embeddings, a content change before the write, a maintenance
writer with no input receipt, and erasure. Graphiti's coupled stage and the other downstream
stages still require a separate compatibility and retention decision.

In the graph, queue creation stamps `ingest_source_capture_version` on the scrubbed source.
The worker stamps `ingest_embedding_input_version`, `ingest_embedding_input_sha256` and
`ingest_embedding_input_at` when it stores a new source-memory vector. The vector, existing model
label and write time stay on the same node. `ingest_embedding_input_at` holds the same value as
`content_embedding_at`. A process older than the receipts replaces the vector and its write time
without touching the receipt, so the exporter credits a receipt only while the two times match.
Under the namespace erasure fence, the write requires the episode to hold the same content read
before the model call. Erasure removes the receipts with the artifacts. Embedding repair and
`scripts/backfill_episode_embeddings.py` prepare text the same way and record the same receipt.
An unreceipted write clears any previous vector receipt. A skipped stage, a failed embedding,
or a legacy vector is never credited as observed. `tests/test_source_embedding_input_version.py`
pins the preparation to `SOURCE_EMBEDDING_INPUT_VERSION`; a preparation change fails it until
the version is bumped.

The embedding receipt proves which preparation version and input produced the recorded vector.
A model label alone does not establish provider revision or replay compatibility. These fields
do not satisfy coverage for Graphiti extraction, resolution, or downstream writers.

### Export runtime receipt counts

The exporter reads an explicitly named snapshot database and scans the namespaces listed in a
native manifest. It emits planner-compatible JSON with aggregate counts from that snapshot.
The operator supplies the dataset, generation, and producing versions. The query cannot
establish dataset membership or causal dependencies, so stage coverage stays unknown, except for
source-memory vectors (below).

Use one read statement to count visible queue artifacts and their recognized receipts without
exporting episode text, digests, or vector values. Exclude Graphiti twins, evidence projections,
and erased or marked episodes. Withhold counts from any namespace with an active erasure fence.
Verify those boundaries, an empty namespace, and the planner round trip on disposable Neo4j.

```bash
menhir ingest-export CONTRACT.json bolt://127.0.0.1:17690 > SOURCE.json
menhir ingest-plan SOURCE.json TARGET.json
```

Point the Bolt URI at a frozen restore. Set the snapshot credentials and database through
`NEO4J_USER`, `NEO4J_PASSWORD`, and `NEO4J_DATABASE` in the environment.
The exporter never connects to the configured default URI. The contract uses the native manifest
format above. Its declared scope and versions appear in the export. Only `embeddings` is kept
from the declared `stages`. Every other declared stage is dropped, because the graph inventory
cannot establish its contract.

`embeddings` carries observed coverage (`basis: observed_snapshot`) over the population the
embedding repair would embed (`source_embedding_population_cypher`, shared with the listing).
Each unit is counted once:

- `complete`: a vector from the configured embedder model with a current, time-bound receipt.
- `failed`: the repair's failure threshold is reached.
- `unknown`: still in the pipeline, or a vector with no receipt.
- `stale`: everything else (a vector from another model whatever its receipt, missing vector,
  older receipt, receipt invalidated by a later writer). A missing vector stays `stale` rather than a new outcome, because a new outcome would
  change the manifest schema and neither label is usable.

The expected model is the embedder recall uses (`ProviderConfig.for_graphiti_embedder`), so run
the export with the same embedder settings as the snapshot's runtime. An unresolved model
withholds coverage. An erasing namespace withholds the whole stage's coverage, so it stays
unknown. The fence is read before and after the scans, which narrows but does not close the race
on a live database: use a frozen restore. When the contract's `embeddings` version differs from
this build's declared version, every unit is reported `stale`. The `basis` label does not change
what the planner accepts.

`ingest-plan` blocks a target stage whose version differs from what this build declares
(`DECLARED_STAGE_VERSIONS`), so a copied old manifest cannot plan `preserve` for work this build
would redo.

Projection coverage is not exported. The T5 scalar lifecycle (`ScalarStateProjectionMaterializer`)
is not constructed by any runtime, so a realization audit would report unknown on every real
snapshot. Consolidation and admission stay census-only.
Optional consolidation receipt: `MENHIR_PERSONAL_MEMORY_SCALAR_EVALUATION_RECEIPTS_ENABLED`
(default off) stamps fully read user turns in the cursor-advance statement, with a digest of the
extraction settings (`scalar_evaluated_inputs_sha256`). A turn the builder cut is not stamped;
an exact duplicate it dropped is stamped through the copy it read; turns under 8 characters are
never perceived and never stamped. The planner does not read it yet.

The optional `receipt_inventory` section records the recognized source and embedding input versions
and counts per namespace. It separates existing vectors from vectors with a recognized receipt.
A namespace withheld because of an active erase is represented by `null`. An empty namespace
has counts of zero. The query checks receipt shape; it does not rehash the content or validate
provider revision, dataset membership, or historical graph state. Graphiti replay capture is
still required before resuming benchmark ingests.

For an LME benchmark snapshot set `GRAPHITI_EMBED_PROVIDER=openai`. The default environment
resolves no embedder model, so every unit reports `unknown`.

### Re-embed a restored snapshot (`ingest-apply`)

For benchmarks and offline use only. It has no MCP tool and no scheduler job. It is a
stage-local repair: each in-scope vector is brought to the episode's current stored content and
gets a receipt bound to that content. It makes no claim about upstream stages, so it does not
need the planner to approve them. The planner still blocks `embeddings` on a real export, because
source coverage is unknown there. Treat the result as repair, not reuse.

```bash
menhir ingest-apply SOURCE.json TARGET.json bolt://127.0.0.1:17690 --stage embeddings \
  --namespace ns-a --namespace ns-b                          # dry run: targets + manifest SHA
menhir ingest-apply SOURCE.json TARGET.json bolt://127.0.0.1:17690 --stage embeddings \
  --namespace ns-a --namespace ns-b --apply --approval-sha <sha> \
  --max-embed-calls 20000 --offline-snapshot
```

- Targets are settled (READY/FAILED) episodes in scope whose vector is missing, receipt-less,
  stale, or from another model. Erased, marked and evidence-projection episodes are excluded.
- The dry run writes nothing and calls no embedder. Its SHA covers the snapshot identity
  (`db.info()` id and creation date), the namespaces, the model, the embedding input version, the
  embedding dimension and the target uuids. `--apply` refuses unless the live listing reproduces
  that SHA. On a resume, the run journal must already hold the SHA, and the snapshot, scope,
  input version and dimension must match the approved run.
- The target approves the embedder: its embeddings `inputs_sha256` must equal the digest of the
  resolved model, input version and dimension. Both the dry run and `--apply` refuse otherwise,
  and the refusal prints the expected digest.
- `ingest-export` records the graph's `store_id`. Both stages refuse a graph whose id differs
  from the source manifest's. Older manifests without `store_id` are not checked.
- A run that fails with an unexpected error (a graph error, Ctrl-C) is left INCOMPLETE and
  unleased, so it can be resumed at once.
- The command refuses to start on a namespace that is erasing or still has PENDING/ENRICHING
  episodes. If erasure starts mid-run, that namespace is excluded and the run ends INCOMPLETE.
  Each write re-checks the erasure fence, the content (CAS) and the listed vector timestamp, so a
  concurrent edit or writer is refused rather than overwritten.
- The journal is `ingest_apply_runs` in the telemetry DB (`--journal-db` overrides it). It holds
  the approved targets, the snapshot and scope digest, and the counts. Inputs are sent in one
  embeddings request per page (up to 200 inputs and 600,000 characters). `--max-embed-calls`
  and `embed_calls` count inputs, not requests, and a request's inputs are counted before it is
  sent, under a 300 s token lease. A failed request is retried one input at a time; the retries
  count again against the budget. A crashed run can be resumed once the lease lapses. A crash
  between counting a request and its writes can repeat that request. The lease is also
  renewed on every page, during the final recount and while receipts are produced, so a long
  run with few calls keeps it. A run is APPLIED only
  when a recount finds no approved target still needing work. Re-running an APPLIED run
  recounts too: if work is back (a re-restored copy keeps the store identity, so the SHA
  matches), it is refused; pass a new `--journal-db` to apply it again. Both stages do this.
- Exit codes: 0 applied or dry run, 3 incomplete (budget, failures or erasure; resume), 2
  refused, 1 cannot reach the snapshot.

`--stage projections` rebuilds scalar Views (scalar_state, plus scalar_history when enabled).
It needs `--as-of` (an ISO time with an offset) and, with `--apply`, `--max-rebuilds` instead
of `--max-embed-calls`. It makes no model calls.

- Targets are (kind, namespace, subject) for every in-scope subject with a typed assertion or a
  current scalar View. The SHA also covers `--as-of` and the fold settings: counting, count
  match and scalar history, read from the environment.
- Work runs through the existing `ViewProjectionRepair` queue. There is one receipt per target,
  keyed by the SHA. The run claims only its own receipts, and no other claimer takes them: a
  claim without an operation id (the consolidation scheduler) skips `INGEST_APPLY_SCALAR_REBUILD`
  receipts. The rebuild is evaluated at the pinned `as_of`. A receipt completes only while its lease is held and the namespace fence
  generation is unchanged. The SHA and a resume also bind the projections stage version. The run
  is APPLIED when every approved receipt is complete. A resume refuses if receipts the run
  already produced are gone (an erasure purge deletes them in its scope); re-run the dry run.
  An INCOMPLETE run names why it stopped: `receipts_leased` when another owner's receipt
  leases are still live, `not_rebuilt` when receipts were left failed or terminal. It stops
  after two passes in a row with no completions.
- Counter, timeline and admission_audit Views are not rebuilt.
- Not fenced: the scalar View writer does not check the erasure fence. A rebuild racing an
  erasure could write a View from assertions that are being erased. Scope is re-read before
  every pass, but `--offline-snapshot` (no runtime attached, so no erasure) is what makes the
  run safe.

### Define the Graphiti replay receipt

Keep the coupled extraction and resolution stage as one compatibility unit. The versioned
receipt identifies the source episode and causal position, the producer and effective model
and prompt contracts, and the fingerprints for the effective input, causal prefix and candidate
universe. A replayable outcome points to a permitted observation by schema identifier and content
digest. A valid empty outcome still needs an observation. Failed and unavailable outcomes cannot
carry replay artifacts.

Keep the JSON Schema generated from the typed model. Verify reuse with synthetic observations,
changed dependencies, invalid artifacts, and erased evidence. This step specifies the contract
and verifies offline eligibility. The runtime can record its capture outcome once the existing
publish fence proves a linked Graphiti twin. Keep that marker separate from a full replay receipt.
Preserve the erasure and rollback behavior of the same graph transaction.

The [generated JSON Schema](../docs/graphiti-replay-receipt.schema.json) is checked against
[`GraphitiReplayReceipt`](../src/menhir/domain/graphiti_replay_receipt.py) in tests. Regenerate it
from the worktree using the installed source package:

```bash
python -c 'import json; from menhir.domain.graphiti_replay_receipt import GraphitiReplayReceipt; print(json.dumps(GraphitiReplayReceipt.model_json_schema(), indent=2, sort_keys=True))' > docs/graphiti-replay-receipt.schema.json
```

The receipt holds opaque references and fingerprints. Identifier fields accept at most 128 characters with no whitespace, path separator, `=`, quote, bracket, brace or comma. Store no raw prompt, candidate list,
observation payload, credential, or file path in it. Fingerprint the actual request inputs,
including evaluation time when it affects semantics, and the ordered causal prefix.
Fingerprint the candidate universe, including when candidate search returns nothing.
Missing proof makes the receipt unavailable for reuse.

`load_graphiti_observation` checks independent current source and dependency state before lookup
and checks it again before returning a validated payload. Its caller supplies a mapping of typed adapters keyed by observation schema id and a namespace-scoped artifact lookup.
A missing adapter for the current schema, or any failure of the state or artifact lookup, blocks reuse before a payload is returned. This is
an offline comparison. A future writer must still use the runtime publication fence and apply
current admission and erasure rules before making a derived result visible.

The Graphiti publish transaction writes a schema-versioned capture marker on the linked twin.
A collapsed extraction records `failed`. Other fenced publications, including empty results,
record `unavailable` until the runtime can substantiate the replay dependencies and retain a
validated observation. The marker carries no artifact reference and supplies no stage coverage.
Rollback discards it with the twin. The exporter counts markers only on matching, visible twins
within the same namespace, and the erasure cascade removes them from retained tombstones.

The same statement also writes dependency fingerprints on the twin (digests only, no text):

- `ingest_graphiti_causal_prefix_sha256`: the prior episodes in the order Graphiti presented
  them. `READ_CONTEXT {kind: 'previous_episode'}` edges carry that order as `position`.
- `ingest_graphiti_request_count`, `ingest_graphiti_requests_sha256` and
  `ingest_graphiti_request_models`: the chat requests whose results the call used. Each digest
  is of the request exactly as handed to the provider (after model-profile shaping, with
  provider extras and service tier) plus the endpoint: `openai_calls` notes the shaped kwargs
  for the caller to digest once the call succeeds. Every attempt that returned a response is an
  entry with an ordinal (earlier entries with the same digest) and an outcome, `ok` or
  `invalid_response`; a retry's failure text is also in the retry prompt, so it is part of
  that attempt's digest. An attempt that ended without a
  response (timeout, connection or HTTP error) leaves the log `incomplete` unless an identical
  request is recorded later. The combined digest is over the sorted `(digest, ordinal)` pairs,
  so it says which requests were made, not in what order. `OpenAIStyleChatBackend` (fact repair,
  merge judge, rehydration in `llm.py`) records the same way. Under replay capture the ingest worker binds the log around the
  whole extraction job, so those post-publish calls are in it; without capture each
  `add_episode` call has its own log, as before #469. The twin fields are
  written at publish, so they hold what had been recorded by then.
- Embeddings: `BreakerGuardedEmbedder.create` / `create_batch` is the one choke point. It records
  every input as `(model, dimensions, base_url, sha256(input), source network|cache,
  sha256(float32 vector after the dimension cut))`, so a cache hit and a miss digest the same and
  batching does not matter. `GraphitiClient.embed_query` records only on its fallback branch. A
  failed embed, an embedder that is not the guarded one, or a `create` with a list of several
  inputs (only the first vector comes back) leaves `ingest_graphiti_embed_status` `incomplete`.
  `ingest_graphiti_embed_inputs_sha256` and `ingest_graphiti_embed_vectors_sha256` are over the
  sorted entries (`source` left out).
  `not_captured` when no log was bound.
- The anchored-time resolver and attach check, which call the raw client inside `add_episode`,
  are recorded the same way. With a log bound they skip their LRU cache, so every call is a real
  request with its own digest.
- `ingest_graphiti_request_log_status`: `complete` (the request fields hold; a count of 0
  means no request was made), `incomplete` (a request succeeded with nothing noted, could not
  be digested, or an anchored-time call timed out or failed, so the extraction ran without its
  answer; request fields null), or `not_captured` (no log was bound; request fields null).
- `ingest_graphiti_request_digest_version`: the version of the digest inputs. Version 4 adds the
  `(digest, ordinal)` set and embedding fingerprints; 3 digested the request as sent; 1 and 2
  digested selected fields before shaping. Versions do not compare.

Rollback discards them with the twin. The erasure tombstone removes them.

### Candidate universe capture (#469 Phase 2)

`MENHIR_GRAPHITI_REPLAY_CAPTURE` (default `false`; `MemorySettings.graphiti_replay_capture`, passed to the worker through `configure`) binds a `CandidateCapture`
(`infrastructure/graphiti_candidate_capture.py`) around the whole extraction job (gate to READY).
Replay is bench-only for now: production leaves it off, and with it off extraction runs exactly
as before #469. With it on, `add_episode` also passes `prompt_attributes='declared'` (D9) when
the installed fork accepts it, so the extraction prompt carries only declared attributes.

- What is recorded, as content digests taken at record time (name, labels, summary, attributes,
  group; edges: name, fact, endpoints, times, attributes; never the uuid or the embedding): the
  context episodes, the endpoint and name lookups, every node pool and edge pool Graphiti built
  (post candidate filter), and the Menhir hook reads (canonical and inferred self lookup, stored
  edge `said` and source, the full correlation `search_scored` list, correlation hit, cosine, co-mention and merge metadata). Empty pools
  count. Items are keyed `(kind, key, ordinal)`; ordinals are assigned over the sorted content,
  so concurrent arrival order does not matter. The pool order itself is part of each digest.
- Under a bound capture the vector search uses the exact scan, never the ANN index (D4), and the
  ANN queries break score ties by uuid.
- Guard (D7): a View or structural node that reaches a pool marks the capture `incomplete`
  (no query change). A missing reference time or a relationless-repair episode without a
  recorded time (the wall-clock fallbacks) does too.
- Fork seams: `resolution_trace` is passed when the installed fork accepts it, otherwise the
  capture is `not_captured`. `uuid_seed=<twin uuid>` is passed when capture is on (D5). When the
  receipt carries a declared self-subject endpoint or an inferred endpoint, the bind may put the
  namespace's canonical or inferred self uuid on an extracted node (ADR 0010); both go in
  `uuid_seed_preserve` (Archolith/graphiti#41), so the reseed keeps that node's uuid, uses up its
  index, and seeds the rest. A fork without that parameter would overwrite the reserved uuid, so
  there the call runs unseeded and is `incomplete` (`uuid_seed_conflicts_with_self_bind`). The
  earlier "rare" estimate counted self-marked nodes, not episodes: D8 had 1 self-bound episode in
  12. The anchored-time report is re-keyed to the reseeded edge uuids before
  `decide_edge_expiry` and the persist step read it, `anchor_ref` included (a result anchored on
  another fact names that fact's edge; before the fix it kept the pre-reseed uuid).
- BM25 rankings: BM25 scores use statistics over the whole Neo4j fulltext index (other
  namespaces' documents, deleted documents not merged away), so another database ranks near-ties
  differently. Without the source's ranking, a replay sends another edge-invalidation prompt
  (`miss`) or gets another correlation pool (`differs`). `capture_candidates` binds Menhir's
  `FulltextRanking` hook
  (`infrastructure/graphiti_fulltext_ranking.py`, through `_FulltextRankingHook` in
  `graphiti_candidate_capture.py`; it used to be a fork module). It
  records each node or edge BM25 lane call's ranked uuids by key digest (lane, query, group ids,
  limit, filter; no query text kept) and arrival ordinal. The observation holds them as
  `fulltext_rankings`; they are inputs, so the universe digest does not cover them. There is no
  fork feature check any more: the hook is always bound, so the old `incomplete` reason
  `fork_lacks_fulltext_ranking` no longer exists in the code. The cosine
  lanes scan stored vectors and need no record.
- Twin fields, written by `MenhirPublishFence.after_write` under the existing namespace fence
  lock: `ingest_graphiti_publish_seq` (per-namespace, strictly increasing; a rollback also undoes
  the counter; a twin that already has one keeps it), `ingest_graphiti_candidate_status`
  (`complete`, `incomplete`, `not_captured`), `ingest_graphiti_candidate_incomplete_reasons`
  (the sorted code-defined reason slugs when `incomplete`, else null; removed on erasure) and
  `ingest_graphiti_universe_sha256` (set only
  when `complete`). The twin digest holds what had been read by publish; reads after it
  (correlation) are in the capture object only. The erasure tombstone removes all four.
- Extraction stage contract: production declares `graphiti` version 1. Under capture the contract
  is version 2 (`GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION`, compatible with 1), recorded on
  replay receipts; production moves to 2 after the hold lift.

Still open: the candidate universe seen by resolution, including candidates that were never
selected, and retention of an accepted observation. Capturing the first needs a change to the
Graphiti fork; the second needs a new erasure-classified content store. Until both exist, every
receipt stays `failed` or `unavailable`. Keep the ingest hold in place.

### Replay a captured episode (#469 Phase 4b)

- Serving and tripwires: `infrastructure/graphiti_replay_serving.py` (`ReplayContext`, `serve_chat`,
  `serve_embeddings`, `serve_fulltext_ranking`, `trip_network`). A BM25 call the observation holds
  no ranking for is a `miss` (`fulltext:<lane>:<key>#<ordinal>`); a served uuid the target lacks is
  `differs: candidates`. Verification points: `publish_fence.after_write` (point 1,
  `differs: candidates`) and `enrichment_steps._mark_ready_replayed` (point 2,
  `differs: finalize_candidates`).
- Twin receipt fields (4a) plus, on a replay target only: `ingest_graphiti_observation_store_id` and
  `ingest_graphiti_replayed_from` (the source twin). A source whose receipts are references is refused.
  So is a source whose `ingest_graphiti_model_identities` name a model the replay's configuration
  does not call (`refuse_model_mismatch`; the configured set is the Graphiti chat, reranker and
  anchored-time models). Base URL is not on the receipt, so the same model on another endpoint
  still stops at its first miss.
- Service: `services/graphiti_replay.py` (`replay_episode`, `apply_replay`, `approval_sha`);
  CLI: `menhir ingest-replay SOURCE.json SOURCE_BOLT TARGET_BOLT --namespace NS [--apply
  --approval-sha SHA --offline-snapshot --sidecar PATH]`. Outcomes: `unchanged | differs | unavailable
  | miss | not_reached`, stored in `graphiti_replay_outcomes`.
- Version migration, Phase 2 (#469): the request digest (version 5) leaves out
  `ANSWER_NEUTRAL_REQUEST_FIELDS` (`service_tier`, transport `timeout`), so a snapshot built on one
  service tier is reused on another; every other kwarg and the endpoint stay in. Each observation
  attempt carries its `prompt_name`, and the observation carries `prompt_fingerprints`
  (`infrastructure/graphiti_prompt_fingerprints.py`: the CRLF-folded sources that render each
  prompt, with shared helpers, the Graphiti adapter and the model profiles). Fingerprints only
  estimate what a migration will pay again; the request digest decides reuse. Snapshots captured
  under digest version 4 replay only under their own build.
- Version migration, Phase 3 (#469): `ReplayContext` mode `migrate` (`graphiti_replay_serving.py`)
  runs the current code over a source snapshot. A held answer (match key and ordinal) is served;
  a miss reserves its cost bound (`infrastructure/model_prices.py`, standard-tier rates, an
  upper bound on Flex) against the run's `MigrationBudget` before it is sent
  (`ReplayBudgetExhausted`, a `BaseException`, past the cap), settles from the response's usage,
  and goes to the run's `PaidAnswerStore` (`graphiti_migrate_paid_store.py`) before the caller sees
  it; a resume loads those answers first, so nothing is paid twice. Embeddings are served per
  text for the same model and dimensions; only the gaps are paid. Rankings are served (and now
  recorded into the target capture, F-A) only while the namespace is source-identical; any paid
  call or a ranking the source did not run leaves that state for good. At the verification
  points a mismatch under changed code leaves it, under unchanged code it is a divergence; a served
  ranking naming items the target lacks stays a divergence (fail closed). The migrate gate
  (`authorize_migration` plus `_migration_changes`) refuses source, access, observation integrity,
  stage contract, another request digest version and another embedding model or dimensions (M8);
  build, prompt bundle, Menhir build, chat model, effective inputs and the settings fingerprint
  (`config/result_settings.py`, an allow-list kept on the observation as `settings_sha256`) mark
  the code changed instead. A candidate digest version is not recorded on its own; a bump changes
  effective inputs, so it counts as changed code. Embedding paths outside the Graphiti embedder and
  `openai_calls.create_embedding` are not charged (`trip_network` is a verify-only backstop).
  Accepted limits: paid vectors are not kept, so a resumed episode pays its embedding gaps again;
  the run journal, not the paid store, carries spend across a resume; a cancelled or timed-out
  paid call is charged at its reservation (it may have been billed); an older build cannot parse
  an observation carrying `settings_sha256` and refuses it (fail closed on a rollback).
- Version migration, Phase 4 (#469): `menhir ingest-migrate` (`cli/ingest_replay.py`, sharing
  `ingest-replay`'s run) migrates a captured snapshot into an empty target in publish order, under
  a hard `--max-spend`. The dry run prints the approval SHA (it covers the cap, the settings
  fingerprint and the price table) and `estimate_migration`: the recorded cost of attempts whose
  prompt fingerprint changed (`direct_usd`) and of everything from the first change on in each
  namespace (`cascade_ceiling_usd`). At READY a migration takes the normal capture path: it stages
  its own observation in the process sidecar and writes a full receipt plus
  `ingest_graphiti_migrated_from` (`<source store id>:<source observation sha>`); an incomplete
  capture or observation stops it instead of writing an unavailable receipt. Its output is a
  source for the next migration (`refuse_reference_source` refuses only replay targets).
  Outcomes: `reused` (nothing paid), `partial`, `paid`; `stopped` (spend cap, a paid call that
  failed after retries, not READY), `differs`, `miss` stop the namespace. `APPLIED` needs every
  episode migrated; the semantic digest is reported, not required. The run store (`--run-db`)
  holds paid answers (dropped per episode once staged, and for the run once applied), an
  append-only spend journal that seeds a resumed run's cap, and the namespaces that left the
  source-identical state (journaled the moment it leaves). The lease, the run journal and the run
  store are keyed without the cap, so two applies with different caps cannot run side by side
  and a resume with a higher cap keeps its spend, answers and state; a settings or price-table
  change is a new run. A paid failure stops the episode only if it did not reach READY (a retry
  may recover it). A migration's semantic rows leave out every `ingest_graphiti_` property
  (receipt provenance); a replay's still compare them. `--max-spend` must be finite. The
  estimate counts attempts without usage as unpriced and sees prompt changes only. Open, not
  traced: a stop after the publish tx leaves a `pending_finalize` twin that the resume reuses
  by `reserved_twin_uuid`; `StageRefused` (a `PublishFenced`) takes the worker's fence path.
  Erasure: the target's observations are in the process sidecar and purge
  with it; an erased source episode is refused by the access probe; the run store's paid rows
  need `drop_namespace` (not wired to the erasure path, as the store is a per-run file).
- Version migration, Phase 5 proof fixes (#469): the dry run refuses an embedding model or
  dimension change (`refuse_embedding_change`, shared with the gate) and prices a chat-model
  change: an attempt is direct when its recorded model (dated snapshot suffix stripped) is not
  the Graphiti LLM or reranker model. It reports `changed_models` and `recorded_models`. The
  approval SHA also covers `chat_models` and `embedding_model`. The estimate does not see logic
  changes (a candidate limit, a code path), so such a change estimates $0 and pays as it goes.
  Replay and migrate start with `prepare_memory_runtime(sync_edge_counts=False)`: the bootstrap
  recount wrote `edge_count` into a resumed target and changed the candidate universe. The run
  id hashes the exported source manifest (`export_sha256`) instead of the live entries, so a
  resume survives a source change; a non-empty target is accepted only when the run journal
  knows the run id. The gap check counts committed `EXPLICIT_ERASURE` operations in the target
  sidecar (`hard_erasures`), so a hard erasure between stop and resume does not read as an
  unexplained `publish_seq` gap. A namespace whose source lost an episode to erasure stops
  `unavailable` (fail closed) and the run ends INCOMPLETE.
- Version migration, carried records (#469, proof 8): after the episodes run, `ingest-migrate`
  copies each namespace's verbatim-skipped queue nodes (with their `ADMITTED_ON` turns) once
  the projection they were skipped for is READY in the target, and the turns no episode
  admitted (store-only context turns). This is `carry_verbatim`, it costs $0, and the result's
  `verbatim_carried` reports it. Recall serves these nodes as source memories; without them a
  migrated snapshot answered with an empty source-memory section. Build post-steps are not part
  of the migration: a bench build promotes its namespaces SESSION -> PERSISTENT
  (`promote_namespace_scope`) after ingest, and a migrated snapshot needs the same step, since
  recall drops SESSION nodes.
  Proof 8 (10 LME items, dedupe prompt change):
  - a fresh ingest cost $0.203 and the migration $0.0365;
  - after the carry and promotion, both graphs scored 10/10, with 10 source memories per answer;
  - entity counts were 282 (fresh) and 295 (migrated), and RELATES_TO edges 407 and 426;
  - exact fact-text overlap between two independent ingests is low (Jaccard 0.06 both fresh
    against migrated and fresh against the original build), so model wording drift dominates;
  - the digests are not expected to match.
- Digest bookkeeping (#469): `_PRESENCE_ONLY_KEYS` in `graphiti_candidate_capture.py` (created_at,
  last_accessed, expired_at, conflict_group_id/created_at/confirmed_at/pending_since) are null-ness
  only; `CANDIDATE_DIGEST_VERSION` 4. A `differs` reason is `outcome: reason`, truncated to 120.
- `semantic_digest_equal` (hold-lift criterion 2) compares the Graphiti replay unit only
  (`semantic_rows` in `cli/ingest_replay.py`): nodes with `group_id` labelled `Entity` or
  `Episodic` (entities and twins) and the edges between them. Queue nodes, `TurnEvidence`,
  `ADMITTED_ON`/`RETENTION_SOURCE` and queue items whose extraction was skipped are inputs or other
  stages' state. Keys in `_PRESENCE_ONLY_KEYS` compare as null-ness; `_OTHER_STAGE_KEYS` (`scope`,
  set by lifecycle promotion) are left out, each with its owner.

### Measure whether an ingest/extraction change actually worked
- read first: [workflows/scalar_state_measurement.md](workflows/scalar_state_measurement.md)
- the four-stage coverage matrix (`assertion_emitted` / `subject_bound` / `view_materialized` /
  `fold_correct`) and the live authority A/Bs already exist, in `archolith-bench`, not menhir
- do NOT hand-roll a probe script or scrape enrichment logs to answer this; the gap BETWEEN stages
  is the diagnosis, and an ad-hoc probe cannot produce it

### Understand the ingest path
- read first:
  - `memory.design.ingest`
  - `runtime.shape`
  - `model.episode`
- then open:
  - [memory-ingest-queries.md](memory-ingest-queries.md)
  - [architecture.md](architecture.md)
  - [data_models.md](data_models.md)

### Ingest a project the server cannot see (remote code)

`ingest_project` stats and scans its path **in the server process**, so a hosted Menhir cannot
reach code on a workstation. The replacement is a client-built, sanitized snapshot uploaded over
MCP; the design and phase gates are in
[`plans/menhir-mcp-snapshot-ingest-2026-09-16.md`](plans/menhir-mcp-snapshot-ingest-2026-09-16.md).

What exists today is the local half only:

- `menhir sync --check` reports what a sync would upload. No network call, no archive written.
- `menhir.snapshot.protocol` is the wire contract; treat it as API, not as a helper module.
- Uploading is phase P2 and is gated on measuring the real transport (plan open decision 1).

Two rules to keep in mind before touching this code: the client never states completeness
(`partial_index` is the server's finding, derived from the bytes it extracted), and an omission is
not a deletion -- anything deliberately left out is declared in the manifest, because structure
writes prune.

### Understand memory scope or stamping
- read first:
  - `memory.policy.scope`
  - `memory.policy.graph`
  - `model.entity`
  - `model.episode`
- then open:
  - [memory-policy.md](memory-policy.md)
  - [data_models.md](data_models.md)

### Understand queueing and enrichment tools
- read first:
  - `mcp.group.ingest`
  - `mcp.group.processing`
  - `mcp.tool.add_memory`
  - `mcp.tool.add_memory_and_track`
- then open:
  - [endpoints.md](endpoints.md)

### Understand oversize / invalid-output handling
- read first:
  - `runtime.ops`
  - `memory.design.ingest`
  - `model.episode`
- then open:
  - [retry-policy.yaml](retry-policy.yaml)
  - [architecture.md](architecture.md)
  - [endpoints.md](endpoints.md)

## Machine-Readable Helpers

- [processing-states.yaml](processing-states.yaml)
- [retry-policy.yaml](retry-policy.yaml)
