## 2026-12-26 - The call log and erasure (#894, #892)

- An erase now reports `erased_incomplete` when the MCP call log (`mcp_events`) still holds old text
  that no erase can reach. Before, rows from older versions with no memory id, namespace or session
  were stamped with a placeholder session and then counted as reachable.
- The first open with this version clears that unreachable text once (`payload_preview` and `error`)
  and keeps the ids, times and outcomes. It cannot be undone. It includes rows accepted earlier with
  a waiver. If the clear fails, Menhir still starts, logs a warning and tries again at the next start.
- The log row for an erase call is no longer dropped. It is kept without text, and so are later calls
  that name an erased memory. The erased memory's id therefore stays in the call log until the row
  ages out (30 days by default).
