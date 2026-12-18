## 2026-12-17 - Fix: bound recall source memories and pending episode handling (S3 C4)

- Compact recall now limits returned source episodes without overriding the configured source-memory policy, reports only actual cuts, keeps session-window neighbors additive to that cap, and keeps direct hits when optional neighbor expansion is unavailable.
- Pending waits honor a smaller requested limit but never return more than 3 pending fallback rows, so ranked results keep the remaining slots; they also stay within the bounded backend budget, continue after a vanished episode, and batch-refresh remaining processing snapshots.
- Observation dedup keeps a duplicate winner and corresponding subject context. Disabling scalar state hides stored state Views from ranked recall.
