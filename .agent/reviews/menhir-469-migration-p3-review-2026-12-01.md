# Review: menhir #469 migration Phase 3 (commit 5837b266), 2026-12-01

Scope: `git diff HEAD~1 HEAD` in the menhir-469-proof worktree, 21 files, +1479/-30. Read-only review. The test file passes (56 passed). Probes ran under `C:/Users/thron/.claude/jobs/ac673c62/tmp/probe1.py`.

## Findings

### F1 (important): a resumed run serves stored paid answers without leaving source-identical

- Location: `src/menhir/infrastructure/graphiti_replay_serving.py:194-201` (`add_paid_answers`) and `:343-349` (`begin_chat` held path).
- Mechanism: `add_paid_answers` puts stored answers into `ctx.attempts` as `("ok", response)`, the same as source answers. `begin_chat` returns any held answer and returns before the only `leave_source_identical` call (line 362). Nothing tells a paid-origin answer from a source one.
- Trace: the first attempt of an episode misses on call N, pays, and leaves source-identical. The process then stops (cap, crash, M9). The runner reads `source_identical` back only after the episode finishes, so the resumed episode is seeded from the last completed episode, which is `True` (`MigrationSetup.source_identical`, `prepare` line 417). The resumed episode serves the stored paid answer for call N from the store and calls nothing paid. Probe 1 confirms it: after `add_paid_answers([...])` and one call, `ctx.source_identical` is `True`.
- Impact: the target graph now holds an answer that differs from the source's, but the namespace is still treated as source-identical. BM25 rankings keep coming from the source snapshot, and the verification points at lines 238-261 keep running. The stale rankings are recorded into the target capture, so rankings do not match the target graph. The outcome is a wrong or divergent run, or an unneeded `fulltext_ranking_unavailable` divergence. It is also inconsistent: the first attempt searched live after call N and the resume does not.
- Fix: keep a `paid_keys` set in `ReplayContext`. `add_paid_answers` fills it. When `begin_chat` serves a key in the set, call `ctx.leave_source_identical(what)`. Add an assertion to `test_a_resumed_run_serves_what_it_already_paid_for` (line 191) that `not ctx.source_identical`.

### F2 (important): the paid-answer ordinal is consumed by failed or aborted calls, so a retried call is paid again on resume

- Location: `graphiti_replay_serving.py:222-227` (`next_ordinal`) and `:343` (called in `begin_chat`, before the send). `release_paid_chat` (`:395`) does not give the ordinal back.
- Mechanism: the source log counts ordinals only for attempts that returned a response (`graphiti_request_log.py:record`, which says "attempt that returned a response"). The replay counts every call, including ones that fail.
- Trace: a caller retries after a provider error. Attempt 1 gets ordinal 0 and fails; probe 3 shows `ctx.ordinals[digest] == 1` and `paid_failure` set after one failed call. Attempt 2 gets ordinal 1 and is paid and stored under `(d, 1)`. On resume the context starts at 0. The first call is `(d, 0)`, which is not held, so it is paid again. The stored `(d, 1)` answer is only used if the digest is called a second time.
- Impact: a request that completed in the first run is paid again on resume. This breaks "no request is paid twice", for any caller that retries after an exception, such as Graphiti or Menhir retry loops. It also makes ordinals diverge from the source even before any resume.
- Fix: in `release_paid_chat`, undo the consumption (`ctx.ordinals[digest] -= 1` when the value is still `ordinal + 1`). Under concurrency, track per-digest in-flight ordinals, or key stored paid answers by call order. Alternatively `ReplayContext` could skip ordinals that have no response.

### F3 (important): embeddings paid in a migration are neither persisted nor counted in carried spend

- Location: `graphiti_replay_serving.py:457-479` (`charge_embedding_texts`), `graphiti_client.py` `_migrate_batch` and `create` migrate branch, `graphiti_migrate_paid_store.py` (the store has chat rows only).
- Mechanism: the paid vectors go into the target capture and nowhere durable. Cost goes to `ctx.paid_usd` and `budget.spent_usd` in memory only. `PaidAnswerStore.spent_usd(run_id)` sums chat rows only.
- Trace: an episode pays for embedding gap texts and then fails or hits the cap. On resume, `add_paid_answers` has no vectors, so the same gap is paid again. The resumed budget (seeded from `store.spent_usd`) also does not include the earlier embedding spend.
- Impact: the cap is not hard across resumes (spend is undercounted), and the "no request is paid twice" invariant does not hold for embeddings. The amounts are small, since embeddings cost a fraction of chat. The gap is real because a paid answer is used without being persisted.
- Fix: persist paid vectors (a second table or a `kind` column) and load them in `prepare`. At minimum, record embedding cost rows so `spent_usd` is complete.

