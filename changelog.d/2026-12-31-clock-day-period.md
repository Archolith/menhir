## 2026-12-31 - Preserve the day period of quoted clock times

- `typed_scalar_rules_proposal.py` recognizes morning, afternoon, evening and night following a clock.
- `typed_scalar_rules_parse.py` passes the proposed clock as a tie-breaker for an ambiguous half-day.
- `test_typed_scalar_perception.py` covers explicit day periods and conflicting clock values.
