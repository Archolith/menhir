## 2026-12-28 - FalkorDB finds the first entity's facts after a restart

- FalkorDB only: after a restart, some lookups missed facts that start or end at the first record ever
  stored in the database ([FalkorDB#3512](https://github.com/FalkorDB/FalkorDB/issues/3512)). Menhir now
  rebuilds the relationship indexes each time it opens the database, before anything can write to it.
  The stored data was never affected, and existing databases are corrected on the next start.
- Opening a large database takes longer: about 3 seconds more with 68,000 entities and facts. Starting
  the server can open the database more than once, and each opening takes that long. If the rebuild is
  interrupted, the next opening finishes it. Neo4j is unchanged.
