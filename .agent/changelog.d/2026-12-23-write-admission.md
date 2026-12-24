## 2026-12-23 - `execute_copy_fenced` is the write admission (ADR 0028 decision 1)

- It takes `read_epoch: int | NEW_TEXT`; anything else is a `TypeError` before any lock. `read_epoch: int | None` is gone from the derived writers; candidate approval with no stored epoch returns `not_written`.
- Sources are refused by a marker or `rederive_pending`; `anchor_uuids` by a marker only; `retry_keys` by an `ErasedRetryKey`. Only the re-derive job passes `repairs_flagged=True`.
- New reasons: `retry_key_erased` (permanent) and `source_rederive_pending` (neither permanent nor transient).
- No product writer passes `NEW_TEXT` or `retry_keys` yet.
