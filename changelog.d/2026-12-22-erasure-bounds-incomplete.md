## 2026-12-22 - An erase reports `bounds_incomplete` when its purge boundary omits a table

- A namespace erase whose stored purge boundary has no entry for a sidecar table that exists and has an integer key (for example a table created after the erase began, with the boundary written by an older build) now finishes as `erased_incomplete` with the reason `bounds_incomplete`. Before, the rows already in that table stayed in place and the erase could report complete. Nothing beyond a known boundary is deleted; the reason is recomputed on every replay.
- Boundaries captured from now on record an explicit 0 for a table that does not exist yet, so a table created later does not raise the reason.
