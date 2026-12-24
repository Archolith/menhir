## 2026-12-22 - Let long FalkorDB statements finish

- On FalkorDB, a statement that ran longer than 5 seconds, such as deleting a very large namespace, failed with a timeout even though the database was still working on it. That limit was a default of the redis library, not a Menhir setting, and it is gone. Limits that Menhir sets itself still stop a slow read. FalkorDB ignores them for writes, so a write that never finishes now waits instead of failing after 5 seconds, and other statements can wait behind it.
