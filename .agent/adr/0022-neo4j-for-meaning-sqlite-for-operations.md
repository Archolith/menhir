# ADR 0022 — Neo4j for Meaning, SQLite for Operations

- **Status:** ACCEPTED retrospectively (2026-12-18). Records the storage split the code already
  follows. No owner rationale for the split itself was found; the reasons below come from the
  architecture and memory-policy notes and from the code, and are marked where inferred.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `.agent/architecture.md` (Storage, Operational sidecar storage),
  `.agent/memory-policy.md`, [ADR 0004](0004-single-runtime-owner-and-backend-first-access.md),
  [ADR 0006](0006-recoverable-sagas-for-cross-store-mutations.md),
  [ADR 0012](0012-store-first-extract-later.md), [ADR 0020](0020-erasure-keeps-no-copy.md)

## Context

Menhir keeps two stores. Neo4j holds episodes, entities, facts, Views, artifacts and the code
structure graph. A local SQLite file (the "telemetry sidecar", `mcp_telemetry.db`, path from
`infrastructure/paths.py telemetry_db_path()`) holds event logs, failure history, LLM usage,
lifecycle events, recall receipts, the scheduler lease, the cross-store operation journal and
other operational records.

ADR 0006 already assumes this split: it exists because "SQLite and Neo4j cannot share a
transaction" (`infrastructure/graph_operations.py`). The split itself was never written down, and
the placement of the extraction queue is easy to get wrong: the queue looks operational, but it
lives in Neo4j.

## Decision drivers

- Recall and traversal should apply one set of rules to all remembered content
  (`memory-policy.md`: "one semantic store is preferable to separate short-term and long-term
  stores").
- A queue claim must be fenced in the same transaction as the write it guards. The READY write
  for an episode checks `processing_owner` and the claim instant in the same graph query
  (`infrastructure/episode_lifecycle_ready.py`).
- Operational history must survive changes to the graph row it describes (`architecture.md`:
  failure history is "persisted append-only in SQLite so retry and terminal decisions can be
  audited after the graph row changes").
- Inferred from the code: high-volume, append-only operational records (every MCP call, LLM
  usage, recall receipts) should not grow the graph that recall searches, and must stay
  writable when the graph is unavailable.

## Decision

1. **Neo4j holds meaning.** Anything recall can return or reason over, and the state that
   decides whether it exists, lives in the graph: episodes and their extraction state,
   entities, facts, Views, artifacts, todos, structure.
2. **The extraction queue lives in Neo4j.** Queue state is the `:Episodic` node's
   `processing_state`, `processing_owner` and `claim_started_at`, so a claim and the write it
   fences commit together. The queue is not mirrored in SQLite.
3. **SQLite holds operations.** Events, failure and retry history, LLM usage, lifecycle and
   recall telemetry, the scheduler lease (`services/scheduler_lease.py`), the cross-store
   operation journal (`infrastructure/graph_operations.py`), deferred LLM actions
   (`infrastructure/pending_actions.py`), erasure subjects and receipts, metric receipts and
   migration batches.
4. **Operational records describe the graph; they are not a second source of meaning.** A
   sidecar row may hold a snapshot taken for a saga (ADR 0006) or text an erasure must blank
   (ADR 0020), but recall never answers from SQLite.
5. **A change that spans both stores uses the saga journal** (ADR 0006). There is no shared
   transaction, and none is assumed.

## Considered alternatives

### One store for everything (Neo4j only)

Not chosen (inferred). Every call and receipt would become graph rows that recall and
maintenance scan, and operational logging would fail whenever the graph does.

### Move the extraction queue to SQLite with the other operational state

Not chosen. The claim fence would then sit in a different store from the READY write it
guards, which reopens the race the owner-and-instant check closes.

### Separate short-term and long-term semantic stores

Rejected in `memory-policy.md`: recall and traversal rules would diverge.

## Consequences

- Backups and restores cover two files: the graph and the sidecar. A graph restore without the
  matching sidecar loses operational history but no meaning.
- Every new feature must say which store owns its state; "operational" state that fences a
  graph write belongs in the graph.
- Erasure has to cover both stores (ADRs 0018 and 0020).
- The SQLite file is local to the runtime owner (ADR 0004); it is not shared between hosts.

## Evidence in the repository

- `.agent/architecture.md` (Storage; Operational sidecar storage; scheduler lease and queue notes)
- `.agent/memory-policy.md` (sidecar and single-semantic-store notes)
- `src/menhir/infrastructure/paths.py` (`telemetry_db_path`, `MENHIR_MCP_TELEMETRY_DB`)
- `src/menhir/infrastructure/telemetry/`
- `src/menhir/infrastructure/graph_operations.py`
- `src/menhir/infrastructure/episode_lifecycle_ready.py`
- `src/menhir/infrastructure/pending_actions.py`
- `src/menhir/services/scheduler_lease.py`
- `src/menhir/services/sidecar_compaction.py`

## Non-goals

This ADR does not choose between Neo4j and FalkorDB as the graph engine, set retention for
sidecar tables, or make the sidecar shareable between processes on different hosts.
