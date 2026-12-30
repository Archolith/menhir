## 2026-12-28 - Keep ambiguous CI checkouts from hiding failed audit tests

- `scripts/section_audit/verification.py` stops the search when an exact outcome lacks a unique preceding checkout and preserves failures across repeated outcomes.
- `tests/section_audit/test_verification.py` checks attribution, duplicate outcomes and a newer failure followed by an older pass.
