## 2026-12-22 - Preserve context warden fields, allow recent_limit=0 on bootstrap/context, and strip recall_history namespace (#1372)

- `src/menhir/api/routes_support_context.py`, `src/menhir/api/routes_bootstrap.py`: Add `warden_status` and `warden_notice` to `ContextResponse` (with `response_model_exclude_none=True`) and forward them from `POST /context` (`S3.5.2 F04`); allow `recent_limit=0` on `BootstrapContextRequest` and skip `fetch_recent_memories` when zero (`S3.5.2 F10`).
- `src/menhir/mcp/tools/recall/recall_history.py`: Strip whitespace-only `namespace` values before passing them to `backend.recall_history`, `namespace_note`, and `log_context` (`S3.5.3 F05`).
- `tests/test_api_routes.py`, `tests/test_recall_history.py`: Add regression tests for all three fixes.
