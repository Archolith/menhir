## 2026-12-25 - Clear unmatched history text once at upgrade (#895)

- A background job runs once after upgrade and blanks the text of history rows about items that
  are gone from the graph and whose namespace was never recorded: `memory_revisions`,
  `lifecycle_actions`, `pending_actions`, `failure_events`, `episode_task_events`,
  `lifecycle_events`, `llm_usage_events` and closed delete rows of `graph_operations`. This is
  irreversible.
- The first start after the upgrade only records the time. The text is cleared by the first start
  at least a day later.
- It keeps rows about items still in the graph, items with a recorded namespace, rows naming
  several items unless all are unmatched, undo-merge and undo-split data and the items it could
  bring back, rows older than the graph's oldest item, and rows from the hour before that first
  start or later.
- It clears nothing and tries again at the next start if the graph is empty, unreadable, younger
  than that cutoff or holds no item the older history names, or if the `departed_subjects` backfill
  has not finished. It never clears if normal starts have recorded two graphs in the same history
  file; a graph served only in benchmark or candidate-readonly mode is not recorded.
- `delete_namespace` now adds `undo-merge history that no longer names its namespace` to
  `not_covered` when an unattributed undo-merge row is kept, or `undo-merge history could not be
  checked` when the check cannot finish. This applies to `dry_run` and a real erase, and a real
  erase's `complete` is then false. Nothing else about the reply changes.
