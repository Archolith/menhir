## 2026-12-29 - Warn when matching results come from an incomplete index

- `query_structure.py` now warns even when it finds matches during a first scan, an interrupted rescan, or a scan limited by the file cap.
- `test_query_structure_tool.py` covers matching files and imports, missing paths and complete indexes.
- Queries retry when the project changes during a read. File descriptions can no longer suppress the warning.
- Incremental and folder saves remove stale links to another project's functions while preserving those functions and their original links.
- Both capture hooks preserve user text after a self-closing notification tag.
