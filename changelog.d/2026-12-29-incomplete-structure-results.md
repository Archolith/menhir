## 2026-12-29 - Warn when matching results come from an incomplete index

- `query_structure.py` now warns even when it finds matches during a first scan, an interrupted rescan, or a scan limited by the file cap.
- `test_query_structure_tool.py` covers matching files and imports, missing paths and complete indexes.
