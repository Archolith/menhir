## 2026-12-27 - On FalkorDB, saving an episode no longer brings back an expired or deleted fact

- On FalkorDB, a fact that is marked expired or deleted while an episode that mentions it is being processed now stays that way. Before, saving the episode could make it current again. Neo4j already worked this way.
