## 2026-12-20 - Scoped TODO links (#1379, #1294)

- Scoped `get_todo` reads on Neo4j and FalkorDBLite now filter inbound memory names and UUIDs, including links to shared TODOs. Memories without a namespace or group ID are hidden from scoped reads.
- FalkorDBLite now accepts the same new memory links as Neo4j (`mentions` and `addresses`). Existing `blocks`, `informs` and `related` links remain readable within scope.
