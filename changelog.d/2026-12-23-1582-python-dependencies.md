## 2026-12-23 - Project scans list every Python dependency (#1582)

- `src/menhir/infrastructure/project_scanner_dependencies.py`: a dependency with extras, such as `"uvicorn[standard]"`, ended a multi-line `dependencies` list, so everything after it was missing from the scan. Single-quoted entries were missed too. The `[project]` list is now read with a TOML parser. An unchanged project picks this up the next time one of its files changes or it is re-ingested with `force`.
