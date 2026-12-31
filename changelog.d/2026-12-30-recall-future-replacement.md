## 2026-12-30 - Recall keeps a fact current until its future replacement starts

- When a memory says something will change on a later date ("moving to Rome in March"), recall now
  keeps the old fact current until that date and labels the new one as future. Before, the old fact
  was labelled superseded as soon as the change was learned, so nothing was shown as current.
- The reply says "replacement learned <date>" for such a fact, and "superseded <date>" once the change
  date has passed. Works the same on Neo4j and FalkorDB.
