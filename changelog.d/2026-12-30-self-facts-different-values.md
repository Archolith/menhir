## 2026-12-30 - Recall keeps a confirmed and an inferred fact about you when their values differ

- Recall treated a confirmed and an inferred fact about the user as the same when more than 80% of their words matched. A long fact that differed only in a number, a date or a "not" was dropped, and the other one was marked `corroborated`. Both are now kept, and neither is marked. Facts that say the same thing are still combined. `build_context` and recall now share one comparison (#1908).
