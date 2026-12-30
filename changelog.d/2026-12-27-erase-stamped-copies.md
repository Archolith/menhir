## 2026-12-27 - Erase leftover copies that startup has stamped (#1823)

- The clean-up of an erased memory's leftover Graphiti copies now also finds the ones that the startup backfill has marked `READY`. Before, the first 0.4 start on a Neo4j graph from an older version hid them, so the erased text stayed in the graph and showed in recent memories. A graph that an earlier start has already stamped is cleaned up too.
- On FalkorDB, the startup clean-up now also removes a stamped copy that an interrupted save left without a link, with the facts only that copy supports.
