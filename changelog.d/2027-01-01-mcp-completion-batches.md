## 2027-01-01 - Group concurrent MCP success records

- Set `MENHIR_MCP_GROUP_COMMIT=1` to group up to 64 adjacent MCP success records for the same store. The tracker still waits for the transaction to finish. Individual writes remain the default.
- The event store keeps full synchronization for these commits. A bad row is isolated after rollback. Custom stores retain their existing record method.
- Added coverage for commit visibility, redaction, identity, cancellation, shutdown, queue saturation, locked databases and erasure barriers.
