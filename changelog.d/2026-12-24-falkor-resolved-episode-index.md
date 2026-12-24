## 2026-12-24 - Fix: FalkorDB indexes the link from a queue row to its episode (#1349)

- `src/menhir/infrastructure/schema.py`, `falkor_schema.py`: `Episodic.resolved_episode_uuid` is now a required index. Neo4j already created it; on FalkorDB every lookup of the row behind an episode (recall labels, provenance, pins, enrichment stamps) scanned all episodes. With 40,000 messages the recall-label lookup went from about 300 to 100 ms.
- An existing FalkorDB store builds the index at its first start after the update. FalkorDB rebuilds all indexes of the label for this, so that start takes longer: about 13 s with 40,000 messages of 700 characters, 76 s with 4,000 characters each.
- FalkorDB startup now waits as long as an index build advances, and refuses to start only when it stalls for 10 seconds. Before, it gave up after 10 seconds in all, so the first start on such a store failed.
