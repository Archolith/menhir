## 2026-12-17 - Fix: bound recall source memories and pending episode handling (S3 C4)

- Compact recall now limits returned source episodes without overriding the configured source-memory policy, reports only actual cuts, and keeps direct hits when optional neighbor expansion is unavailable.
- Pending waits honor the requested limit within the bounded backend budget, continue after a vanished episode, and batch-refresh remaining processing snapshots.
- Observation dedup keeps a duplicate winner and corresponding subject context. Disabling scalar state hides stored state Views from ranked recall.
