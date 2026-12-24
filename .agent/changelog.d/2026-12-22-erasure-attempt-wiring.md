## 2026-12-22 - The first attempt of an erase runs under an attempt id (ADR 0028 decision 6)

- `ErasureCoordinator` seals with a fresh attempt id, passes the attempt to every graph write and releases only that entry. A replaced attempt releases nothing and writes nothing to the journal.
- The fence is released only after the graph step is recorded, for first attempts and replays. A seal, floor or delete failure on a first attempt now leaves the fence closed until a retry or an operator opens it.
- A namespace erase stores its member list (`GRAPH_MEMBER` subjects) with PREPARE and adds what appeared before the seal ahead of the first delete. Retries enforce the list (see the attempt-replay fragment).
- Replays run under an attempt id too (see the attempt-replay fragment).
- A revocation seen at the release stops the erase before the purge. The purge transaction first proves the row is still this attempt's. A receipt checkpoint that fails before the release records the exception type on an owned row.