### F4 (important): a released reservation after a request that may have been billed drops the spend

- Location: `src/menhir/infrastructure/openai_calls.py:72-75` and `:97-100` (`except BaseException` leading to `release_paid_chat`), `graphiti_replay_serving.py:395-405`.
- Mechanism: every failure frees the whole reservation and records no spend. That includes `asyncio.CancelledError` from an `add_episode` timeout (`await_with_backoff_aware_timeout`), a client timeout after the request was sent, and a 5xx after processing.
- Trace: N chat calls are in flight when the `add_episode` timeout cancels them. Each runs `release_paid_chat`, `reserved_usd` goes to 0 and `spent_usd` does not change. The provider may have billed input and output tokens for them. A resume reloads no answer, since none was stored, and pays them again.
- Impact: the hard cap can be exceeded in aggregate, and the timeout and retry loop can repeat it with each retry. Impact is bounded by the in-flight set, but it breaks the "hard cap" claim.
- Fix: for `CancelledError` and timeout or connection errors raised after the send, settle at the reservation (or a fraction of it) instead of releasing. Release only for errors known to be unbilled (429 before processing, and local errors raised before the send).

### F5 (nit): `add_paid_answers` skips a key whose source attempt has no body, so that answer is paid again on resume and the store row is ignored

- Location: `graphiti_replay_serving.py:196-201` (`if key not in self.attempts`). Probe 2: with `attempts[(d,0)] = ("ok", None)`, `add_paid_answers` returned 0.
- Mechanism: `begin_chat:345` treats a held key with `held[1] is None` as a miss and pays. `from_observation` loads every attempt, including failed ones and `response=None`. `add_paid_answers` then refuses a paid answer for exactly such a key.
- Trace: the source has `(d,0)` with no body (a failed attempt or a response that did not serialise). The first run pays at `(d,0)` and stores it. The resume skips the stored row, pays again, and `put` (`INSERT OR IGNORE`, `graphiti_migrate_paid_store.py:66`) keeps the first row. The caller uses the second answer while the store holds the first.
- Fix: `if (key not in self.attempts or self.attempts[key][1] is None) and response is not None`. Fix the docstring ("a source answer wins a tie") to mean a source answer with a body.

### F6 (nit): a sink failure after settling is silent to the M9 stop and is not a `BaseException`

- Location: `graphiti_replay_serving.py:372-392`, `openai_calls.py:81` (`settle_paid_chat(paid, response)` is outside the `try`).
- Mechanism: `budget.settle`, `paid_chat_calls` and `paid_usd` are updated first, and then `paid_sink` runs. If it raises (disk full, `ValueError` from `put` when `response_json` returned None), the exception is an ordinary `Exception`. `paid_failure` is not set.
- Trace: Graphiti and Menhir have best-effort `except Exception` handlers, so the job can carry on after the answer was paid and neither kept nor used. The next call may succeed and pay again for a retry of the same request.
- Impact: lost paid answers with no M9 signal. The failure is recoverable (the next run pays again), so this is a nit.
- Fix: set `paid_failure` and re-raise a `BaseException` subclass (`ReplayPersistFailed`, like `ReplayBudgetExhausted`). Also refuse to pay when `paid_sink is None` in migrate (see F7).

### F7 (nit): a migrate context with no `paid_sink` pays silently

- Location: `graphiti_replay_serving.py:391-392` (`if ctx.paid_sink is not None`), `services/graphiti_replay.py:419` and the `MigrationSetup.paid_sink` default of `None`.
- Mechanism: `begin_chat` insists on a budget (`ctx.reserve` raises a miss without one), but not on a sink. The module header promises that the answer is kept before the caller sees it.
- Impact: any caller that forgets the sink loses the "never pay twice" guarantee without any signal. Fix: a miss if `paid_sink is None` in `begin_chat`, mirroring the `unbudgeted` check.

### F8 (important or nit): `PaidAnswerStore.spent_usd(run_id)` cannot be the resume baseline once `drop_episode` runs

