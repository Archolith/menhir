# Section audit: section 3 recheck after #2020

Reviewed at `555b7f86fb583bb22db733d7d288ef93aa9705d3` on 2026-12-31. 8 units.

#2020 changes which memories count as similar when Menhir decides whether to keep or compress one: gone, retired and replaced memories no longer count (#2019). Entity search and recall results did not change. The S3.1.1 invariant about the count (I6) now states the new rule.

Result: S3.1.1 F01 and S3.1.4 F03 are fixed. F01 was filed as P3 and raised to P2 as #2019. One new P3, S3.1.1 F10: a memory with many look-alikes that are no longer in use can stay undecided. The recheck found no new P1 or P2.

The other six units are stale only because files in their evidence changed. Their invariants and open findings were compared with the diff and still hold.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.1 Entity hybrid search (BM25 + cosine) | `305e2d92-47be-4a39-a365-8f4ca71242b2` | `dee2ed7f-2983-4200-ad62-c04a04fb9c92` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `graphiti_client_search.py`, `lifecycle_consolidation.py`, `lifecycle_decay.py` | 67 passed | F01 (#2020) | F02, F03, F04, F05, F06, F07, F08, F09, F10 |
| S3.1.2 Facet candidate lane and rank fusion (opt-in shadow slice) | `4f199825-a123-4aac-9f1a-cbfc1a93d498` | `f7f47998-5b69-4763-9de8-5613149e0437` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `facet_candidate_source.py`, `facets.py` | 59 passed | none | F01, F02, F03, F04, F05, F06, F07, F08, F09 |
| S3.1.4 Source-memory episode lane and recall_memories compact bounding | `98559261-30d5-45dd-8bea-a52c0e61f221` | `a646942b-ea2e-42ce-84fb-877f57194e74` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `recall_memories.py` | 137 passed, 28 skipped | F03 (#2020) | F05, F01, F02, F04 |
| S3.1.5 Still-processing note, observation dedup and node admission | `3414eaf7-e9da-4d24-99e9-d04df75fec5d` | `6c8ded51-707c-4425-befa-ae39d3506b16` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `recall_memories.py` | 135 passed, 32 skipped | none | none |
| S3.1.6 Keyword search and ranking | `2446c733-59f8-45d5-a1b8-5f3327496381` | `9c688843-02d9-4e51-ae16-25159117eb5c` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `graphiti_client_search.py` | 190 passed, 13 skipped | none | F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13, F14 |
| S3.3.1 Oracle contract and bounded executor | `da93f046-dc8d-46d6-be76-56a2d0979caa` | `d97e57b1-04fb-4df6-9978-f856116e6689` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `facets.py` | 42 passed | none | F01, F02, F03, F04, F05, F06, F07, F08, F09 |
| S3.5.12 Entity profiles | `a87779c6-bd41-48e8-b78e-cfce7d3658ee` | `e6ef491e-37b7-47c6-82e2-645adf528af4` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `live_visibility_cypher.py`, `recall_memories.py` | 520 passed, 46 skipped | none | F03, F04, F05, F06, F07, F08, F09, F10 |
| S3.6.1 Current scalar authority | `a4c0b6d7-cbe5-4900-b105-3b0bc7a9103b` | `f1e78ef0-bd3e-4fae-8597-173f8084791a` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `test_falkor_operation_matrix_parity.py` | 171 passed, 88 skipped | none | F14, F15, F20, F21 |
