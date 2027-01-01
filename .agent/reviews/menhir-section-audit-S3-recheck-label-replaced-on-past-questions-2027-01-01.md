# Section audit: rechecks after replaced memories got a label on past questions

Reviewed at `40f69d69faba1b81debcbdf3143f1827f8eaf999` on 2027-01-01. 10 units.

Result: S3.4.3 F12 (a question about the past without a date returns replaced memories with no label) is closed. After the guards run, `AssertionPipeline.run` labels a replaced memory `historical` on such a question. A conflict label already on the row stays, refused rows stay refused, and the score factor does not change.

Only `assertion_pipeline.py` changed in the source. Rows past their own end date are left to recall, which labels them and clears their authority. Questions with an exact date are unchanged.

The fix's review found two gaps that were there before the change. Both are recorded as new P3 findings on S3.4.3: F18 (questions with an exact date) and F19 (a memory with a future expiry date).

S3.4.3 I7 now describes the new step, and its test list includes the new test file. The other units are rechecked because they rely on `assertion_pipeline.py` or on the edited test; none of their invariants or open findings depends on the label. S3.4.1 F02 (one label hides another) stays open.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.2.2 Pinned cross-encoder rerank | `f63bfaa6-f144-42e8-ab52-ae6d05b67add` | `7a00e4ec-ee69-4203-8a4d-04e34a5632b3` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `test_oracle_live_inputs_579_566.py` | 197 passed, 2 skipped | none | F01, F02, F03, F04, F05, F07 |
| S3.3.1 Oracle contract and bounded executor | `e067500c-771f-41cd-846d-b2485dff52b8` | `4126d279-8e1a-45b5-855c-b429fc290695` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `assertion_pipeline.py`, `test_oracle_live_inputs_579_566.py` | 42 passed | none | F01, F02, F03, F04, F05, F06, F07, F08, F09 |
| S3.3.2 Per-candidate oracle set | `1af07aa0-59ca-4dd9-ac83-0d4375b7ca81` | `cd4d528c-36b7-4064-8e4d-b597f8aeb03e` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `assertion_pipeline.py`, `test_oracle_live_inputs_579_566.py` | 153 passed | none | F01, F02, F03, F04, F05, F06 |
| S3.3.3 Bitemporal fact producer | `d6c6f136-43be-4a17-85d9-c1d89b9277a5` | `938772d0-f26f-495d-911c-42d8f72e83a9` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `test_oracle_live_inputs_579_566.py` | 103 passed, 12 skipped | none | F02, F03, F04, F05, F06, F07, F08, F10 |
| S3.3.4 Task intent, content role and affinity | `0ab00308-04bb-4b1b-a3b4-4f5d9bd8971c` | `3a3b5333-c457-4b21-93cb-53c4143a0017` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `assertion_pipeline.py`, `test_oracle_live_inputs_579_566.py` | 111 passed | none | F02, F03, F04, F05, F06 |
| S3.3.5 Log-space oracle combiner | `e7144172-aa1f-40f6-bf47-379b86ed6070` | `110dbe9d-0e0f-449d-bbd3-8631bc8d4375` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `assertion_pipeline.py` | 69 passed | none | F01, F02, F03, F04, F05, F06, F07 |
| S3.3.6 Recall oracle frontier | `1d9201f4-58a5-4f6d-b953-40ec316689ef` | `bf295eeb-6a36-4389-8767-d8b94d730035` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `assertion_pipeline.py` | 240 passed, 8 skipped | none | F01, F02, F03 |
| S3.4.1 Warden verdict model and chain | `3123f716-8f72-483d-8cdd-ca8ae0aa9a17` | `cb26d717-a7d7-461d-8e66-875943368868` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `assertion_pipeline.py` | 110 passed | none | F02, F04, F11, F12, F13, F14, F15 |
| S3.4.2 Memory scope identity and conflict check | `70101be5-73ac-493c-bfa0-4e90bcd440db` | `b5f98219-d877-491c-adaf-533ca6b5967f` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `assertion_pipeline.py` | 107 passed | none | F07, F08 |
| S3.4.3 Assertion pipeline | `b0a88d22-161f-40d0-a478-462689f86a21` | `b234cd27-6071-4ee2-8d5c-eed614e24b0a` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `assertion_pipeline.py`, `test_replaced_label_on_past_questions.py` | 150 passed | F12 (#2038) | F11, F13, F14, F15, F16, F17, F18, F19 |
