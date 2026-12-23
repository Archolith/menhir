## 2026-12-22 - A failed erase attempt marks itself ended (ADR 0028 decision 6)

- After a failed first attempt, and after a FAILED dispatcher replay of an erase, the row gets the ended mark, written once the heartbeat has stopped and after the last graph call. No mark for lost ownership, a stale transition or a `BaseException`. A lost fence entry (`ErasureAttemptLostError`) counts as an ordinary failure while the row is still PREPARED under the token, and gets no mark if the row moved or cannot be read; `replay_prepared_row` itself and the operator finish write none.
- A marked owner token cannot renew its lease again. Every retry claims the row with a new token first.
- A mark that cannot be written is kept in the process and written by `flush_pending_ended_marks(journal)`. Nothing calls the flush yet; the scheduled retry job will.
- The scheduled retry job is not in this change. Until it is, an unfinished erase is retried only by live replay at the next start (`MENHIR_SAGA_RECONCILE_STARTUP_MODE=live`; the default `observe` does not replay), once the earlier writer counts as abandoned. The caller text `Menhir retries it automatically.` assumes the job ships in the same release.
- `ErasureCoordinator` errors now reach backend callers as `ErasureUnfinishedError` (HTTP 500, code `erasure_unfinished`), and `BackendClient` raises the same type from that reply.
