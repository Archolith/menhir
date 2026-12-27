## 2026-12-27 - FalkorDB: an ingest no longer brings back a fact that ended or was deleted

- An ingest that loaded a fact before another writer ended or deleted it could save its old copy
  over the change on FalkorDB: the fact became current again, or came back. FalkorDB now keeps the
  recorded end and never recreates a deleted fact, as Neo4j already did (#258).
- When the ingest also saves both entities of the deleted fact, the FalkorDB publish is rolled back
  and the episode is retried against the current graph.
- `MENHIR_FACT_ENDED_BY` is documented as Neo4j only; on FalkorDB it logs a warning and records
  nothing.
- Uses `archolith-graphiti-core==0.32.1.post6`, which has the FalkorDB save rules this needs.
