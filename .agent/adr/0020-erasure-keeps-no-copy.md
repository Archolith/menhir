# ADR 0020 — Erasure Keeps No Copy of What It Erased

- **Status:** ACCEPTED retrospectively (2026-12-18). Shipped by CF-165 and the erasure rebuild;
  always on. Amended 2026-12-21.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** [ADR 0006](0006-recoverable-sagas-for-cross-store-mutations.md),
  [ADR 0018](0018-erasure-fences-every-writer.md), `docs/your-data.md`

## Context

Menhir keeps a lot of operational data beside the graph in the SQLite sidecar: telemetry with
payload previews, revisions, merge audits, journals, usage events, lab runs. Much of it holds memory
text. ADR 0006 requires an erase to write its intent and recovery material durably before it
deletes anything, which raises an obvious risk: the erase record itself, or the sidecar rows it
blanks, could keep the content it was meant to remove.

SQLite adds its own: deleted or overwritten values can survive in free pages and in the WAL until
the file is rewritten. And a worker still running when the erase lands can write a fresh row for an
erased subject a moment later.

## Decision drivers

- The record of an erase must not reveal what was erased beyond which keys were targeted.
- Removing content must reach every content-bearing column, including new ones.
- Bytes must actually leave the file, not just become unreachable.
- A late writer must not put erased content back.
- Where a row can't be tied to a subject, the system must not guess.

## Decision

1. **The erase record holds identifiers only.** `erasure_subjects` stores, per operation, the
   subject keys to purge and their status, before the graph loses the ability to find them. It never
   holds memory text, previews or snapshots.
2. **Every content column is classified.** `erasure_inventory` lists each column that carries user or
   memory text and the subject key that addresses it, and allowlists the text columns that don't.
   A test walks the real schema and fails on any column that is neither.
3. **Content is blanked under `secure_delete`, then compacted.** The purge blanks content columns in
   place; the shared connection seam turns on `secure_delete`. An hourly `sidecar_compaction` job
   runs `VACUUM` and `wal_checkpoint(TRUNCATE)`, requires both to finish, and only then stamps
   `sidecar_compacted_at` on the operations committed before it started.
4. **A denylist stops late writers.** Closure subjects of an explicit erase go into
   `erased_subject_denylist`. Generated triggers on each content table and column make an insert or
   update for that subject a silent no-op in the same SQLite transaction, while still letting the
   erase's own blanking write through. The saga journal tables are never triggered. Amended
   2026-12-26 for `mcp_events` inserts, below.
5. **Legacy rows are handled only where provable.** `menhir erasure-backfill` fills subject lineage
   where it can be derived (merge-audit rows whose survivor still exists). Rows that can't be tied to
   a subject are never assigned one by guesswork; redacting them is a separate opt-in with a dry run.
   Amended 2026-12-26 for `mcp_events`, below.

## Considered alternatives

### Keep recovery snapshots in the erase record, as other sagas do

Rejected. ADR 0006 sagas store snapshot or inverse material so they can recover; an erase record
that did the same would retain the content it removes. The erase stores only subject keys.

### Delete rows instead of blanking them

Not chosen. The code records that rows are blanked and that `secure_delete` plus scheduled
compaction remove the old bytes; deleting a row would not remove its bytes from the file either.
It does not record a further reason for preferring blanking.

### Guess the subject of legacy rows from nearby data

Rejected (CF-165). The compliance-safe fallback for unaddressable content is opt-in redaction, not
retention or assignment based on guesswork.

## Consequences

- Erased ids stay in `erasure_subjects` permanently; that is the only trace, apart from the ones the
  amendments below add.
- Compaction rewrites the sidecar file on an hourly schedule; a busy run changes nothing and retries.
- Adding a content-bearing column requires classifying it, or the test fails.
- Known gaps: log files and backups are not touched by erasure, and journal and audit tables keep
  ids and request metadata after their content is purged.

## Evidence in the repository

- `src/menhir/infrastructure/erasure_subjects.py`
- `src/menhir/infrastructure/telemetry/erasure_inventory.py`
- `src/menhir/infrastructure/telemetry/erasure_denylist.py`
- `src/menhir/infrastructure/telemetry/helpers.py` (`secure_delete`)
- `src/menhir/services/sidecar_compaction.py`
- `src/menhir/services/erasure_backfill.py`
- `src/menhir/services/erasure_coordinator.py`
- `tests/test_erasure_subjects.py`, `tests/test_sidecar_erasure_inventory.py`,
  `tests/test_sidecar_physical_erasure.py`, `tests/test_erasure_backfill.py`

## Amendment 2026-12-21: digests of erased retry keys are kept

[ADR 0028](0028-one-write-admission-for-erased-sources.md) adds a second permanent trace. An erase
will record the SHA-256 digests of the retry keys it deletes as `ErasedRetryKey` graph nodes, so a
late retry cannot restore the text. They hold no text. A digest derived from a turn's text can
confirm a guess at that text for someone who has the database and knows the session details. Once
this ships ([#1345](https://github.com/Archolith/menhir/issues/1345)), the ids in `erasure_subjects`
are no longer the only trace.

## Amendment 2026-12-26: the call log

- **A call that names an erased id keeps its row** (#892). In `mcp_events` the insert trigger blanks
  the text columns instead of dropping the row, so the log still shows that the erase ran. The row
  holds the erased id, times and outcome until normal retention removes it.
- **Call text with no key is cleared once, without the opt-in** (#894). Rows older versions wrote
  with no node, namespace or session leave every later erase incomplete. The first open nulls their
  `payload_preview` and `error`, including rows an operator had accepted with a waiver. The
  `pre-cf29` stamp in `session_id` is not a key.

## Non-goals

This ADR does not cover graph-side erasure (ADRs 0006, 0018 and 0019), backups or log rotation.
