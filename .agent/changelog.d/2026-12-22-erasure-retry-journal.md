## 2026-12-22 - Journal support for retrying an ended erase (ADR 0028 decision 6)

- `graph_operations` gains `erasure_attempt_ended_token`, `erasure_retry_count` and `erasure_next_retry_at` (nullable, migrated additively; listed as text-free in the erasure inventory).
- New `record_erasure_attempt_ended` (the owner marks its attempt over; counted once, with a backoff of 60 s doubling to 3600 s) and `claim_ended_erasure` (another claim takes the row only on the current owner's own mark, with a token that never held the op; records a `retry` claim). Takeover and operator reopen clear the mark; reopen also clears the count.
- No caller uses them yet, so behavior does not change. Internal only; nothing in `changelog.d/`.
