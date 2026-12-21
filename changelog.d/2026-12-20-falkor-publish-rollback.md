## 2026-12-20 - Roll back failed and vetoed FalkorDBLite publishes as Neo4j does

- A FalkorDBLite publish that fails, is vetoed or is cancelled now leaves the graph as it was, as a Neo4j transaction rollback does. It no longer leaves new entities and facts, summaries, vectors and labels merged into existing entities, the expiry set on older facts, or the conflict and entity-kind records written after the main save (#1347).
- The undo only takes back what the publish itself wrote: changes other writers make during the publish stay, and a fact another writer moved is restored where it now is.
- A publish whose undo cannot finish holds its namespace: later publishes there finish that undo first, or wait with the transient fence reason `rollback_pending`. A publish interrupted by a crash is undone at the next start.
