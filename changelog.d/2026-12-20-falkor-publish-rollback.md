## 2026-12-20 - Roll back failed and vetoed FalkorDBLite publishes as Neo4j does

- A FalkorDBLite publish that fails or is vetoed now leaves the graph as it was, as a Neo4j transaction rollback does. It no longer leaves new entities, summaries and name vectors merged into existing entities, or the expiry set on older facts. A veto no longer skips cleanup (#1347).
- A publish interrupted by a crash is undone at the next start, before the existing twin sweep runs.
