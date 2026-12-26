## 2026-12-25 - FalkorDB saves no longer lose their links while an index is built

- On FalkorDB, the first background consolidation added a search index to `Entity` while saves were running. A save at that moment could keep its new nodes but lose every link between them, without an error, or crash the embedded database. Startup now builds that index before anything writes, on existing stores too (#1633).
- As a safety net, a FalkorDB save whose links were not all written is undone and retried a bounded number of times, instead of being kept with links missing.
- A stored fact whose endpoint was erased or merged in the meantime is still skipped, and does not fail the save.
