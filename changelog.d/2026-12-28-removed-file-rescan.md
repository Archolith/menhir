## 2026-12-28 - Neo4j 2026.11.0, and rescanning works after a file is removed

- The compose files, `menhir up --compose-neo4j`, the release image and CI now use Neo4j 2026.11.0, and Neo4j 5 is
  no longer supported. **Back up your database before you move it**: the upgrade is one-way. Steps, and how to go back:
  `docs/post-install.md`, "Moving from Neo4j 5". A compose file that `menhir up` already wrote keeps its version
  until you change it.
- Startup now recognises the name that new Neo4j 2026.11 databases give a uniqueness constraint. Without this,
  Menhir would have refused to start on a new database.
- On Neo4j 5.26.0 to 5.26.32 a rescan could fail with "Node with id N has been deleted in this transaction" when a
  file had been removed. That is a Neo4j bug, and 2026.11 does not have it (#1852).
- On databases created by Neo4j 2026.11, a link saved at the same moment as a merge, an undone split, a decay delete or
  a project rescan could have been deleted with the old row. Those steps now hold off new links there too.
- Similarity search no longer trusts a vector index that Neo4j 2026 compressed (`BINARY`, its new default), because such
  an index can miss better matches. It scans instead. Indexes Menhir creates are uncompressed and still used.
