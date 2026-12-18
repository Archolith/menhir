## 2026-12-17 - Fix: keep recall history results and diagnostics accurate

- REST recall history preserves retired labels; MCP reports malformed limits as invalid arguments.
- MCP only checks for an empty namespace after history search completes, not when embeddings are unavailable.
