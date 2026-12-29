## 2026-12-29 - Menhir refuses a Neo4j older than 2026.11

- Menhir reads the Neo4j server's version before it sends any statement, and refuses a server older than 2026.11.0 without changing the database. The error names the version found and points to the upgrade steps.
- `menhir check` and `menhir up` show the same message. `menhir serve` exits with code 5, and `menhir serve-watch` stops instead of restarting. FalkorDB is unaffected.
