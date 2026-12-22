## 2026-12-17 - Prepare counting target selection for default-silo cutover

- Add a counting-only planner that emits at most one job per silo: it folds the two default spellings before applying the job limit and keeps dirty work first. Omitted and empty overrides stay distinct.
- The planner is not connected to the running scheduler. Before cutover, feed it discovery without a raw-spelling limit that can hide named work. Existing selection queries, leases, cursors, and other lanes are unchanged.
