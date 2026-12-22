# ADR 0028 — One Write Admission for Text From Erasable Sources

- **Status:** ACCEPTED (2026-12-21); implementation open. The owner approved the design, the behavior
  changes and the rollout below for 0.4.
- **Date:** 2026-12-21
- **Deciders:** ctharvey
- **Related:** extends [ADR 0018](0018-erasure-fences-every-writer.md);
  [ADR 0006](0006-recoverable-sagas-for-cross-store-mutations.md),
  [ADR 0019](0019-shared-facts-re-derived-after-erase.md),
  [ADR 0020](0020-erasure-keeps-no-copy.md),
  [ADR 0027](0027-falkordblite-opt-in-embedded-graph-backend.md); issues #1345, #927, #893, #896,
  #901, #884, #895

## Context

ADR 0018 decided that every writer of memory text checks the erasure fence in its own transaction.
Three gaps remain. They were found by reading the code at `06218335`; the races were not reproduced.

- **Some writers are not on the fence.** `erasure_fence_registry.COPIERS` lists 10 `UNFENCED`
  entries: 8 in the product and 2 operator scripts. A typed-assertion write checks only for an
  `ErasureMarker` on its source. A namespace erase writes no per-member markers, so an assertion
  perceived before the erase can commit after it (#927).
- **An erase forgets the retry keys it deleted.** `write_turn_evidence` merges on `turn_key`. After
  an erase, no node or marker carries that key, so a late client retry stores the text again
  (#1345). `add_memory` has the same shape: the erase removes `ingest_key` from the tombstone, so
  an idempotent retry finds no earlier episode.
- **The fence can open too early.** `release_orphaned_erasing_ops` spares only `PREPARED` rows, so
  it releases an erase waiting in `NEEDS_REVIEW` (#893).

The shared primitive already exists. `execute_copy_fenced` locks the namespace fence, then checks the
epoch, running erases and source markers before it runs the write. The remaining writers do not use
it, and it knows only node ids, not retry keys.

## Decision drivers

- Erased text must not return through a running writer, a retry or a repair job.
- The check and the write must be atomic with respect to an erase, on both graph engines.
- A new writer must not be able to skip the check unnoticed.
- The record of an erase must hold no memory text (ADR 0020).

## Decision

**Invariant:** no write may store text from an erased source, whether that write was already
running, is retried, or comes from a repair job.

1. **One admission.** Every graph writer of text from an erasable source states its namespace, the
   epoch it read with its sources, and its source ids and retry keys. It is admitted only if the
   epoch is unchanged, no erase is running there, and no source or key is recorded as erased.
   `execute_copy_fenced` becomes this admission. The publish fence keeps its own transaction hooks
   but uses the same predicates. A derived writer must supply its epoch. A first write of new text
   has no earlier epoch and is checked by retry key instead.
2. **An erase records retry keys before it deletes.** The saga stores each erased turn's `turn_key`
   and each erased episode's `ingest_key` as an erased-key record: key type, namespace, key hash and
   operation id. Recording is replayable and finishes before the first delete. A namespace erase
   does this in batches while its fence is held.
3. **Erased-key records do not expire.** They hold hashes, never text.
4. **A refused retry is a permanent error.** The API answers 410 with an `erased` reason. An erase
   still running stays a retryable refusal.
5. **Reset is not erase.** `reset_namespace` runs through the namespace erase today. It will pass an
   explicit mode that records no retry keys, so the same data can be loaded again. It keeps the
   fence and epoch checks.
6. **Only a finished erase opens the fence.** The orphan sweep releases a row in a terminal state,
   or one absent past the grace period, and never `NEEDS_REVIEW`. An
   operator can already move a quarantined erase to `COMMITTED` by hand (`cli/saga_ops.py`), but that
   does not complete the purge. This ships with documented steps to finish the erase first, and with
   the fix for #896, so that one quarantine does not cause the next.
7. **The lint closes the list.** `UNFENCED` is no longer allowed for a product writer. Operator
   scripts may keep it only with an owner-accepted reason.

Three related fixes complete the behavior but are not part of the admission:

- An erase blanks the text of every dependent View version and keeps the node (#901). Current Views
  are rebuilt from the remaining evidence where that is possible.
- Remaining reads, including fetch by id, use the existing shared read predicates (#884).
- An erase that knows it skipped copies it cannot address, such as lab payloads, reports
  `erased_incomplete` (#895).

## Considered alternatives

### Fix each writer separately

Rejected. ADR 0018 already rejected this pattern, and the `UNFENCED` list is what remains of it.

### A separate library or service

Rejected. The check must share the write's transaction or lock, so each writer would still have to
change. Menhir is the only user.

### Expire erased-key records

Rejected. A retry after expiry would store the erased text again.

### Key the hashes with a server secret

Not chosen. It would make guessing harder for someone who has only the graph, but it adds a secret
that must never be lost or rotated: either would silently stop old records from matching.

### Store per-member markers for a namespace erase instead of comparing epochs

Not chosen for running writers. The epoch covers every member with one value. Retry keys still need
one record each, because a retry carries no epoch.

## Consequences

- One database-visible rule covers running writers, retries and repairs.
- Writers in one namespace take the fence lock more often. The cost must be measured on the turn
  capture and typed-assertion paths before this is accepted as shipped.
- Erased-key records grow with the number of erased items.
- When a client sends neither a prompt id nor a key, `turn_key` is derived from the text. Repeating
  that exact text in the same session, source and directory is then refused after an erase.
- For those text-derived keys, someone with database access who also knows the session details could
  confirm a guess at erased text.
- A quarantined erase blocks the affected namespace's fenced writes until it is resolved.
- Blanking a View also removes text that came from other memories until the View is rebuilt.
- Items erased before this ships stay unprotected against retries, because their keys are gone.

## Rollout

Each step is its own pull request and leaves the system working:

1. Fence release and quarantine (#893, #896), with the operator path.
2. The admission, erased-key records and both retry paths (#1345).
3. The other product writers, then the lint rule (#927).
4. View text and the remaining reads (#901, #884).
5. Honest erase results (#895).

The release that carries steps 2 and 3 must not run beside an older writer on the same graph: an
older process does not check erased-key records.

## Verification required

Each case runs on Neo4j and FalkorDB:

- A writer reads its source, an erase completes, and the writer then commits: refused, for a memory
  erase and for a namespace erase.
- A turn and an `add_memory` call are retried with the same key after an erase: refused. A new key:
  accepted. The same key after a reset: accepted.
- The erase crashes after recording keys but before deleting, then replays: it finishes with no
  duplicate records.
- An erase in `NEEDS_REVIEW` survives the orphan sweep with its fence held, and the operator path
  releases it.
- No erased-key record contains memory text.

## Non-goals

This ADR does not cover backups, log files, model-written paraphrases (ADR 0019), full indexing of
lab payloads by memory, or the remaining P2 erasure issues.
