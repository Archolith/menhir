## 2026-12-21 - Expose tool-event project fallback, guard unscoped dirty marking, and log hook missed marks (#1490, #1491)

- `src/menhir/api/routes_support_tool_events.py` and `src/menhir/api/routes_tool_events.py`: Expose `project_fallback_used` on `ToolEventResponse` and treat blank `project` strings as missing before deriving from `project_root`.
- `src/menhir/infrastructure/neo4j_backend/projections.py` and `src/menhir/infrastructure/falkor_backend/queries.py`: Require unscoped (`project=None`) `mark_structure_files_dirty` matches to resolve to a single project before marking files dirty, preventing ambiguous cross-project dirtying.
- `scripts/hooks/menhir_file_event.py`: Inspect the `/api/tool-events` JSON response and log `tool_event_missed_mark` to the local hook log when an accepted event matches no indexed file, while staying quiet on marked events and keeping fail-open exit 0 behavior.
- `tests/test_hook_center_tool_events.py`: Add unit and online regression tests for response fallback disclosure, blank project normalization, unscoped single-project guarding on Neo4j and FalkorDB, and hook missed-mark logging.
