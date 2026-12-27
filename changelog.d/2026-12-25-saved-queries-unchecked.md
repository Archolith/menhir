## 2026-12-25 - a memory erase says when saved search queries were not checked (#895)

- With the opt-in query log on (`MENHIR_TELEMETRY_RECORD_RECALL_QUERIES`), erasing one memory now replies `erased_incomplete` with the reason `saved_queries_unchecked` while saved query text exists, because those queries cannot be checked for the memory's text. Before, it replied `erased`.
- The erase is still finished: nothing is blocked or retried. Saved queries go when the namespace they were saved in is erased, or when their retention period ends.
