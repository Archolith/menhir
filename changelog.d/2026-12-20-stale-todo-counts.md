## 2026-12-20 - Stale TODO closure counts (#1227)

- Fixed `close_stale_todos` on Neo4j and FalkorDBLite so a TODO with multiple open reminders counts as one closure. All its open reminders still complete.
