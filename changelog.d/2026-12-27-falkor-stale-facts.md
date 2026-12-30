## 2026-12-27 - FalkorDB: an ingest no longer brings back a fact that ended or was deleted

- An ingest that loaded a fact before another writer ended or deleted it could save its old copy
  over the change on FalkorDB: the fact became current again, or came back. FalkorDB now keeps the
  end of an expired fact and never recreates a deleted one, as Neo4j already did (#258).
  The rest of the episode is saved as usual.
- `MENHIR_FACT_ENDED_BY` is documented as Neo4j only; on FalkorDB it logs a warning and records
  nothing.
- Updates `archolith-graphiti-core` to the release that has the FalkorDB save rules this needs.
