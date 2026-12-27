## 2026-12-27 - FalkorDB startup waits for every index build

- On FalkorDB, startup now waits for Graphiti's index setup to finish instead of giving up after 15 seconds.
- On FalkorDB, startup also waits until the node and relationship indexes it starts, or finds still being built, are finished before anything can save; Neo4j is unchanged.
