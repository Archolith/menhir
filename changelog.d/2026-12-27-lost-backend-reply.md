## 2026-12-27 - A slow server no longer looks like a failed write (#1810)

- UPGRADE STEP: after upgrading the server, restart your editor or MCP clients. A client still
  running the old version can misreport results, such as a refused reject shown as deleted.
- When the MCP client talks to a separate Menhir server, it now waits for an answer as long as the
  tool may run. It used to give up after 30 seconds, while the server carried on and saved the
  change.
- When a write gets no answer, the error says the outcome is unknown and asks you to check before
  trying again. It used to say the server was unreachable, so a retry could add a second todo. A
  server that cannot be reached at all is still reported as unreachable.
- Running `ingest_project` again on an unchanged project now queues the project's summary if an
  earlier run did not get that far. It does not bring back a summary you erased. Scanning
  changed files, or using `force=True`, can save it again.
- `add_memory` and `add_memory_and_track` still return the new memory's id when the queue status
  cannot be read in time. `delete_memories` still reports on every id when one erase stalls.
