## 2026-12-26 - Bound recall queries before retrieval (#1282)

- `domain/recall.py` defines an 8,000-character query limit.
- `api/routes_support_recall.py` rejects oversized queries with HTTP 422 on `POST /api/recall`.
- `services/recall_service.py` enforces the same limit before running the retrieval pipeline for direct callers.
- `tests/test_api_routes.py` checks ASCII and Unicode boundaries and verifies that rejected queries never reach retrieval.
