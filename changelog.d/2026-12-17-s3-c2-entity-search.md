## 2026-12-17 - Fix: report keyword-only recall and bound entity search (S3 C2)

- Recall now marks keyword-only fallback results when semantic entity search is unavailable. Lexical hits use the existing keyword scoring rules, including on Falkor vector-dimension errors, so they are no longer cut by the similarity floor: during an embedding outage recall can return more keyword matches than before, including loose matches for off-topic queries.
- An embedder error that is not a provider outage is logged as an error, and recall still returns keyword-only hits instead of no entity results.
- Entity search bounds and deduplicates returned rows without changing scope verification. An incomplete cosine count is still reported as unavailable when its cap cannot be established.
- Direct retrieval embeddings share the cache, breaker, and replay handling of Graphiti-managed embeddings.
