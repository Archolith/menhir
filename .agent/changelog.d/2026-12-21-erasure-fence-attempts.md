## 2026-12-21 - Record which attempt holds an erasure fence (ADR 0028, stacked step 1)

- New `src/menhir/infrastructure/erasure_fence_attempts.py`. A fence can record the attempt that holds it in `erasing_attempts`. `take_attempt` and `release_attempt` write only where that attempt is still current, so a replaced attempt cannot seal or release its replacement's fence.
- `seal_memory` and `seal_namespace` accept an optional `attempt_id` and `owns`. No caller passes them yet, so erases behave as before. A later step wires in the coordinator.
