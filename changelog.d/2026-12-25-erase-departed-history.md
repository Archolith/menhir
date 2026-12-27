## 2026-12-25 - Purge the history of items that already left an erased namespace (#895)

- A namespace erase now also purges the sidecar history of items that already left that
  namespace, whether deleted, merged away, expired or rebuilt: revision, lifecycle and failure
  rows, and finished journal snapshots. It finds them through `departed_subjects`, plus the
  uuids reserved by the namespace's Episodic queue nodes.
- An item the graph still holds elsewhere keeps its history. Erasing a single memory is
  unchanged.
- `departed_subjects` is also filled from older journal and merge-audit rows, once when the
  journal is first opened (guarded by the new one-row marker table
  `departed_subjects_backfill(done_at)`) and again at every namespace erase.
- `erasure_subjects` gains the subject type `DEPARTED_UUID`: purged and denylisted like
  `NODE_UUID`, never a graph delete target.
- If the departed list or the graph liveness check cannot be read, the erase deletes nothing
  before it starts, or stops before the graph delete and is retried. A dry run includes these
  items and writes nothing for them.
- Limits: old history that nothing can match to a namespace is still left, and a snapshot of
  another delete or merge that is still unfinished during the erase is cleared only by a later
  erase of the same namespace.
