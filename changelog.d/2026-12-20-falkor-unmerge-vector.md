## 2026-12-20 - Preserve native entity name embeddings during FalkorDBLite unmerge

- Restore a snapshotted name embedding as a vector in the same write that restores the entity, so merge and unmerge do not turn vector matches into keyword-only recall. Existing graph data is not rewritten.
