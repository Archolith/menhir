# ADR 0018 — Erasure Fences Every Writer of Memory Text

- **Status:** ACCEPTED retrospectively (2026-12-18). Shipped by the erasure rebuild (plan v2) and
  always on.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** [ADR 0006](0006-recoverable-sagas-for-cross-store-mutations.md),
  [ADR 0012](0012-store-first-extract-later.md), `docs/your-data.md`

## Context

ADR 0006 makes erasure a recoverable saga and an immediate read veto. It does not say what stops a
writer that is already running. Extraction is asynchronous (ADR 0012): a worker can claim an
episode, spend minutes in model calls and then publish entities, facts and a Graphiti twin. If the
user erases that memory in the meantime, the publish would write the erased text back after the
erase finished. The same applies to repair jobs, copiers and any code that writes text derived from
a memory.

Fixing that at each writer had the same failure mode ADR 0005 describes for namespaces: each fix
covered the path it was found on, and the next new writer shipped unguarded. The reasons for the
shape below are in the erasure rebuild plan v2 and the erasure audit remediation plan, which are
kept outside this repository.

## Decision drivers

- An erase must win against any write already in flight, not only against new requests.
- The check must sit in the same transaction as the write, or a write can slip in between.
- New writers must not be able to skip the guard silently.
- A writer that loses the race must retry or stop cleanly, not leave half-written state.

## Decision

1. **Each namespace has a fence node** (`EvidenceNamespaceFence`) carrying `erasure_epoch` and
   `erasing_ops`. An erase **seals** before it deletes: it locks the fence, bumps the epoch,
   registers the op in `erasing_ops` and, for a memory erase, puts an `ErasureMarker` on every
   subject in the erase closure, all in one transaction.
2. **Publishing checks the fence inside Graphiti's own transaction.** `MenhirPublishFence`
   implements the fork's `PublishFence` hooks. `before_write` locks the fence and the claimed queue
   node and re-reads them in a separate statement, so the check sees post-lock state. A moved
   epoch, a marker or a running erase raises `PublishFenced` and the whole publish rolls back, so
   no twin exists.
3. **Every other writer of memory text runs under a named gate:** a queue-node predicate (`G_Q`),
   fenced creation of deterministic nodes (`G_CREATE`), fenced copies (`G_COPY`), fenced post-claim
   writes (`G_FENCED`) or the publish transaction (`G_PUBLISH`). A writer that needs none is
   `EXEMPT` with a reason.
4. **A lint enforces the registry.** `erasure_fence_registry.COPIERS` lists each writer and its
   gate. `tests/test_erasure_text_writer_lint.py` fails when a writer of an inventoried text
   property has no entry, when an entry points at nothing, or when a claimed gate shows no evidence.
   Known violators are `UNFENCED` with a finding or owner tag, and that list only shrinks.
5. **Losing the race is classified, not guessed.** Fence reasons are transient (retried, bounded)
   or permanent (parked). A twin orphaned by an erase that raced enrichment is removed by a
   scheduled compensating erase, and erasing ops orphaned by a crash are released after a grace
   period.
6. **Fence statements are idempotent** (`SET`/`MERGE`), so a driver retry of a managed
   transaction is safe.

## Considered alternatives

### Guard each writer where the race was found

Rejected. It repeated the per-entry-point pattern that ADR 0005 replaced, and new writers shipped
without the check.

### Check the fence before the write, in a separate statement

Rejected. A publish can pass the check and commit after the erase seals. The check has to hold the
lock in the writing transaction.

### Stop enrichment while an erase runs

Not chosen. The fence lets unrelated namespaces and episodes keep working and refuses only the
writes that touch what is being erased.

## Consequences

- Menhir depends on the fork's `PublishFence` seam.
- New code that writes memory text must register a gate, or the lint fails.
- Fence locks serialize writers per namespace during an erase; lock work is kept off the event loop.
- The namespace rebuild for re-extraction (#469) reuses the same epoch bump to stop in-flight
  publishes.

## Evidence in the repository

- `src/menhir/infrastructure/erasure_fence.py` (`seal_memory`, `seal_namespace`,
  `release_orphaned_erasing_ops`)
- `src/menhir/infrastructure/erasure_fence_cypher.py`
- `src/menhir/infrastructure/publish_fence.py`
- `src/menhir/infrastructure/fence_reasons.py`
- `src/menhir/services/erasure_fence_registry.py`
- `src/menhir/services/erasure_compensation.py`
- `src/menhir/services/erasure_coordinator.py`
- `tests/test_erasure_text_writer_lint.py`, `tests/test_menhir_publish_fence_online.py`,
  `tests/test_erasure_fence_seal_online.py`, `tests/test_erasure_copy_fence_online.py`,
  `tests/test_fence_chain_and_reason_classification.py`

## Non-goals

This ADR does not cover what happens to shared facts after an erase (ADR 0019) or how the sidecar
is purged (ADR 0020). It does not claim the `UNFENCED` list is empty.