- Location: `graphiti_migrate_paid_store.py:92-98` and `:100-109`.
- Mechanism: the module docstring says rows are dropped once the episode's observation is staged. `spent_usd` sums the rows that remain. The spend of every staged episode vanishes.
- Trace: episodes 1-9 are staged and dropped (each paid $1). Episode 10 pays $0.5 and stops. `spent_usd(run)` returns 0.5, so a resume starts a budget at 0.5 against a real 9.5.
- Impact: if Phase 4 seeds `MigrationBudget(spent_usd=store.spent_usd(run))`, the cap is wrong by the whole run. It is a misleading API, and Phase 4 may use the journal instead, so this is a nit unless Phase 4 does. Fix: keep a per-run spend row that `drop_episode` does not delete, or rename and document it as "unstaged spend".

### F9 (nit): the chat reservation is not a true upper bound

- Location: `src/menhir/infrastructure/model_prices.py:66-75`, `CHARS_PER_TOKEN_BOUND = 3`, `default_max_output = 16384`. Probe 4: 3000 CJK characters reserve $0.0001062, and a plausible 1 token/char response costs $0.000305.
- Mechanism: input is bounded at 3 characters per token, but CJK, emoji and some JSON run at about 1 token per character. `tools` and other fields are not counted. When no `max_completion_tokens` or `max_tokens` is set, output is assumed to be 16384 tokens, though models can emit more, and reasoning tokens count as completion tokens.
- Impact: `settle` adds the actual cost even when it exceeds the reservation, so the cap can be passed by the underestimate of the in-flight calls. The size is small and bounded. Fix: bound input as `len(text)` (1 token per character) for non-ASCII input, add `tools`, and use the model's maximum output when none is set.

### F10 (nit): the model-contract gate row is dead, and the chat-model comparison is one-way

- Location: `services/graphiti_replay.py:304-312` (`_current_contract` copies `old.model_identities` and `old.model_contract_sha256`) and `:343-348`.
- Mechanism: `authorize_migration` compares `model_identities` and `model_contract_sha256` against a contract that echoes the receipt's values, so those two rows never mark a change. `chat_model` is marked only when the source model is outside the configured set. A new model added alongside the old one is not noticed, and `model_contract_sha256` (any sampling or reasoning setting) is never compared.
- Impact: `code_changed` stays false, so a universe mismatch under that change fails closed as a divergence instead of leaving source-identical. This is safe, but the advertised "model fields mark changed" row is not honest. Fix: either compute the current model contract in `_current_contract`, or drop those two fields from `MIGRATION_PAID_CONTRACT_FIELDS` and document the single `chat_model` check.

### F11 (nit): the stray-call backstop is verify-only

- Location: `graphiti_replay_serving.py:306-313` (`trip_network` is a no-op unless `ctx.verify`).
- Mechanism: in migrate, any provider call not routed through `openai_calls` or the guarded embedder (`observability._InstrumentedEndpoint.create`, `dns_cache`, `_probe_endpoint_context_window`) goes out uncharged. The routed callers were checked: `anchored_time_*`, `providers`, `sync_llm`, `view_embedder` and the graphiti adapter all use `openai_calls`. Any new caller that bypasses it is invisible.
- Fix: in migrate, make `trip_network("http")` a counted event (`network_calls`) so the runner can fail the episode.

### F12 (nit): observation schema change has no version bump

- Location: `domain/graphiti_observation.py:85`. `_Model` has `extra="forbid"`, and `settings_sha256` is now serialised on every new observation. An older Menhir reading a new observation fails to parse it. A rollback after this ships cannot replay or verify the new observations. Add it to the rollout notes, or bump the schema id.

### F13 (nit): `prepare` allows `migration` with a non-migrate mode

- Location: `services/graphiti_replay.py:394-419` only guards `mode == MODE_MIGRATE and migration is None`. `prepare(mode="verify", migration=setup)` runs the migrate gate and then builds a verify context that loads the budget and sink. Fix: raise `ValueError` when `(migration is None) != (mode != MODE_MIGRATE)`.

### F14 (nit): the paid write is inline on the event loop with `synchronous=FULL`

- Location: `graphiti_migrate_paid_store.py:60-72`. Each paid call blocks the event loop for an fsync of the WAL. Design says this is accepted ("inline on the event loop by design"). No thread-safety defect found: one lock per store, `check_same_thread=False`, autocommit.

## Open questions (not proven)

