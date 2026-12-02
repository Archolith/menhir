# Changelog

Older entries: [`CHANGELOG-archive.md`](CHANGELOG-archive.md).

The legacy `user` extraction prompt work in the archive is marked "Superseded by `automatic-memory-v1` on 2026-09-06". `tests/test_canonical_self_contract_docs.py` checks for that phrase in this file.

## 2026-12-02 - #725 upgrade orchestration, declarative half (#725)

- Owner chose declarative plus an operator CLI. This change is the declarative half: `semantic_hash` and `on_retained_work` on `ProjectionExtension`, applied at scheduler start by `services/projection_upgrade.py`. The operator CLI for held work is the next PR.

## 2026-12-02 - #725 D3, D4 and D7 decided; `extension_api` implemented (#725)

- Owner decisions recorded on #725: D3 no payload schemas in v1; D4 an explicit integer `extension_api` checked at registration; D7 the Phase 5 client ships as a separate `archolith-menhir-client` package.
- D4 is implemented in `src/menhir/extensions.py` (see the root changelog). The roadmap's remaining #725 items: host-facing upgrade orchestration, the installed check against a release, Menhir-wide namespace erasure for extension data, and Phase 5.

## 2026-12-02 - Migration carries verbatim memories and loose turns (#469)

- `services/graphiti_replay.py`: `carry_verbatim` copies a namespace's verbatim-skipped queue nodes once their projection is READY in the target, along with their turns and the store-only context turns; `cli/ingest_replay.py` runs it after a migration and reports `verbatim_carried`.
- Proof 8: the fresh control and the migrated snapshot (after the carry and the bench's SESSION -> PERSISTENT promotion) both score 10/10; the migration costs $0.0365, against $0.203 fresh.

## 2026-12-02 - Migration dry-run gates and resume fixes (#469)

- `services/graphiti_replay.py`: the dry run refuses an embedding change and prices a chat-model change (`changed_models`, `recorded_models`); the approval SHA covers `chat_models` and `embedding_model`; the estimate does not see logic changes.
- `cli/ingest_replay.py`, `core/bootstrap.py`: replay and migrate skip the bootstrap `edge_count` recount; the run id hashes the exported manifest; a resume into a non-empty target needs a journaled run; committed hard erasures explain `publish_seq` gaps, and a namespace that lost a source episode stops `unavailable`.

## 2026-12-01 - ingest-migrate: snapshot output, run journal and outcomes (#469)

- `cli/ingest_replay.py`: `menhir ingest-migrate` with `--max-spend` and `--run-db`; the dry run adds a cost estimate; a migration's semantic rows leave out receipt provenance (a replay's still compare it); lease, journal and run store share the cap-free run id.
- `services/enrichment_steps.py`: a migration stages its own observation and writes a full receipt with `migrated_from`.
- `services/graphiti_replay.py`: `MigrationRun`, `migrate_episode`, `estimate_migration`, migrate outcomes and `apply_replay(migrate=True)`.
- `graphiti_migrate_paid_store.py`: spend journal and namespace state; `graphiti_replay_serving.py`: every charge is journaled.

## 2026-12-01 - Migrate serving, spend cap and gate (#469)

- `graphiti_replay_serving.py`: mode `migrate` with `MigrationBudget`, `ReplayBudgetExhausted`, `begin_chat`/`settle_paid_chat`/`release_paid_chat`, per-text `serve_embeddings_partial`, the source-identical state and the migrate verification-point rule.
- `openai_calls.py`, `graphiti_client.py`, `graphiti_candidate_capture.py`: paid calls are reserved, settled and kept; embeddings pay only the missing texts; a served ranking is recorded into the target capture.
- `model_prices.py`, `graphiti_migrate_paid_store.py`, `config/result_settings.py` (new); the observation carries `settings_sha256`.
- `graphiti_replay_receipt.authorize_migration` and `services/graphiti_replay.MigrationSetup`: the migrate gate table.

## 2026-12-01 - Migration match key and prompt fingerprints (#469)

- `graphiti_request_log.py`: request digest version 5 leaves out the answer-neutral `service_tier` and transport `timeout`; attempts keep their `prompt_name`.
- `graphiti_observation.py`: `ObservationChatAttempt.prompt_name` and `GraphitiObservation.prompt_fingerprints` (additive; older observations parse).
- `graphiti_prompt_fingerprints.py` (new): per-prompt fingerprints of the CRLF-folded rendering sources, for migration dry-run estimates.
- `tasks-ingest.md`: the Phase 2 rules.

## 2026-12-01 - ADR 0011 amendment: version-to-version migration (#469)

- `adr/0011-deterministic-versioned-replayable-ingestion.md`: a captured snapshot migrates to a newer build by reusing answers per request (match key without answer-neutral transport fields), running the new code, serving state-dependent inputs only while the namespace is source-identical, fingerprinting rendered prompts instead of files, and writing a full snapshot with `migrated_from` lineage under a reserved spend cap.

## 2026-12-01 - Replay refuses a model mismatch up front (#469)

- `services/graphiti_replay.py`: `configured_model_identities` and `refuse_model_mismatch`. `ingest-replay` refuses, in the dry run and `--apply`, a source whose receipts name a model the replay's configuration does not call, and names both sides. Before, a replay without the build's provider environment stopped only at its first miss.
- `tasks-ingest.md`: the refusal and its limit (base URL is not on the receipt).

## 2026-12-01 - Replay serves the source's BM25 rankings (#469)

- `graphiti_candidate_capture.py`: `capture_candidates` binds the fork's `FulltextRanking` hook; the capture records each BM25 lane call's ranked uuids by key digest and ordinal. A fork without the seam marks the capture `incomplete`.
- `graphiti_observation.py`, `graphiti_observation_store.py`: the observation carries `fulltext_rankings`.
- `graphiti_replay_serving.py`: `serve_fulltext_ranking` and `fulltext_ranking_unavailable`; ranking ordinals are counted apart from chat ordinals, and a replay that leaves a held ranking unused is `differs: fulltext_rankings`.
- `graphiti_extraction_policy._follow_uuid_reseed`: `anchor_ref` follows the uuid reseed too. Before, under capture, `time_anchor_ref` kept the edge's pre-reseed uuid, an edge that does not exist and a fresh random value on every run.
- `tasks-ingest.md`: why rankings are a replay dependency.
