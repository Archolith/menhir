## 2026-12-23 - FalkorDB parity fixes (#1509, #1335, #1533, #1566)

- On FalkorDB, stamping the world-end expiry used Neo4j's `datetime()`, which FalkorDB does not have; it is now written by its own FalkorDB statement. The direct persist path saved nothing on FalkorDB and now does.
- On FalkorDB, quarantined held projection rows are now superseded by later dirty-target updates and reconciliations instead of being retained.
- Publishing a project name on FalkorDB checks ownership and writes the project in one command; this is now documented and covered by a race test, with no behaviour change and no lock added.
- The FalkorDB decay delete now bridges the neighbours and deletes the node in one command, so a failure cannot leave a bridge behind; when FalkorDB rejects the command with one of the listed statement errors, the journal row now closes as rolled back instead of staying prepared.
