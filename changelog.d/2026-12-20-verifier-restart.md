## 2026-12-20 - Verifier recall after a Menhir restart (#1226)

- Added a two-silo regression test on Neo4j and FalkorDBLite. It checks that changing one register flags only its own belief and that recall retains the observation and review metadata after reopening the graph.
