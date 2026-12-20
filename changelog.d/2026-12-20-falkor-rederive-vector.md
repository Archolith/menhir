## 2026-12-20 - Fix FalkorDBLite fact vector writes after rederivation (#1466)

- Fact rewrites and embedding retries now store a native FalkorDBLite vector instead of a list, which can break fact similarity search across the queried silo.
- A failed embedding still clears the old vector and queues a retry. Neo4j writes and existing graph data are unchanged.
