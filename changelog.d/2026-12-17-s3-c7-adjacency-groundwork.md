## 2026-12-17 - Fix: harden recall adjacency and independent follow-up updates (S3 C7)

- Skip invalid adjacency rows, non-positive weights and self-loops without losing valid rows. Unidentified edges can still rank but are not reinforced.
- Isolate failures in access tracking, edge reinforcement and rehydration scheduling so one failed follow-up does not suppress the others.
- Graph ownership and time fences for adjacency, and any change to explicit context inputs, remain separate from these defensive changes.
- Log failed follow-up writes with their stack trace, exception class chain and any Neo4j status code, but never the exception messages, and count skipped adjacency rows by reason.
