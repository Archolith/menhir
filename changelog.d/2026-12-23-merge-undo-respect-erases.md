## 2026-12-23 - merging and undoing a merge respect erases (ADR 0028 step 3)

- A merge or a merge undo (including the legacy undo) that started before an erase no longer writes the erased text back into the graph. The graph write is refused and the operation ends as `FAILED`, so the two entities are free for a later attempt.
- The operation journal no longer accepts a new merge or undo entry holding text of an item an erase has since removed; the call reports `PREPARE_FAILED`. Running it again reads the current data.
- The stored merge history skips a merge whose text an erase removed while the merge ran.
- An undo refused this way reports `UNMERGE_REFUSED_BY_ERASE`; a refused merge reports `MERGE_REFUSED_BY_ERASE_FENCE`. A replayed merge or undo that an erase has overtaken is closed as `FAILED`, and the dry run predicts it.
- Merge and undo entries that were still `PREPARED` when this version was installed carry no erase marker: if their change was already applied they are marked committed, otherwise they are closed as `FAILED` and can be run again.
- A merge write now waits its turn behind other writes to the same namespace, and any erase finishing in that namespace while a merge or undo is in flight refuses it.
- An undo dry run, including the legacy undo preview, reports the refusal the live undo would get.
- Startup recovery reports a merge or undo it closed because of an erase as `CLOSED_UNAPPLIED` (`closed_unapplied` in a coordinator's sweep). It does not block write readiness.
- `scripts/backfill_merge_audit.py` now counts only stored entries as backfilled and prints a separate count of those not stored: an erase covers them, they carry no namespace, or the write failed.
