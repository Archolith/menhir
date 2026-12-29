## 2026-12-29 - The FalkorDB 4.22 workarounds are gone

- Menhir supports FalkorDB 6.4 only (`falkordblite==1.0.0`) and refuses to start on an older `falkordblite`. The code that worked around FalkorDB 4.22 faults is removed. No Menhir release shipped FalkorDB, so there is no data to move.
- FalkorDB no longer rebuilds its relationship indexes each time the database is opened, so a large database opens faster. Facts of the first entity are still found after a restart.
- Text joins, range comparisons on indexed text, nullable vectors and the ineligible-name regex use the same Cypher on both databases. The ineligible-name pattern is anchored, so FalkorDB accepts exactly the names Neo4j accepts.
- A publish no longer waits for Graphiti's first index build. Startup still waits for it when Graphiti's client failed to build.
