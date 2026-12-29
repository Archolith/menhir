## 2026-12-29 - Keep symbol cleanup within its project

- `structure_queries_retire.py`, `structure_queries_writes.py` and `structure_queries_folders.py` check symbol ownership when removing files or replacing definitions.
- `structure_queries_index.py` checks ownership before counting linked functions. `structure_queries_adopt.py` protects other projects during duplicate cleanup.
- The CF99 and adoption tests exercise links to foreign symbols. The observation parity tests cover identical local and remote paths, name conflicts, forks, rescans, file removal and unhosting.
