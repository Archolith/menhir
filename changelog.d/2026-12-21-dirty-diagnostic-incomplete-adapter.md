## 2026-12-21 - Return HTTP 503 from /tool-events/dirty when adapter lacks stale_anchored_memories (#1485)

- `src/menhir/api/routes_tool_events.py`: Check that both `list_dirty_files` and `stale_anchored_memories` are callable on `graph_adapter` before invoking either, returning HTTP 503 (`tool-event diagnostics unavailable`) instead of raising `AttributeError`.
- `tests/test_hook_center_tool_events.py`: Add regression test verifying HTTP 503 when an adapter implements only `list_dirty_files`.
