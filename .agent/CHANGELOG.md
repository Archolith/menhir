# Changelog

Older entries: [`CHANGELOG-archive.md`](CHANGELOG-archive.md).

The legacy `user` extraction prompt work in the archive is marked "Superseded by `automatic-memory-v1` on 2026-09-06". `tests/test_canonical_self_contract_docs.py` checks for that phrase in this file.

## 2026-12-02 - Recall tie-breaks no longer depend on random uuids or Neo4j row order (#1161)

- `infrastructure/memory_queries.py`: `search_episode_embeddings` breaks cosine ties on `reference_time` (newest first), then `content`, `session_id`, `source`, then `uuid`; `fetch_temporal_facts` now has an `ORDER BY` (undated edges last) (it had none, so its row order was Neo4j's execution order and changed between loads of the same graph).
- `services/recall_policies.py`: `_build_temporal_facts` orders facts that share `created_at` by fact text and times before the newest-five cap.
- `services/recall_pipeline.py`: the source-memory display sort and `recall_history` break equal `reference_time` on content before uuid.
- `services/scoring_service.py`: equal `final_score` falls back to retrieval score within one score kind (scales differ across kinds), then name, content, uuid (it kept upstream arrival order). `SourceMemory` docstring updated.
- `tests/test_recall_deterministic_ties_1161.py`: swaps uuids and arrival order at each site, including `recall_history` and the retrieval-score tie-break; 9 of 16 fail on main. The fixed-graph recall test in #1160 passes its determinism gate with it (4 of 4 runs) and fails it without.

## 2026-12-02 - Client release workflow (#1156)

- Decided 2026-12-02: the client stays in the Menhir repo (`client/`) and is released as its own PyPI project on `client-v*` tags, not split into a standalone repo: the contract test against the server only works in the same tree, and one consumer does not justify a second repo. Revisit when it gets its own maintainers or cadence, a second-language client, or a stable API.
- Runbook: `docs/runbooks/release.md`, "Releasing the client".

## 2026-12-02 - #725 follow-ups #1145, #1146, #1154

- Decided 2026-12-02: the retained-work pass moves from scheduler start into a background lane job (not a startup time budget, which re-asks held items and can stall); a malformed retained row is quarantined and skipped (not skip-and-report); each host's pass report is stored in Neo4j and shown by `menhir projections list` and scheduler status.
- Runbook: `.agent/workflows/operations_runbook.md`, held projection work section.

## 2026-12-02 - #725 Phase 5: client package (core profile)

- `client/` holds `archolith-menhir-client` (D7: a separate package). Scope decided 2026-12-02: the `core` tool profile only; curate, operate and admin stay on MCP and the CLI.
- No PyPI publish yet: a release workflow for the client needs approval first.

## 2026-12-02 - #725 operator CLI for held projection work; Phase 5 scope decided (#725)

- `menhir projections` completes the owner's "declarative plus operator CLI" choice for upgrade orchestration. It talks to the graph directly, like `menhir saga`, so it adds no REST route or auth surface.
- Phase 5 scope (owner, 2026-12-02): `archolith-menhir-client` v1 exposes the `core` tool profile only.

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