1. Does Phase 4 call `begin_chat` concurrently for the same digest? `next_ordinal` is locked, but the order of two concurrent identical requests decides which one gets ordinal 0, so which paid answer is stored under which ordinal depends on scheduling. A resume could pair the answers differently. This is the same as verify mode, but a resume makes it matter. Settle by checking whether Graphiti issues identical requests in parallel.
2. `serve_fulltext_ranking` reads `source_identical` outside the lock, and `begin_chat` calls `leave_source_identical` only after `reserve`. A search running between the two sees a source ranking while a paid call is already reserved. Benign unless the sent request lands before the search finishes. Untested.
3. `fulltext_ranking_unavailable` raises a divergence in migrate regardless of `code_changed`. Probably intended (the namespace is source-identical when served), but not checked against Phase 4 expectations.

## Checks that passed (no defect found)

- Non-replay and verify/pay paths: `serve_chat` delegates to `begin_chat`; verify still raises `ReplayMiss`, pay mode still returns `(None, None)`. `charge_embedding_request`, `charge_embedding_texts`, `serve_embeddings_partial`, `settle_paid_chat` and `release_paid_chat` are no-ops without a bound context or when `not migrate`. `_FulltextRankingHook.ranking` records only when `replay.migrate`.
- Budget lock: `reserve` is a check-and-add under one lock, so concurrent reservations cannot pass the cap together. A reservation made inside `begin_chat` is released on every exception path after `reserve`, except the sink path (settled, not released, so no double release).
- Embeddings are charged before the send (`charge_embedding_texts` precedes `_guarded`), and a failed send is still charged (conservative).
- Gate rows refuse and pay as the design says: access, blocked outcome, source, stage contract, schema, digest, parse, request digest version, embedding model and dimensions (refuse); build, prompt bundle, effective inputs, menhir build, chat model, settings (pay). Empty `settings_sha256` is "unknown".
- Settings fingerprint is threaded bootstrap, `configure`, worker, `EnrichmentContext`, `build_observation`.
- The test file passes: `.venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_migration_p3_migrate_serving.py` returned `56 passed`.

## Test gaps

- No test serves a stored paid answer and asserts the source-identical state (F1).
- No test covers a failed call followed by a retry and a resume (F2).
- No concurrency test of reserve, settle and release.
- No cancellation test (`asyncio.CancelledError`) against budget state (F4).
- No test that a `paid_sink` failure fails the call in a way a caller cannot swallow (F6).

## Coverage table

| File | Coverage |
|---|---|
| src/menhir/infrastructure/graphiti_replay_serving.py | read-deep |
| src/menhir/infrastructure/graphiti_migrate_paid_store.py | read-deep |
| src/menhir/infrastructure/openai_calls.py | read-deep |
| src/menhir/infrastructure/graphiti_client.py (diff plus `_embed_identity` use) | read-deep |
| src/menhir/infrastructure/graphiti_candidate_capture.py | read-deep (diff) |
| src/menhir/infrastructure/model_prices.py | read-deep |
| src/menhir/domain/graphiti_replay_receipt.py | read-deep |
| src/menhir/services/graphiti_replay.py (diff plus `_current_contract`) | read-deep |
| src/menhir/config/result_settings.py | read-deep |
| src/menhir/domain/graphiti_observation.py | read-light (3-line diff) |
| src/menhir/infrastructure/graphiti_observation_store.py | read-light |
| src/menhir/infrastructure/graphiti_request_log.py | read-light (rename plus ordinal semantics) |
| src/menhir/core/bootstrap.py | read-light |
| src/menhir/services/enrichment_steps.py | read-light |
| src/menhir/services/ingest_queue.py | trivial |
| src/menhir/services/ingest_service.py | trivial |
| src/menhir/services/ingest_worker.py | trivial |
| tests/test_migration_p3_migrate_serving.py | read-deep lines 1-345; later lines (345-631) skimmed by test name only |
| .agent/CHANGELOG.md | NOT READ (docs) |
| .agent/CHANGELOG-archive.md | NOT READ (docs) |
| .agent/tasks-ingest.md | NOT READ (docs) |

Row count: 21; `git show --stat HEAD` reports 21 files (`grep -c "|"` returned 21).

## Verification notes

- Probes 1-4 ran against the worktree venv and confirmed F1, F2 (ordinal consumed), F5 and F9. F2's resume double-pay and F4's billing of cancelled requests are traced, not executed against a provider.
- I did not run the full suite or any E2E.
- I did not read tests from line 345 to the end beyond their names, and I did not trace the Phase 4 runner (out of scope).

## Review confidence: 78/100

All core serving, budget and gate code was read in full and four defects were reproduced. Confidence is capped by the unread late-test section, the untraced concurrency behaviour in Open Question 1, and the real-provider billing behaviour behind F4.
