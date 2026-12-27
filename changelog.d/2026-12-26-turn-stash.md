## 2026-12-26 - Retire the previous turn before attempting capture (#1779)

- `menhir_turn_evidence_common.py` clears the session's prior association before triage, ignores late responses and omits rejected provenance from failure logs.
- `test_turn_stash.py` covers all three producers, concurrent completion, failed capture, independent sessions and repeated admissions.
