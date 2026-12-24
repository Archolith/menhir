## 2026-12-22 - A scheduled job retries unfinished erasures (ADR 0028 decision 6)

- New scheduler job `erasure_retry` (60 s; `services/erasure_retry.py`, run off the event loop). It runs in every `MENHIR_SAGA_RECONCILE_STARTUP_MODE` under the scheduler lease.
- It replays only a `PREPARED` `EXPLICIT_ERASURE` row that the run claimed with a new token: `claim_ended_erasure` for an attempt marked ended, `claim_abandoned_operation(check_writes_allowed=True)` for an owner proven gone. Namespace rows run first.
- After each claimed attempt the ended mark is written, however it ended. At 8 counted failures the next run moves the row to `NEEDS_REVIEW` without a replay or a wait and logs one warning; the fence stays closed.
- The job result, the logs and `last_error` carry op ids and exception type names only. No row's exception fails the job; a failure to list rows does.
- The replay is not inside the scheduler's `revocation_scope`: the row's claim protects it, as for an API erase. A lost scheduler lease or a stop only keeps the next row from starting, as does the 60 s budget per run.
- `claim_route(row)` (`erasure_ended_mark.py`) is shared by the job and the re-send; `_readable_retry_count` is now `readable_retry_count`.
