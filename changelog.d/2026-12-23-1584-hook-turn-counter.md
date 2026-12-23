## 2026-12-23 - The recall hook recovers from a damaged turn counter (#1584)

- `src/menhir/cli/output.py`: Two sessions writing the turn counter at once could leave it unreadable, and nothing repaired it, so `menhir hook run` stopped recalling for every session. The file is now replaced in one step, and a damaged file skips one turn and is reset (`S6.3.3 F05`).
