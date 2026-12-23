## 2026-12-22 - Harden conflict list/resolve preview, suppression warnings, and Falkor action validation (#1581 Group 1)

- `src/menhir/mcp/tools/conflict/list_conflicts.py`: Order conflict group members oldest-first when `created_at` timestamps are present and generate `PROMOTED`-safe `suggested_resolution` payloads (`S4.2.3 F02`).
- `src/menhir/mcp/tools/conflict/resolve_conflict.py`: Predict `PROMOTED` removal / empty-removal refusals and accurate `group_clear_count` in dry-run previews (`S4.2.3 F03`), log suppression write failures at `WARNING` and report `suppression_failures` (`S4.2.3 F04`), look the group up directly by `group_id` and skip the post-resolve lookup when all members resolved (`S4.2.3 F06`).
- `src/menhir/infrastructure/falkor_backend/_consolidation_cypher_resolve.py`: Validate `action` against `{"keep_both", "replace", "discard_new"}` in `resolve_conflict_group_falkor` (`S4.2.4 F01`).
- `tests/test_conflict_tools.py`, `tests/test_conflict_resolve_tx.py`: Add unit regression tests for `S4.2.3 F08` and `S4.2.4 F06`.
