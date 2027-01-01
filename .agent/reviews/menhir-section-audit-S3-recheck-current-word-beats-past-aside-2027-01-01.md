# Section audit: rechecks after a question about now keeps its meaning beside a remark about the past

Reviewed at `bab4094f6ca9b6347fab2809b04d20105ec75432` on 2027-01-01. 6 units.

Result: S3.6.1 F14 is closed. F21 is closed too: questions with both a past and a current word are now tested, and the rest of it is recorded as F22. S3.6.1 I6 and I8 describe the new rule, and the unit runs `tests/test_current_word_beats_past_aside.py`.

`classify_temporal_intent` reads such a question as about now only when every clause fits a listed shape: one question for the value now, and plain remarks that hold the past word. A comparison, a second question, or wording that fits no shape leaves it about the past, as before. An as-of date still wins.

The review of #2049 found that the first version treated any clause it did not recognise as a remark, so many questions about the past read as being about now. The rule was turned round before merge, and the review's shapes are test cases.

The only consumer of the changed result is `authority_query_intent`. S3.2.4, S3.3.3, S3.3.4, S3.3.6 and S3.6.2 watch or cite a changed file, and none of their invariants or open findings depends on the rule. The history lane can still run beside a question about now when the separate task-intent classifier (S3.3.4) reads the remark as history. Its rows stay advisory.

S3.6.1 also runs `tests/infrastructure/test_falkor_operation_matrix_parity.py`, which #2046 changed: entity search admission now marks a removed memory. No invariant or open finding in S3.6.1 depends on it. The other units #2046 made stale are not rechecked here, because open PR #2047 changes the same code and carries records for it.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.2.4 Stale count-lead attribute relation | `fbeb8af7-9ba7-40ab-a64d-731f1db6036f` | `f044eb19-af09-4e0f-bb1d-efaacc6b98e5` ([detail](menhir-section-audit-S3-recheck-history-on-past-period-2027-01-01.md)) | `scalar_view_authority.py` | 75 passed | none | F01, F02, F03, F04, F05, F06, F07 |
| S3.3.3 Bitemporal fact producer | `a039c6f5-62f0-4a0b-abbc-8405bfc71df9` | `04003f3a-13de-4ed6-98cf-db72e47d8199` ([detail](menhir-section-audit-S3-recheck-history-on-past-period-2027-01-01.md)) | `scalar_view_authority.py`, `temporal_intent.py` | 103 passed, 12 skipped | none | F02, F03, F04, F05, F06, F07, F08, F10 |
| S3.3.4 Task intent, content role and affinity | `ce08d265-6eba-442d-a34c-679026b6edeb` | `ec57a77f-a58d-4c83-b4ad-f6928aa65c25` ([detail](menhir-section-audit-S3-recheck-history-on-past-period-2027-01-01.md)) | `temporal_intent.py` | 111 passed | none | F02, F03, F04, F05, F06 |
| S3.3.6 Recall oracle frontier | `6957cce5-b255-4c5d-8882-c38c61205214` | `7e1e70e5-7588-410d-96aa-f8e2791f8797` ([detail](menhir-section-audit-S3-recheck-history-on-past-period-2027-01-01.md)) | `temporal_intent.py` | 263 passed, 8 skipped | none | F01, F02, F03 |
| S3.6.1 Current scalar authority | `e84cbd42-bd71-4614-83d8-d7670209b724` | `83299781-e87b-4989-9cb0-af586eaeb64a` ([detail](menhir-section-audit-S3-recheck-history-on-past-period-2027-01-01.md)) | `scalar_view_authority.py`, `temporal_intent.py`, `test_falkor_operation_matrix_parity.py`, `test_current_word_beats_past_aside.py` | 224 passed, 88 skipped | F14 (#2049), F21 (#2049) | F15, F20, F22 |
| S3.6.2 Authority lane gating and freshness demotion | `9e4c2a22-e0c4-49a0-ae36-f68ed3f60af7` | `39f6509a-4e95-4db0-a7ad-45b375b9cfc6` ([detail](menhir-section-audit-S3-recheck-history-on-past-period-2027-01-01.md)) | `scalar_view_authority.py`, `temporal_intent.py` | 285 passed, 1 skipped | none | F15, F16, F18 |
