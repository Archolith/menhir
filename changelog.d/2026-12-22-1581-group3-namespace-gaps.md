## 2026-12-22 - Close namespace gaps in provenance joins, artifact relationships, and Falkor todo CREATED_FROM (#1581 Group 3)

- `src/menhir/core/backend_protocol_ops.py`: Add optional `namespace` parameter to `OperationsBackend.fetch_node_receipts` (`S4.1.5 F03`).
- `src/menhir/infrastructure/memory_queries_provenance.py`: Apply `tenant_scope_cypher` to `epi`, `receipt`, and `TurnEvidence` joins in `_fetch_result_provenance_impl` (both Neo4j and native branches) (`S4.1.6 F01`).
- `src/menhir/infrastructure/base/work_artifact_base_relationships.py`, `src/menhir/infrastructure/memory_graph_adapter_work_artifacts.py`, `src/menhir/core/backend_protocol_todos.py`, `src/menhir/core/backend_runtime_admin_ops.py`, `src/menhir/mcp/tools/ops/get_artifact_relationships.py`: Thread optional `namespace` into `get_artifact_relationships` / `artifact_relationships` and scope all four relationship queries (`S4.3.2 F11`).
- `src/menhir/infrastructure/falkor_backend/todos_and_artifacts_todo_create.py`: Add `tenant_scope_cypher("ep")` predicate to the Falkor `CREATED_FROM` episode match (`S4.3.5 F14`).
