## 2026-12-22 - Erase failures are recorded by exception type only

- The erasure coordinator logs, returns and stores the exception type for an erase, not its text (ADR 0028 decision 6): the PREPARE failure, the purge failure, and the WAL checkpoint, census, observation drop, fence release and orphan release logs. The reconcile dispatcher does the same for `EXPLICIT_ERASURE` rows; other kinds keep their text. The exception still propagates unchanged.
- The twin erase compensation logs and returns the exception type only.
- `reopen_quarantined_erasure` refuses undecodable `request_json`, `owner_token` or `resolved_by_token` without quoting it.
- Still open:
  - A failed graph step stores `Type: text` in `last_error` until the next successful purge clears it.
  - Outer layers can still log or return an erase's exception text: the `delete_memories` error row, the MCP tool tracker log, the HTTP handler's traceback and the writer heartbeat log.
  - A replay can report complete when the first attempt failed after the delete but before its record.
  - An erase that deleted only derived facts reports `nothing_to_erase` and hides failed checks.
