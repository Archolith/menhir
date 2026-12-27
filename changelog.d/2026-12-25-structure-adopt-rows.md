## 2026-12-25 - structure rows adopted when a name gets a new identity (#915, #907)

- `src/menhir/infrastructure/structure_queries_adopt.py`, `src/menhir/infrastructure/structure_queries_index.py`: after a project gets a new identity under the same name, a publish adopts the old rows instead of leaving them as a second copy, and memory links on the removed duplicate rows move to the surviving ones (#915, #907). Scanned rows that the project still holds under another name move to the published name; ingested documents stay where they were filed.
