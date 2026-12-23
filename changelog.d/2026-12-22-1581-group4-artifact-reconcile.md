## 2026-12-22 - Guard reconcile _apply_one failures, conflict_limit/contradictions truncation, and Falkor constraint errors (#1581 Group 4)

- `src/menhir/services/artifact_reconciliation_service.py`: Catch per-action exceptions around `_apply_one` so a single write failure records a skipped outcome (blocking cursor advance) instead of crashing the apply loop (`S4.3.4 F05`).
- `src/menhir/infrastructure/memory_graph_adapter_work_artifacts.py`, `src/menhir/mcp/tools/ops/audit_artifact_corpus.py`: Guard `int(conflict_limit)` against invalid/bool inputs and report `contradictions_truncated` in both the adapter payload and audit tool output (`S4.3.4 F15`).
- `src/menhir/infrastructure/base/work_artifact_base.py`, `src/menhir/infrastructure/base/work_artifact_base_register.py`, `src/menhir/infrastructure/falkor_backend/todos_and_artifacts_work.py`: Add `_is_constraint_error` hook and implement it on `FalkorWorkArtifactRepository` for Falkor `ResponseError` uniqueness violations (`S4.3.2 F06`).
- `tests/test_artifact_reconciliation_entrypoints.py`: Add unit regression tests for all three fixes.
