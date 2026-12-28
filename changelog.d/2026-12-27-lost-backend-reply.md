## 2026-12-27 - A slow server no longer looks like a failed write (#1810)

- When the MCP client talks to a separate Menhir server, it now waits for an answer as long as the
  tool may run. It used to give up after 30 seconds, while the server carried on and saved the
  change.
- When a write gets no answer, the error says the outcome is unknown and asks you to check before
  trying again. It used to say the server was unreachable, so a retry could add a second todo. A
  server that cannot be reached at all is still reported as unreachable.
- Running `ingest_project` again on an unchanged project now queues the project's summary if an
  earlier run did not get that far. A summary that was erased stays erased unless you use
  `force=True`.
