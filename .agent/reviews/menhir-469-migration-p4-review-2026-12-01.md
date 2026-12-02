# #469 Phase 4 review (ba9586c4), 2026-12-01

Scope: `git diff HEAD~1 HEAD`, 14 files (978 insertions). Read in full: `enrichment_steps._mark_ready` and
`_replay_finalize_checks`, `graphiti_replay.py` (all of Phase 4 plus `prepare`, `apply_replay`,
`seed_target`), `graphiti_replay_serving.py` (budget, charged, settle/release), `graphiti_migrate_paid_store.py`,
`cli/ingest_replay.py`, `openai_calls.py` callers, `graphiti_observation_store.stage`, `ingest_apply_runs.begin`.
Tests: `tests/test_migration_p4_snapshot_output.py` + `tests/test_migration_p3_migrate_serving.py`, 89 passed.
Not run: the full suite, any live Neo4j path. The Phase 4 tests use fake workers and a monkeypatched
`prepare`/`_target_output_sha`, so the real `_mark_ready` -> next-hop `receipt_from_twin` chain is untested end to end.

What held up (traced): the migrated twin's receipt is a full receipt (`replayed_from`/`observation_store_id` are written
as null, so `refuse_reference_source` passes on a next hop; `migrated_from` is not read by `receipt_from_twin`).
`_replay_finalize_checks` guarantees `reason is None` before staging, so a migrate run cannot take the
`observation_incomplete` -> unavailable-receipt branch (it raises a divergence instead). Served answers and rankings are
recorded into the log/capture, so the staged observation is complete. `settle_paid_chat` is outside the `try` in
`openai_calls`, so no settle-then-release double count. The journal sum equals the budget's `spent_usd` for chat,
unsettled chat and embedding.

## Findings

### 1. Important: the run lease is keyed with the cap, the run store without it, so two caps can run the same run concurrently
`src/menhir/cli/ingest_replay.py:309-316` (`run_id = sha`, `journal.begin(manifest_sha256=sha, ...)`) vs `:336-340`
(`migration_run_id` drops `max_spend_usd`). `sha` includes `max_spend_usd` (`:285`), so `ingest-migrate --apply` with
`--max-spend 5` and another with `--max-spend 10` get different `ingest_apply_runs` rows. `begin` only refuses a second
owner on the same `manifest_sha256` (`ingest_apply_runs.py` `held` check), so both start. Both open the same target and
the same `PaidAnswerStore` run id, each with its own in-memory `MigrationBudget` seeded from the journal at open. Each
sees the other's later spend only on its next restart, so the combined spend can reach the sum of the caps. Both also seed
and publish the same queue nodes into one target. Fix: take the lease on `migration_run_id` (or begin the journal row
under it) and keep the cap-keyed sha only for the approval check.

