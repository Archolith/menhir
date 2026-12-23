## 2026-12-22 - Refuse bad namespaces and bad occurred_at at POST /api/memory, and trim 422 reply entries (#1583)

- `src/menhir/api/routes_ingest.py`: Resolve the namespace once in `ingest_memory`, refuse a namespace that cannot become a graphiti group_id with a 400 before `queue_episode` (the same resolved value is forwarded to the queue), and refuse a non-blank `occurred_at` that is not ISO-8601 with a 400 while still forwarding the original string unchanged. The `/api/turn-evidence` route is untouched so capture hooks sending raw folder names keep working.
- `src/menhir/services/ingest_models.py`: Extract a strict `parse_occurred_at(value: str) -> datetime` doing the `fromisoformat` plus UTC-if-naive step; `_parse_occurred_at` keeps its existing behaviour (None for empty, warning plus None for a bad value) by calling it.
- `src/menhir/api/server_support.py`: 422 reply entries now carry only `type`, `loc`, and `msg`.
- `tests/test_api_routes.py`: Add ingest tests for bad namespaces in the body and in the `x-menhir-namespace` header, padded namespaces with a "Did you mean" suggestion, good/`default`/absent namespaces forwarded unchanged, unparseable `occurred_at` refused, ISO-8601 and blank `occurred_at` accepted, and a dotted capture namespace still accepted on `/api/turn-evidence`.
- `tests/test_validation_error_reply.py`: New tests covering the trimmed 422 reply entries.
