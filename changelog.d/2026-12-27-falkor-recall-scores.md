## 2026-12-27 - FalkorDB recall scores match Neo4j

- On FalkorDB, recall no longer drops matching saved values because their similarity score was measured on a different scale from Neo4j. The same minimum similarity setting now means the same thing on either database.
- Similarity scores shown for past messages on FalkorDB now match Neo4j. Their order is unchanged.
- If you set `MENHIR_PERSONAL_MEMORY_SCALAR_VERDICT_MIN_SIMILARITY` to suit FalkorDB's old scores, convert it: the new value is (1 + old value) / 2.
