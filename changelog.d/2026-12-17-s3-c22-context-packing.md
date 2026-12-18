## 2026-12-17 - Bound context packing and public token budgets (S3 C22)

REST and MCP use a 100–10,000-token public range, while internal hooks can still pass a smaller remaining allowance. Context packing now accounts for TODOs and fallback notices, normalizes internal blank lines, and preserves distinct recall warnings during deduplication. The MCP temporal lookup and receipt footer no longer block the event loop.