### 2. Important: a transient paid-call failure that a retry recovered still stops the namespace
`graphiti_replay_serving.py:443-468` (`release_paid_chat` sets `ctx.paid_failure` and gives the ordinal back "so the retry
takes the same key"), `graphiti_replay.py:667-668`. The retry is the caller's (the Graphiti LLM client); `release` runs
per failed attempt. If attempt 1 fails and the retry succeeds, the episode commits READY with a full receipt, but
`paid_failure` is sticky and `migrate_episode` checks it before the READY check, returning `STOPPED paid_call_failed`.
`apply_replay` then marks the namespace stopped (later episodes `not_reached`, state `INCOMPLETE`). The twin is committed,
so a rerun skips it via `has_twin` and recovers, but each blip costs a manual rerun and the `drop_episode` for that
episode is skipped. The docstring claims "failed after retries"; the code cannot know that. Fix: only treat
`paid_failure` as stopping when the episode is not READY (reorder: READY check first), or clear `paid_failure` when a later
`settle_paid_chat` succeeds for the same digest/ordinal.

### 3. Important: `semantic_rows` now drops every `ingest_graphiti_*` property, weakening `ingest-replay` (verify) APPLIED
`cli/ingest_replay.py:38-41`. Verify mode used to compare all receipt properties except three. Now `publish_seq`,
`requests_sha256`, `request_count`, `embed_*_sha256`, `universe_sha256`, `finalize_universe_sha256`,
`candidate_status`, `output_sha256`, `causal_prefix_sha256` are no longer in the digest, so a verify run can report
`semantic_digest_equal: true` while the target's receipt-level fingerprints differ. Per-episode checks still cover the
universes, the output sha and served==attempts, but `publish_seq` (e.g. renumbering when the source had erased gaps) and
`requests_sha256` equality are now asserted nowhere. The only `ingest_graphiti_*` writers are twin receipt fields (grep of
`src`), so excluding them for migrate was needed; verify should keep the old three-name list. Fix: pass a `migrate` flag
into `semantic_rows`/`semantic_digest` (or two tuples) and use the narrow tuple for verify.

### 4. Nit (outcome label): a resumed episode that served only its own earlier paid answers is `partial`, not `paid`
`graphiti_replay.py:622-627`. `paid` counts `len(ctx.paid_keys)` but `served = sum(ordinals) - paid_chat_calls + ...` only
subtracts this attempt's paid calls, so loaded paid answers count as "served". Probe: two loaded paid answers, both served
(`ordinals={'d':1,'e':1}`), `paid_chat_calls=0` -> `_migrated_outcome` returned `partial`. Both are in `MIGRATED`, so
only the journal/tally label is wrong. Fix: subtract the served `paid_keys` (count keys whose ordinal was reached).

### 5. Nit: `--max-spend nan` disables the cap
`cli/ingest_replay.py:440` rejects only `< 0`; `nan < 0` is False. Probe: `MigrationBudget(cap_usd=float('nan')).reserve(1e9)`
returned `1000000000.0` (every comparison with nan is False). `inf` also passes. Fix: `if not math.isfinite(max_spend) or
max_spend < 0`.

### 6. Nit: `estimate_migration` under-reports in the cases a migration is meant to pay for
`graphiti_replay.py:681-740` (`:713`, `:716`).
- A chat-model change (allowed in migrate; `refuse_model_mismatch` is skipped at `ingest_replay.py:243`) changes every
  request digest, but the estimate counts only attempts whose prompt fingerprint changed and prices them at the source's
  recorded model/usage, so a pure model swap prints `direct_usd` 0 and `changed_attempts` 0 while the run would re-pay
  everything at the new model's rates.
- Other request-digest changes (builder code, `effective_inputs`, graphiti build) that do not alter a prompt source are
  invisible for the same reason.
- `chat_cost_usd(...) or 0.0` turns a missing `usage` (returns None) into 0 without counting it in `unpriced_attempts`;
  the real run settles such a response at its reservation bound.
It is documented as "only sizes the approval", and the cap still holds, so this is a nit. Fix: when `settings`/model
differ, report `cascade_ceiling_usd` as every attempt, and count `usage is None` as unpriced.

### 7. Nit: `run.note` runs after the worker returns, not when the namespace leaves the state
`graphiti_replay.py:661` vs `graphiti_replay_serving.py` `leave_source_identical`. A namespace that leaves
source-identical without paying (a ranking the source did not run, a universe change under changed code) is journaled only
after `_process_pending_episode` returns. If the process dies after READY commits but before `note`, a resume skips that
episode via `has_twin` and starts the next one `source_identical=True`, so it serves the source's BM25 rankings against a
target that already differs. Narrow window. Fix: journal from `leave_source_identical` through a sink (as spend does).

### 8. Nit: spend/paid-answer ordering on a failing journal
`graphiti_replay_serving.py:417-427`. `ctx.charged("chat", cost)` runs before `paid_sink`; if the spend journal write fails it
raises `ReplayMiss` and the paid answer is never persisted, so a resume pays for it again. Persist the answer first, then
journal. Also `release_paid_chat` (`:467-468`) can raise `ReplayMiss` out of an `except BaseException` handler in
`openai_calls`, replacing an original `CancelledError`/timeout.

### 9. Nit: run identity changes mid-run if the price table version changes
`cli/ingest_replay.py:284-288`: `price_table` is part of `build` and therefore of `migration_run_id`. A price-table bump
between a stop and a resume gives a new run id: spend resets to 0, paid answers and left-state are not found, so the
"whole run, resumes included" cap is not honoured. Same for any change to `settings_sha256`. Probably intended (a changed
build is a new run); worth stating in the help text.

### 10. Nit: `migrate_episode` trusts `READY` alone
`graphiti_replay.py:670-676`. It does not check that the target twin carries `replay_outcome in (complete, no_output)` and a
non-null `observation_sha256` / `migrated_from`. `mark_episode_ready_with_receipt` (`episode_lifecycle.py:1776-1790`) writes
READY with an `unavailable` receipt when `twin.pending_capture_id != capture_id`. I could not construct that mismatch in
the migrate path (the publish tx writes the same `capture_id`), so this is defence in depth for the "full snapshot" claim,
not a reachable bug. Fix: extend `_target_output_sha`'s read to return the outcome and `migrated_from` and require both.

## Resolution

Fixed: 1 (lease, journal and run store on the cap-free run id), 2 (READY checked before a paid
failure), 3 (narrow volatile set for replay, wide one for migrate only), 4 (`paid_served` counts
re-served paid answers; loaded but unserved ones count for nothing), 5 (finite cap), 6 (missing
usage counts as unpriced; docstring says only prompt changes are seen), 7 (`on_leave` journals
at once), 8 (paid answer kept first, charge journaled in `finally`). Documented: 9 (a settings or
price-table change is a new run). Accepted: 10 (READY-only trust). Open questions stay open and
are listed in `tasks-ingest.md`; the post-publish resume is exercised by the Phase 5 proofs.

## Open questions (not traced to a failure)

- Resume after a stop that happens after the publish tx. `seed_target` (`graphiti_replay.py:480-486`) assumes "publish is
  atomic, so no twin", but the twin is linked in the publish tx and READY is written later in `_mark_ready`. A
  `ReplayBudgetExhausted`/miss/`ObservationIncomplete` raised after publish (post-publish stages) leaves a twin and entities
  with a `pending_finalize` receipt; `has_twin` is false (it keys on `migrated_from`, set at READY), `seed_target` deletes
  only the queue node, and the rerun reuses the same `reserved_twin_uuid`. Whether `add_episode` then merges or duplicates
  I did not trace. Settles it: run a migrate with a cap that trips in `stamp_and_finalize` and resume.
- `stage()` can raise `StageRefused`, which `migrate_episode` does not catch (only `ReplayDiverged`, `ReplayBudgetExhausted`,
  `ReplayMiss`). If `_process_pending_episode` lets it escape, `apply_replay` aborts the whole run instead of stopping the
  namespace. I did not read the worker's catch-all.
- `has_twin` runs only on apply; apply never re-checks target emptiness (`ingest_replay.py:274` is dry-run only), which is
  what makes resume possible but also lets an apply land in a non-empty, unrelated target with the same store id. Pre-existing.

## Coverage

| File | Status |
|---|---|
| src/menhir/services/enrichment_steps.py | read-deep (hunk + `_mark_ready` context) |
| src/menhir/services/graphiti_replay.py | read-deep |
| src/menhir/infrastructure/graphiti_replay_serving.py | read-deep |
| src/menhir/infrastructure/graphiti_migrate_paid_store.py | read-deep (diff) |
| src/menhir/cli/ingest_replay.py | read-deep |
| src/menhir/cli/__init__.py | trivial |
| src/menhir/domain/graphiti_replay_receipt.py | read-deep (hunk + `receipt_from_twin`) |
| src/menhir/infrastructure/graphiti_observation_store.py | read-deep (`stage`) |
| src/menhir/infrastructure/memory_queries.py | read-light (REMOVE list hunk) |
| tests/test_migration_p4_snapshot_output.py | read-light (outcome and apply tests) |
| tests/test_sidecar_inventory_coverage.py | NOT READ |
| .agent/CHANGELOG-archive.md, .agent/CHANGELOG.md, .agent/tasks-ingest.md | NOT READ (docs) |

14 files in the diff: 9 source/code read, 2 tests (1 light, 1 not read), 3 docs not read = 14.

Review confidence: 72/100. No live Neo4j or end-to-end next-hop run, and the post-publish resume behaviour is untraced.
