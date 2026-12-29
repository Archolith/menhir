## 2026-12-29 - Guided Neo4j upgrade in menhir up

- `menhir up --compose-neo4j` now backs up and upgrades Neo4j 5 data itself for the compose container, asks first and needs a terminal (there is no yes-flag). It needs free disk space for the data plus the state directory.
- It backs up to a new `menhir-backup-<UTC time>` folder next to the state directory (mode 0700), never deletes or restores anything, and a second run after a stop is safe. A `git pull` no longer converts the data silently.
- If anything fails or you press Ctrl-C before the new Neo4j starts, it starts the old Neo4j again and tells you whether that worked; the data is not converted in that case. The backup file is now checked end to end.
- If the Neo4j container could not start (for example because its port was taken), the next `menhir up --compose-neo4j` replaces that container, so Neo4j no longer stops right after starting.
