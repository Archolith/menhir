## 2026-12-30 - Record and list unwired code in the section audit

- `scripts/section_audit/evidence.py` accepts an optional `unwired_code` field on A01 records, validates it (including that each symbol exists in the reviewed file), and `compute_coverage` reports it.
- `scripts/section_audit/unwired.py` and `scripts/section_audit/__main__.py` add `unwired`, a list of candidate unused symbols for review. It is advisory and never fails a check.
- `scripts/section_audit/report.py` adds an `Unwired code` table to the markdown report.
- `tests/section_audit/test_evidence.py`, `tests/section_audit/test_unwired.py` and `tests/section_audit/test_report.py` cover the new behaviour.
- `.agent/audit/README.md` explains how to record unwired code.
