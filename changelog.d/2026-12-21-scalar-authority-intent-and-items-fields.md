## 2026-12-21 - Harden scalar authority intent check and preserve occurrence fields in scalar view items (#1375)

- `src/menhir/domain/scalar_view_authority.py`: Guard `query.intent` formatting in `decide_view_authority` so `None` or non-`QueryIntent` values return `ADVISORY` instead of raising `AttributeError` (`S3.6.1 F10`).
- `src/menhir/services/scalar_view_items.py`: Preserve `event_at` and `source_sentence` on contributor items when present (`S3.6.3 F05`).
- `tests/test_scalar_view_authority.py`: Add regression tests for both fixes.
