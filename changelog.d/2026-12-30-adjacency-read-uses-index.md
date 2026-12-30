## 2026-12-30 - Recall finds links between its candidates without scanning the whole graph

- Every recall reads the links between its candidate memories. That read did not say the candidates are entities, so the database could not use the uuid index and scanned every node. It now uses the index. On a copy of an 80,000-node database the read went from about 357 ms to 4 ms for 50 ordinary memories, and returned the same links.
