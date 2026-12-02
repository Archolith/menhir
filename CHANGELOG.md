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
