## 2026-12-26 - Choose the folders of a large project whose functions are kept (#1487)

- `ingest_project(path=..., function_folders=["kernel", "mm"])` keeps the functions and calls of those folders, whatever their number. The limit of 100,000 functions does not apply to them. Every file, import and test link of the project is still indexed.
- Menhir remembers the choice for later scans, also those of the watcher. `["."]` means every folder, and `[]` goes back to the default. A folder that does not exist is refused.
- `query_structure` says which folders have functions when it cannot list callers from the others.
- A project without a choice works as before. A remote client's upload is not affected.
- A connected agent sees the new argument after it reconnects.
