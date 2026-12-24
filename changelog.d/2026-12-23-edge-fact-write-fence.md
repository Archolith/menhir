## 2026-12-23 - An erase is no longer undone by a relationship fact written at the same time (ADR 0028 step 3)

- `src/menhir/infrastructure/base/graph_writes.py`: After extracting a memory, Menhir writes the text of its relationship facts once more. That write now checks, in the same step, that no erase has run or is running in the namespace since the text was read. If one has, nothing is written and the memory is processed again. Before, the write could put erased text back.
- A fact that is waiting for its text to be rebuilt after an erase is left alone.
- The write now finds its facts through the relationship index instead of scanning every relationship.
