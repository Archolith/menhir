## 2026-12-03 - Make Falkor conflict resolution atomic (#1158)

- Commit content absorption, conflict status, and bridge creation in a single Falkor graph command. Bridge previews and writes use the same retirement and source-retention rules, and a failed bridge write leaves the conflict available for retry.

## 2026-12-03 - Align Falkor artifact creation with Neo4j (#1158)

- Share create-time trust checks, evidence normalization, and response shaping across the institutional artifact repositories. Both engines retain the existing status and evidence identity when an artifact is re-emitted.

## 2026-12-02 - Decouple graph access boundary and FalkorDB runtime paths through GraphBackend (#1158)

- Waves 1-9 live password-rotation boundary audit & collaborator-factory migrations: wired all remaining `MemoryGraphAdapter` collaborator repositories (`memory_queries`, `episodes`, `correlations`, `structure`, `temporal`, `views`, `tool_events`, `typed_assertions`, `structure_reads`), all schema/namespace/owner queries, and all remaining structure-write/anchoring paths (`begin_structure_scan`, `write_project_structure`, `write_document`, `refresh_indexed_binding`, `find_cross_linked_semantic_entities`) through `GraphBackend`, leaving **zero** direct `.execute()` calls, **zero** `self.neo4j` references outside `__post_init__`, and **zero** runtime `FalkorLiteRepository` branches in `MemoryGraphAdapter` (locked permanently by `test_memory_graph_adapter_has_no_direct_store_queries_or_backend_dispatch`). Also fixed FalkorDB 4.22.1 `WHERE`-clause pattern-comprehension compatibility in `count_namespace`, `count_namespace_by_label`, and `capture_namespace_uuids`. Strict live Neo4j credential-audit coverage expanded from 3 to 53 lookups with 0 unrouted production queries across disposable Neo4j and FalkorDBLite.
- Route UUID memory reads, episode-linked entity lookups, and project-root lookups through named backend operations. The credential audit exercises all three in strict mode.
- Resolve Neo4j credentials through the graph backend for repository connections, startup probes, and Graphiti's async driver. Added a live regression test for password rotation.
- Move startup, driver health, scheduler wiring, and shutdown behind the graph backend. The application boundary check has no direct-driver exceptions.
- Route publish and erasure fencing, recall, Explorer benchmark reads, snapshot and replay, merge recovery, subject export, and structure identity checks through `GraphBackend`. Reject raw store access and direct Cypher queries from application callers.
- Route conflict scanning, turn-evidence reads, project identity, and replay graph operations through named `GraphBackend` methods. Track remaining raw `backend.store` accesses by caller and count so the boundary test catches new ones.
- `graph_backend.py`, `neo4j_backend/`, `falkor_backend/`: routed `erasure_derived_preview`, `resolve_structural_entities`, `create_anchor_edges`, `episode_maintenance`, `mark_structure_files_dirty*`, `fetch_memory_overview`, `get_session_episode_neighbors`, `timeline_page`, `timeline_anchor`, `explorer()` (all 13 UI read queries), and `nominate_retire_candidates` through `GraphBackend` with `GraphOperationNotImplemented` defaults and native FalkorDB 4.22.1 implementations (`falkor_backend/queries.py`, `falkor_backend/explorer.py`, `falkor_backend/misc.py`, `falkor_backend/lifecycle_and_repairs.py`); added backend-neutral `open_graph_store`, `graph_driver_errors`, `is_graph_unavailable_error`, `is_server_rolled_back_error`, `revocation_scope`, and `SagaOwnershipRevoked` exports.
- Application layers (`api/`, `cli/`, `explorer/`, `mcp/`, `services/`): removed direct driver/store access across 23 files (shrinking the AST boundary allowlist from 27 down to only the 4 `core/` bootstrap/runtime seam files).
- `memory_graph_adapter.py`, `memory_queries.py`, `structure_queries.py`, `tool_event_repository.py`: exposed `MemoryGraphAdapter.backend`; delegated structural anchoring, orphan recovery, file-dirty marking, overview stats, session neighbors, and timeline reads to `GraphBackend`; fixed Falkor per-entity erasure candidate classification.
- `services/enrichment_steps.py`, `services/lifecycle_consolidation.py`, `services/recall_pipeline.py`: propagate `GraphOperationNotImplemented` instead of swallowing it in best-effort handlers.
- `tests/infrastructure/test_graph_access_boundary.py`, `tests/infrastructure/test_graph_backend_decoupling.py`, `tests/infrastructure/test_graph_erasure_parity.py`: added monotonic AST graph-access boundary ratchet (now 4-file `core/`-only allowlist) and live FalkorDBLite tests covering all 8 previously missed call paths.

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
