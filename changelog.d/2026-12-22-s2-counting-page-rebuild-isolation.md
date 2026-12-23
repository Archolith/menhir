## 2026-12-22 - One failed rebuild no longer stops a consolidation page (#1580)

- `src/menhir/services/counting_consolidation_rebuild.py`: an error while rebuilding one subject's Views is now logged and that subject is left for the repair pass, like a rebuild that reports itself incomplete. Before, the error stopped the page before its cursor advanced, so every later pass read the same turns and paid for the same model calls again (`S2.2.5 F09`).
