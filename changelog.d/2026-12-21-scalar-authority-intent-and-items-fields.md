## 2026-12-21 - Harden scalar authority intent check and enrich occurrence timing in scalar drill-down (#1375)

- `src/menhir/domain/scalar_view_authority.py`: Guard `query.intent` formatting in `decide_view_authority` so `None` or non-`QueryIntent` values return `ADVISORY` instead of raising `AttributeError` (`S3.6.1 F10`).
- `src/menhir/services/occurrence_event_time.py`, `src/menhir/services/recall_policies.py`, `src/menhir/services/scalar_view_items.py`, `src/menhir/api/routes_recall.py`: Extract shared `contributor_occurrence_timing` helper and derive `event_at` / `source_sentence` (and `event_basis` / `mentioned_at` on the contributors endpoint) from realistic repository rows (`turn_text` + `time_basis`) before stripping `turn_text` (`S3.6.3 F05`).
- `tests/test_scalar_view_authority.py`: Add regression tests covering non-`QueryIntent` / `None` intents and realistic repository rows for both `fetch_scalar_view_items` and `GET /api/scalar-authority/{view_uuid}/contributors`.
