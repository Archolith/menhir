# ADR 0013 — Retire, Don't Delete

- **Status:** ACCEPTED (owner decision 2026-11-25). Manual retire and the report-only judge are
  shipped; automatic retirement is open.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `.agent/memory-policy.md`, `.agent/default-off-features.md`,
  `.agent/adr/0003-event-fold-view-projection-boundary.md`,
  `.agent/adr/0006-recoverable-sagas-for-cross-store-mutations.md`,
  `.agent/adr/0012-store-first-extract-later.md`,
  `.agent/archive/reviews/menhir-lifecycle-scale-probe-2026-07-03.md`

## Context

The original lifecycle moved memories ACTIVE → COMPRESSED → GONE, deleting a node once its decay
signals fell low enough. On 2026-07-03 a probe found the sharpness gate was an RRF rank artifact
that about 59% of persistent nodes satisfied, and that compression did not reset `last_accessed`,
so a long-idle node could be compressed one night and deleted the next. 115 deletions had already
happened. A hotfix made `should_delete` return `False`, and the GONE transition has stayed off.

That left a question the code could not answer: what should happen to old memories instead? On
2026-11-25 the owner decided. The decision was recorded in memory and in a plan outside this
repository; this ADR brings it into the repository. It applies the same principle as ADR 0012:
keep what later work may need to rebuild or correct from.

## Decision drivers

- An automatic step must not destroy information that cannot be recovered.
- Scalar Views need exact source links, and older assertions remain active fold inputs.
- Recall should stop surfacing stale memories without changing what derived state rests on.
- Some content must still go permanently: junk, secrets and explicit erasure requests.

## Decision

Retirement is the default end of life for an old memory. Deletion is the exception.

1. **Order:** active → compressed → retired. Both steps are reversible: a compressed memory can be
   rehydrated, and `restore_memory` returns a retired memory to exactly its prior visibility.
2. **Retiring changes visibility only.** Edges, sources, typed assertions, scalar Views, counts,
   history and erasure reach are untouched. Default recall, pins and listings skip a retired
   memory; `recall_history` and `recall_timeline` still show it, labelled retired. Decay, TTL
   deletion and merging leave a retired memory alone.
3. **An automatic retirement needs a judged reason.** An LLM must name one category (superseded,
   irrelevant, expired, wrong, or source gone) and cite evidence. Duplicates are merged, not
   retired.
4. **Permanent deletion is limited** to junk and content that must not be kept (secrets, explicit
   erasure requests). Erasure keeps its own saga (ADR 0006).
5. **Compression is type-aware** and keeps the key information of the memory type.

## Considered alternatives

### Timed deletion of superseded memories

Rejected, including the 180-day proposal. Age alone does not show that a memory is no longer
needed, and superseded assertions are still fold inputs.

### Reuse the GONE conflict path for retirement

Rejected. That path rewires links, and retirement must not change links.

## Consequences

- The graph keeps growing; recall hides retired memories rather than the store shedding them.
- Scalar folds and provenance stay intact across retirement (`test_retire_scalar_proof_live.py`).
- The GONE code path in `lifecycle_decay.py` remains, hard-disabled. Removing it is a separate
  change.
- Automatic SESSION TTL deletion is gated by `MENHIR_AUTO_DELETE_MODE`, default `off`; its `on`
  mode has no LLM approval yet.

## Open owner decisions

1. **Automatic retirement:** when judge verdicts may retire a memory without an operator.
2. **SESSION TTL expiry:** whether expired SESSION entities count as junk under item 4 or should
   be retired instead.

## Evidence in the repository

- `src/menhir/services/lifecycle_decay.py` (`should_delete`, hotfix 2026-07-03)
- `src/menhir/mcp/tools/ingest/retire_memory.py`, `src/menhir/mcp/tools/ingest/restore_memory.py`
- `src/menhir/services/retire_judge.py`, `src/menhir/domain/retire_judge.py`,
  `src/menhir/cli/retire_cmd.py` (report only, writes nothing)
- `src/menhir/services/auto_mutation_policy.py`, `src/menhir/services/delete_coordinator.py`
- `tests/test_decay_logic.py` (`test_service_should_delete_disarmed_by_hotfix`),
  `tests/test_memory_retired_reads.py`, `tests/test_retire_judge.py`,
  `tests/test_retire_scalar_proof_live.py`

## Non-goals

This ADR does not set compression thresholds, judge prompts or vote counts, and does not change
explicit erasure.
