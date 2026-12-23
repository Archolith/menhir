## 2026-12-22 - A replayed erase runs under its own attempt id (ADR 0028 decision 6)

- On a real fence a replay seals (or takes over) the fence under a new attempt id and passes the attempt to every graph write; a replaced replay releases nothing and writes nothing to the journal.
- A namespace replay without a graph-step record deletes only what the stored member list names. Anything else, or a damaged list, moves the row to `NEEDS_REVIEW` with the fence closed and no sidecar purge. A row from an older version has an empty list.
- Only `complete-erasure --include-newer` lists current members again and deletes without the list.
- Member hashes are not counted as subjects, and the dry run counts a member known only by its hash as recorded.
