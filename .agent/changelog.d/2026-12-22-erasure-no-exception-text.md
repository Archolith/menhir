## 2026-12-22 - Erase failures are recorded by exception type only

- The erasure coordinator logs, returns and stores the exception type for an erase, not its text (ADR 0028 decision 6): the PREPARE failure, the purge failure, and the WAL checkpoint, census, observation drop, fence release and orphan release logs. The reconcile dispatcher does the same for `EXPLICIT_ERASURE` rows; other kinds keep their text. The exception still propagates unchanged.
- Still open: a failed graph step stores `Type: text` in `last_error` until the next successful purge clears it.
- `reopen_quarantined_erasure` refuses an undecodable `resolved_by_token` without quoting it.
