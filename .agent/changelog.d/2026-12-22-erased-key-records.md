## 2026-12-22 - An erase records retry keys before it deletes (ADR 0028 decision 2)

- Each turn `turn_key` and episode `ingest_key` an erase removes becomes one `ErasedRetryKey` node (`record_key`, `key_type`, `namespace_key`, `op_id`), written before the first graph delete. Nothing reads them yet.
- `record_key` comes from `domain/erased_keys.erased_record_key`; the write admission must use the same function.
- If recording fails, nothing is deleted, the fence stays closed and the row stays PREPARED. A reset records nothing.
- A namespace erase records in keyset batches of 1000, each a checked write; a held replay checks each batch against its member list.
- Subject exports and replay snapshots leave the label out on both engines.
- The two new indexes are required phase-one indexes on both engines, so an existing install creates them at its next start (which re-runs the idempotent phase-one bootstrap once).
- Gap until the write admission: the first attempt of a namespace erase has no member list, so a turn or episode written between the recording and the delete is deleted without a record.
