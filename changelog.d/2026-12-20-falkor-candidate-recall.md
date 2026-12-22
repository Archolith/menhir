## 2026-12-20 - Approved candidates are recallable on FalkorDBLite (#1225)

- Approving a candidate on FalkorDBLite now stores its name embedding as a vector. Before, the plain list broke vector search over entity names for the whole silo, and for recall with no namespace, so recall fell back to the other search methods.
- On FalkorDBLite, a blank or whitespace-only namespace passed to candidate promotion now means no namespace filter, matching Neo4j and the other candidate operations. Before, a blank string matched only the default silo and whitespace matched nothing.
