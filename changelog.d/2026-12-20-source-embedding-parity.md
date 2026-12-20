## 2026-12-20 - FalkorDBLite source embedding repair (#1361)

- Repair and re-embedding now apply the same visibility checks as snapshot embedding coverage and Neo4j. Candidate, gone and erase-marked episodes stay out of the embedding population. Retired episodes remain eligible for historical searches.
- After reaching the failure limit, FalkorDBLite waits seven days before retrying, matching Neo4j.
