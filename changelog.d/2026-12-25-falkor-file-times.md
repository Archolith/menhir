## 2026-12-25 - FalkorDB rescans with ordinary file times

- `src/menhir/infrastructure/falkor.py`: FalkorDB replies with floats cut to 15 significant digits, so a stored file time with microseconds never matched itself and every rescan of such a project was refused with `StaleStructureScan`. The project publication now reads file times as whole numbers, which come back exact.
