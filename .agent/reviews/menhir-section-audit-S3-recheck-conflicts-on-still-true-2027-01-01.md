# Section audit: rechecks after "is this still true?" questions show open conflicts

Reviewed at `ae742b59113884484826e0a5cd646385c7a89a35` on 2027-01-01. 13 units.

Result: S3.4.3 F11 is closed. A question the keyword check reads as "is this still true?" now labels memories in an open conflict instead of refusing them, as the user decided on 2027-01-01. Plain questions still refuse them, and questions about the past already labelled them. Rows refused for another reason stay refused, and scores and order do not change.

S3.4.3 F17 (no test for a conflict under that kind of question) is closed by `tests/test_conflicts_on_still_true_questions.py`.

The context builder used to merge two labelled conflict memories that read almost alike, which would have dropped one side. It now merges them only when their text is identical (S3.5.10 I4).

Accepted limits: a question that uses "still" in passing also shows open conflicts, always labelled. A replaced memory in an open conflict has `historical` as its `warden_label` and both in `warden_labels`.

One gap that was there before the change is recorded as P3 finding S3.4.3 F21.

S3.4.1 I5 and I7, S3.4.3 I3 and S3.5.10 I4 now describe the new behaviour, and those three units run the new test file.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.4 Source-memory episode lane and recall_memories compact bounding | `17c949cc-2066-4e19-af93-7bd76a010956` | `269a8c66-10b5-453a-a41c-0d72cfef3ccb` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `context_builder.py` | 137 passed, 28 skipped | none | F05, F01, F02, F04 |
| S3.3.1 Oracle contract and bounded executor | `f7335097-49e2-438f-80b8-0f69873ba20c` | `8e57e102-41ec-4091-80de-03c3213556d1` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `warden.py`, `assertion_pipeline.py` | 42 passed | none | F01, F02, F03, F04, F05, F06, F07, F08, F09 |
| S3.3.2 Per-candidate oracle set | `bfeb8e43-014a-428c-a29e-6d42e4e21570` | `8984f274-fd83-4195-b562-6376b17d8cd4` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `warden.py`, `assertion_pipeline.py` | 153 passed | none | F01, F02, F03, F04, F05, F06 |
| S3.3.4 Task intent, content role and affinity | `ff4a2edf-03b1-44a1-9af9-5c38bc1e2b25` | `d66ecb75-5ee4-4a34-9b1f-3077b475c0a3` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `warden.py`, `assertion_pipeline.py` | 111 passed | none | F02, F03, F04, F05, F06 |
| S3.3.5 Log-space oracle combiner | `f49ad814-a966-4301-9b09-616b73e7947c` | `3a37ae35-c5be-4d35-b572-ac4596fb1607` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `warden.py`, `assertion_pipeline.py` | 69 passed | none | F01, F02, F03, F04, F05, F06, F07 |
| S3.3.6 Recall oracle frontier | `4c681258-b597-4161-86f8-b7d6f293b307` | `1d8929d2-0436-4396-80f8-fd165f43c68f` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `assertion_pipeline.py` | 263 passed, 8 skipped | none | F01, F02, F03 |
| S3.3.7 Evidence-kind mapping | `51245955-6115-43ed-9e33-00e99205ba7b` | `7ae3b8e0-7e3f-495d-88ff-fea01cf165ea` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `warden.py` | 95 passed | none | F01, F02, F03, F04 |
| S3.4.1 Warden verdict model and chain | `5f680323-86a3-4352-be91-36ad54ba11e5` | `89a01a26-d42c-4556-af51-b727e31bf0f8` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `warden.py`, `assertion_pipeline.py`, `test_conflicts_on_still_true_questions.py` | 146 passed | none | F04, F11, F12, F13, F14, F15 |
| S3.4.2 Memory scope identity and conflict check | `d6a42b54-c1a1-4490-b9df-805ed531000b` | `d6200928-24b4-4674-ab0a-c5f6f0645e87` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `warden.py`, `assertion_pipeline.py` | 107 passed | none | F07, F08 |
| S3.4.3 Assertion pipeline | `727c0abc-69bd-4703-8a31-499aa530dd91` | `53da668f-7543-4d4b-8b31-06800c039137` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `warden.py`, `assertion_pipeline.py`, `test_conflicts_on_still_true_questions.py` | 186 passed | F11 (#2043), F17 (#2043) | F13, F14, F15, F16, F19, F20, F21 |
| S3.5.10 Token-budgeted context packing | `69f295b3-7034-4ad3-9676-46063a91df70` | `e0cfef62-ee3f-410d-a958-4ed3756ffd50` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `context_builder.py`, `test_conflicts_on_still_true_questions.py` | 172 passed | none | F01, F14, F15, F16, F17, F18, F19, F20 |
| S3.5.12 Entity profiles | `a0f756e0-63da-4031-9b5d-8725bf3209c7` | `d98b9672-7f15-469f-a9e1-cfe8f67f928c` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `context_builder.py` | 520 passed, 46 skipped | none | F03, F04, F05, F06, F07, F08, F09, F10 |
| S3.6.2 Authority lane gating and freshness demotion | `8dca0943-061b-4bea-86f6-80ee1b85ab6a` | `eb8bbae8-cce0-425f-adfe-6d8f7661c5da` ([detail](menhir-section-audit-S3-recheck-show-all-warden-labels-2027-01-01.md)) | `context_builder.py` | 258 passed, 1 skipped | none | F15, F16 |
