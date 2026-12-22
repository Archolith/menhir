## 2026-12-22 - Preserve context warden fields, allow recent_limit=0 on bootstrap/context, and strip recall_history namespace (#1372)

- `src/menhir/api/routes_support_context.py`, `src/menhir/api/routes_bootstrap.py`: Add `warden_status` and `warden_notice` to `ContextResponse` (with `response_model_exclude_none=True`) and forward them from `POST /context` (`S3.5.2 F04`); allow `recent_limit=0` on `BootstrapContextRequest` and skip `fetch_recent_memories` when zero (`S3.5.2 F10`).
- `src/menhir/mcp/tools/recall/recall_history.py`: Strip whitespace-only `namespace` values before passing them to `backend.recall_history`, `namespace_note`, and `log_context` (`S3.5.3 F05`).
- `src/menhir/services/context_builder.py`: Add `warden_status` (only when `include_warden_status` is set) and `warden_notice` to `ContextResult`, so the real backend returns the fields `POST /context` forwards (`S3.5.2 F04`). `src/menhir/core/backend_runtime_data_ops_recall.py` omits them from the `build_context` payload when unset.
- `tests/test_api_routes.py`, `tests/test_recall_history.py`: Add regression tests for all three fixes.
- `tests/test_context_builder.py`, `tests/test_backend_roundtrip.py`: Cover the warden fields on the real builder and the real `POST /api/context` path, and that MCP `build_context` text does not change.
