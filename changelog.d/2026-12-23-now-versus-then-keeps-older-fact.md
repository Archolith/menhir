## 2026-12-23 - A question comparing now with the past keeps the older fact (#1252)

- `src/menhir/domain/scalar_view_suppression.py`: a query with a current cue ("now", "today", "currently") no longer counts as a plain current-value question when it also compares, asks about change or names an earlier time, such as "Is my day off now the same as it was in March?". Recall used to drop the older fact for these. It now returns that fact beside the current value. Plain current-value questions still drop it, and the default is unchanged (#568).
- `tests/test_scalar_view_suppression.py`, `tests/test_history_intent_current_advisory.py`: regression tests for the intent, the planner and the full recall path.
- `.agent/audit/units/S3.6.1.json`: invariants I6 and I8 state the new rule.
