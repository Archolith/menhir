## 2026-12-22 - Remove dead code around recall (#1286)

- `src/menhir/services/recall_pipeline_run.py`: Label stale anchors through `label_stale_anchors` instead of an inline copy; `stale_anchor_info` is unchanged.
- `src/menhir/services/recall_service.py`, `recall_pipeline_run.py`, `recall_support_adjacency.py`: Remove the `context_node_ids` parameter, which no production caller set.
- `src/menhir/infrastructure/memory_queries_provenance.py`, `memory_graph_adapter_memory_queries.py`: Remove the `context_uuids` parameter of `fetch_adjacency_pairs`; the query returns the same rows for candidate-only calls.
- `src/menhir/services/cross_encoder_rerank.py`, `src/menhir/domain/retrieval_tuning.py`, `src/menhir/domain/recall.py`: Correct plan references and a comment.
- `.agent/audit/units/S3.2.3.json`, `S5.3.3.json`: Update invariants to match.
