## 2026-12-26 - Erase also reaches entities that were merged away

- Erasing a memory removed a shared entity's merge history from the graph before reading it, so saved history of entities that had been merged away could keep the erased text (#904).
- The erase now reads that history first, purges the saved history of merged-away entities that came from the erased memory, and counts those merges as no longer reversible.
- History removed by an earlier erase cannot be recovered this way. See `docs/your-data.md`.
