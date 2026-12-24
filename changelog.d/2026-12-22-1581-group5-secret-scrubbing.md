## 2026-12-22 - Scrub candidate source/type/evidence_strength and todo source before persistence (#1581 Group 5)

- `src/menhir/infrastructure/candidate_repository.py`: Scrub `source`, `type`, `candidate_type`, `kind`, and `evidence_strength` in `normalize_candidate_inputs` and persist `normalized.source` in `add_candidate` (`S4.1.1 F02`).
- `src/menhir/infrastructure/todo_repository_create.py`, `src/menhir/infrastructure/falkor_backend/todos_and_artifacts_todo_create.py`: Scrub `source` before persisting `:Todo` nodes on both Neo4j and Falkor backends (`S4.3.5 F09`).
- `tests/test_candidate_service.py`: Add unit regression tests verifying secret scrubbing for both paths.
