## 2026-12-17 - Stamp new graph links with verified write scope

- Correlation writers persist scope for newly created links only when the ingest operation and both linked rows agree. Existing edges and unscoped discovery are not promoted into scoped adjacency.
- Explicitly scoped conflict-resolution bridges use the same new-edge rule. Unscoped decay and unstamped historical links are unchanged.
