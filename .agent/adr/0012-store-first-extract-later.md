# ADR 0012 — Store First, Extract Later

- **Status:** ACCEPTED retrospectively (2026-12-18). This records the ingest shape already shipped.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `.agent/architecture.md`, `.agent/tasks-ingest.md`,
  `.agent/adr/0003-event-fold-view-projection-boundary.md`,
  `.agent/adr/0004-single-runtime-owner-and-backend-first-access.md`,
  `.agent/adr/0011-deterministic-versioned-replayable-ingestion.md`

## Context

A memory write carries text that a client sends once. Everything else Menhir knows about it
(entities, facts, edges, typed assertions, Views) comes from LLM extraction and later folds.
Extraction is slow, costs money, depends on a model that can be down or misbehave, and changes
between releases. If a write had to wait for extraction to succeed, a model outage, a malformed
response or a budget cap would lose the client's text, and every improvement to extraction would
have nothing to re-run on.

The shipped intake already persists the raw episode first and extracts later, but the reason was
never written down. The owner's reason (2026-12-18): as long as the base data is kept, whatever
comes next can be rebuilt from it, so the work can always go on.

## Decision drivers

- A write must not be lost because the model, the budget or the extraction step failed.
- Extraction and its downstream derivations change between releases and must be re-runnable.
- Erasure repair needs the remaining source episodes to rewrite shared derived items.
- Writes should keep working when only Neo4j is available.

## Decision

The raw episode is the base data. It is stored before any model call, and everything derived from
it is downstream and rebuildable.

1. **Intake persists first.** Intake validates, scrubs and records the episode as a durable
   `PENDING` node (with its turn evidence) before extraction is queued. The response does not wait
   for extraction; `wait=true` only polls.
2. **Extraction is asynchronous.** Enrichment runs from a durable queue held in Neo4j, by workers
   owned by the runtime that holds the scheduler lease (ADR 0004), with leases, heartbeats, retry
   and `manual_review` classification.
3. **Failure does not lose text.** A `FAILED` enrichment keeps its episode text recallable through
   the source-memory lane (#662). `store_only` writes are stored and embedded and never extracted.
4. **Degraded modes keep accepting writes.** With Neo4j up and the LLM down
   (`degraded_queue_only`), episodes still persist and wait for enrichment.
5. **Derived state is rebuildable from episodes.** Views fold from evidence (ADR 0003), ingestion
   is versioned and replayable (ADR 0011), and erasure re-derives shared items from the remaining
   episodes (`derived_rederive.py`).

## Considered alternatives

### Extract synchronously inside the write

Rejected. A model outage or malformed output would fail the write and lose the text, and the
caller would wait on the slowest and least reliable step.

### Keep only the extracted result

Rejected. Nothing could be re-extracted when prompts, models or policy improve, and erasure could
not repair shared facts. ADR 0003 rejects the same trade for projections.

### An external queue or broker

Not adopted. The queue lives in Neo4j next to the episode it serves, so an episode and its queue
state cannot drift apart across two systems. Failure history is also kept append-only in SQLite
for audit.

## Consequences

- A write returns `QUEUED` before extraction; callers that need the derived graph poll the episode.
- Recall can return episode text before, and without, successful extraction.
- Episodes are kept, so storage grows with intake. Automatic jobs never delete an episode that
  carries text: the daily orphan sweep removes only empty, edgeless, old SESSION episodes, and
  evidence left unreferenced by a delete is reported, never deleted. Explicit erasure is the
  exception. Retention of derived memories is ADR 0013.
- Extraction changes can be rolled out by re-running work instead of asking clients to resend.

## Evidence in the repository

- `src/menhir/services/ingest_intake.py` (`queue_episode_for_enrichment`)
- `src/menhir/services/ingest_queue.py`, `src/menhir/services/ingest_worker.py`
- `src/menhir/infrastructure/memory_queries_episode_search.py` (FAILED text stays recallable)
- `src/menhir/services/derived_rederive.py`
- `src/menhir/infrastructure/episode_maintenance.py` (`cleanup_orphan_episodes` text guard)
- `tests/test_degraded_startup.py`, `tests/test_source_memory_lane.py`,
  `tests/test_assistant_turn_store_only.py`, `tests/test_heartbeat_lease_renewal.py`

## Non-goals

This ADR does not set queue capacity, retry limits or model choice, and does not decide how long
episodes are kept beyond explicit erasure.
