## 2026-12-22 - Exclude retired/erased/view/structural nodes from promote_memory and conflict-status writes (#1581 Group 2)

- `src/menhir/infrastructure/memory_queries_retention.py`: Exclude retired, erasure-marked, derived-view, and structural nodes in `promote_memory` (`S4.1.2 F01`).
- `src/menhir/infrastructure/consolidation_queries_conflict_status.py`: Exclude retired and erasure-marked members in conflict-status writes (`S4.2.2 F01`) and scope `remaining_uuids` in `remove_conflict_member` to the caller's tenant (`S4.2.2 F02`).
- Neo4j and FalkorDB conflict writes: Retired and erased members no longer block removing a false positive or ageing out a settled group; members of other namespaces and protected members still do.
- `tests/test_promote_memory.py`: Add unit regression tests for the new Cypher guards.
