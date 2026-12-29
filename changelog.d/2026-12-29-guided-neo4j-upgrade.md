## 2026-12-29 - Guided Neo4j upgrade in menhir up

- `menhir up --compose-neo4j` now backs up and upgrades Neo4j 5 data itself for the compose container, asks first and needs a terminal (there is no yes-flag). It needs free disk space for the data plus the state directory.
- It backs up to a new `menhir-backup-<UTC time>` folder next to the state directory (mode 0700), never deletes or restores anything, and a second run after a stop is safe. A `git pull` no longer converts the data silently.
