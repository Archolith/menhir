## 2026-12-30 - Recall no longer returns memories that are still being processed

- Recall no longer puts a memory in its results while that memory is still being processed, and it no longer waits for processing to finish. A memory you just saved appears once it has been processed.
- When memories are still being processed, the recall `note` now says how many (a count only, no text). The count includes memories finished by the verbatim skip whose extraction is still waiting. The `memory://search/{term}` resource shows the same note.
- The `wait_for_pending` option is gone from recall, from the `menhir_client` package and from the backend recall call. Restart MCP clients after the server upgrade, because an older client still sends the option and the server no longer accepts it.
