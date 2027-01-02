# Section audit: section 3 recheck after the candidate approval fixes

Reviewed at `922462154859bb85a57efcd90bf8e6edd56ab6bd` on 2027-01-01. 12 units.

An approved suggestion now rebuilds the value history as well as the current value, and its quote gets the vector recall needs to find it. The change is in candidate approval, which section 3 does not own.

Section 3 relies on the changed files only for wiring: two new methods on the graph backend, one new argument where core/bootstrap.py builds the candidate service, and one test fake. No recall code changed.

Result: every invariant still holds as written. No finding is closed and none is new.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.1 Entity hybrid search (BM25 + cosine) | `be3c38ac-ae88-4e71-aef6-0a5ed10fb919` | `e48689ce-23b5-4047-ab9a-3a0e01b067ab` ([detail](menhir-section-audit-S3-S4-recheck-erase-leftovers-2027-01-01.md)) | `bootstrap.py` | 67 passed | none | F02, F03, F05, F06, F07, F08, F09, F10 |
| S3.1.2 Facet candidate lane and rank fusion (opt-in shadow slice) | `5ca8f3d3-8ff4-4ffe-8c0b-621d133c5fb4` | `d855d166-5566-4f80-98c3-d37815fe43f9` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `backend_reads.py`, `graph_backend.py` | 59 passed | none | F01, F02, F03, F04, F05, F06, F07, F08, F09 |
| S3.1.4 Source-memory episode lane and recall_memories compact bounding | `7b0b12df-5f28-47cb-a42b-272e2d878d68` | `e988311d-c394-4521-99d9-9e9489784d08` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `graph_backend.py` | 137 passed, 28 skipped | none | F05, F01, F02, F04 |
| S3.2.2 Pinned cross-encoder rerank | `ac0ba6ad-147f-4c97-9a72-ae7c202e8081` | `9d9380e6-ba20-45a2-a123-9c7f64d328bc` ([detail](menhir-section-audit-S3-S4-recheck-erase-leftovers-2027-01-01.md)) | `bootstrap.py` | 197 passed, 2 skipped | none | F01, F02, F03, F04, F05, F07 |
| S3.5.4 recall_timeline | `18ab3228-bb6c-468e-8af0-ec63ff02add8` | `3a3b5fe1-73a9-45a2-b1c3-8f11473fcaf9` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `graph_backend.py` | 116 passed, 9 skipped | none | F09, F13, F14, F15, F16, F17, F18 |
| S3.5.5 RecallService facade | `3c95f336-3378-4f9d-be6b-36ca00195d71` | `299fbdeb-eb2c-4016-aef2-9eab58603383` ([detail](menhir-section-audit-S3-S4-recheck-erase-leftovers-2027-01-01.md)) | `bootstrap.py` | 140 passed, 2 skipped | none | F03, F10, F11, F12, F13, F14, F15 |
| S3.5.6 Beacon evidence | `fa9dd17a-02ae-45b9-8691-7d4dfda38b8b` | `fbc0101a-7a9d-4e6f-8e02-8462ffc7d2d0` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `backend_reads.py` | 121 passed, 3 skipped | none | F03, F11, F12, F13, F14, F15, F16, F17 |
| S3.5.8 Beacon generation and CLI | `9c94aa6e-ec8f-484d-8fba-0eb22ba9b36d` | `2c94f4c3-08cf-4d1e-894a-48f08e534327` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `graph_backend.py` | 34 passed, 14 skipped | none | F09, F10, F11, F12, F13, F14, F15, F16 |
| S3.5.10 Token-budgeted context packing | `ee115534-6f6b-4403-9870-0ecb75a17d63` | `9bf8464e-2bcb-44fd-ba28-41601b2411f0` ([detail](menhir-section-audit-S3-S4-recheck-erase-leftovers-2027-01-01.md)) | `bootstrap.py` | 199 passed | none | F01, F14, F15, F16, F17, F18, F19, F20 |
| S3.5.11 Ranked-recall coordinator and policies | `612279ca-936d-4944-80fd-a79bd120da98` | `94e3263c-492e-469e-8621-af8136afe517` ([detail](menhir-section-audit-S3-S4-recheck-erase-leftovers-2027-01-01.md)) | `bootstrap.py`, `test_erase_in_progress_interleaving.py` | 161 passed, 158 skipped | none | F02, F04, F05, F07, F08, F09, F10 |
| S3.6.1 Current scalar authority | `385247d5-5bc5-4fa5-80e0-aec2e7db7e12` | `69c4d118-e8f7-4bfe-a047-ff85eab5c28b` ([detail](menhir-section-audit-S3-S4-recheck-erase-leftovers-2027-01-01.md)) | `bootstrap.py` | 323 passed, 88 skipped | none | F15, F20, F22 |
| S3.6.2 Authority lane gating and freshness demotion | `0bf82e9b-84e2-4fcb-ad29-4a20d4348945` | `de2df9ef-65ea-4b72-87c5-9bd820c6bd7e` ([detail](menhir-section-audit-S3-S4-recheck-erase-leftovers-2027-01-01.md)) | `bootstrap.py` | 384 passed, 1 skipped | none | F15, F16, F18 |
