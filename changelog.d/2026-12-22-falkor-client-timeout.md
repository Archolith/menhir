## 2026-12-22 - Let long FalkorDB statements finish

- On FalkorDB, a statement that ran longer than 5 seconds, such as deleting a very large namespace, failed with a timeout even though the database was still working on it. That limit was a default of the redis library, not a Menhir setting, and it is gone. Limits that Menhir sets itself for single statements still apply. A statement that never finishes now waits instead of failing after 5 seconds.
