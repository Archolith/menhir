## 2026-12-23 - FalkorDB parity fixes (#1509, #1335, #1533, #1566)

- On FalkorDB, stamping the world-end expiry used Neo4j's `datetime()`, which FalkorDB does not have; it is now written by its own FalkorDB statement. The direct persist path, which production does not currently use, had the same fault and is fixed too.
- On FalkorDB, a quarantined held projection row is now superseded when its target is marked dirty again, or when reconciliation drops the target, as on Neo4j. Reconciliation still stops on a quarantined row whose stored target cannot be decoded, on both engines; marking the target dirty repairs it.
- Publishing a project name on FalkorDB checks ownership and writes the project in one command; this is now documented and covered by a race test, with no behaviour change and no lock added.
- The FalkorDB decay delete now bridges the neighbours and deletes the node in one command, so a failure cannot leave a bridge behind; when FalkorDB rejects the command with one of the listed statement errors, the journal row now closes as rolled back instead of staying prepared.
