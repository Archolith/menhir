## 2026-12-28 - Keep safe guidance for capture failures

- `src/menhir/cli/turn_capture.py` reports fixed guidance for relative environment paths and erasure refusals without printing arbitrary driver messages.
- `tests/test_graph_store_release_owners.py` checks release and redaction together.
- `tests/test_withheld_export.py` checks that existing export destinations are refused before graph reads and their contents stay intact.
