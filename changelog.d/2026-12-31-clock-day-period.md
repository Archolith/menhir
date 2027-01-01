## 2026-12-31 - Preserve the day period of quoted clock times

- `typed_scalar_rules_proposal.py` recognizes morning, afternoon, evening and night next to a clock while preserving bare and zero-padded times.
- `typed_scalar_rules_parse.py` passes the proposed clock as a tie-breaker for ambiguous night hours.
- `test_typed_scalar_perception.py` covers explicit day periods and conflicting clock values.
