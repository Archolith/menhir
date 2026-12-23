## 2026-12-22 - A failed erase attempt marks itself ended (ADR 0028 decision 6)

- After a failed first attempt, and after a FAILED dispatcher replay of an erase, the row gets the ended mark, written once the heartbeat has stopped and after the last graph call. No mark for lost ownership, a stale transition or a `BaseException`. A lost fence entry (`ErasureAttemptLostError`) counts as an ordinary failure while the row is still PREPARED under the token, and gets no mark if the row moved or cannot be read; `replay_prepared_row` itself and the operator finish write none.
- A marked owner token cannot renew its lease again. Every retry claims the row with a new token first.
- A mark that cannot be written is kept in the process and written by `flush_pending_ended_marks(journal)`. The scheduled retry job `erasure_retry` flushes first on every run.
- The caller text `Menhir retries it automatically.` relies on that job (see the retry-job entry of the same date).
- `ErasureCoordinator` errors now reach backend callers as `ErasureUnfinishedError` (HTTP 500, code `erasure_unfinished`), and `BackendClient` raises the same type from that reply.
