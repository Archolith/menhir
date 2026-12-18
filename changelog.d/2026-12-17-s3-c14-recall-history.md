## 2026-12-17 - Fix: keep recall history results and diagnostics accurate

- REST recall history preserves retired labels.
- The MCP recall_history endpoint refuses a malformed limit as an invalid argument when called
  directly; MCP clients already get a validation error from the tool's typed `limit` first.
- MCP only checks for an empty namespace after history search completes, not when embeddings are unavailable.
