## 2026-12-22 - Keep recall write-backs inside the recall's namespace (#1369)

- `src/menhir/infrastructure/memory_queries_retention.py`, `src/menhir/infrastructure/consolidation_queries_maintenance.py` and `src/menhir/infrastructure/falkor_backend/_consolidation_cypher_decay.py`: A recall scoped to a namespace no longer changes `last_accessed`, `weight` or `last_traversed` outside it, even when handed a foreign uuid (`S3.2.3 F06`). Edges follow the rule the adjacency read uses, so legacy unstamped edges inside one silo are still reinforced. A recall with no namespace behaves as before.
- `src/menhir/services/recall_support_frontier.py`: A frontier step that fails leaves the ranking explanation empty, not half filled (`S3.2.1 F08`).
- `src/menhir/domain/retrieval_trace_models.py`: Record that a published trace is a detached copy whose inner containers stay ordinary lists and dicts (`S3.2.1 F07`).
- `tests/infrastructure/test_recall_write_scope.py` and `tests/test_s3_c10_frontier.py`: Add write-scope and failed-frontier tests.
