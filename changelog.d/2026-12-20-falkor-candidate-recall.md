## 2026-12-20 - Approved candidates are recallable on FalkorDBLite (#1225)

- Approving a candidate on FalkorDBLite now stores its name embedding as a vector. Before, the plain list made name-vector search fail for the whole silo, so recall fell back to the other search methods.
- On FalkorDBLite, a whitespace-only namespace passed to candidate promotion now means no namespace filter, as it already did on Neo4j and in the other candidate operations.
- Candidates approved on FalkorDBLite before this change still hold the list value, so re-approving them won't help. Back them up and delete them, or re-stage them, before relying on name-vector recall.
