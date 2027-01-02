# Section audit: rechecks after an erase stops later requests

Reviewed at `891af7b9c` on 2027-01-02.

An erase used to be checked once, before a piece of background work began. A retry, a later call in the same step or a second search could still send the erased text. `src/menhir/infrastructure/send_guard.py` now holds one check that the caller binds and that runs before every attempt. A refusal is raised as `SendRefused`, and each background caller treats the memory as covered by an erase: it writes nothing and leaves the item for a later run.

What that means for the units below:

- **Search (S3.1.1, S3.1.6):** a refused search is raised, not retried as a keyword search and not counted as an unavailable index. This is an exception to S3.1.1 I2, I3 and I6, so that unit gained I7 and the test that pins it. Keyword search itself did not change.
- **Shared erase lookup (S3.1.4, S3.1.5, S3.5.3, S3.5.4):** `erasure_fence_cypher.py` gained an optional argument. The query text is the same for callers that do not pass it, and none of the reads in these units do.
- **Extraction (S3.1.5):** the model call and the source-text embedding run under the check. The still-processing note does not read this code.
- **Retries (S3.3.1, S4.2.5):** `openai_rate_limit.py` runs the bound check before each attempt. The oracle executor and the review inbox use only its timeout helper, which did not change.
- **Conflict review (S3.4.3):** a refused pair stays pending and its call is not counted. The flags the assertion pipeline reads are written as before.
- **Retire judge (S3.6.1):** a refused memory is kept with the reason `erase_in_progress`. Which rows it is given did not change.
- **Merge undo and split (S4.4.2, S4.4.3):** the journal now also refuses a delete whose text an erase may have purged. The kinds these units write were already checked. `embed_entity_name` passes a refusal on, but a split binds no check, so it still sees only "embedding unavailable".
- **Tests only (S3.2.3, S4.4.3, S4.4.4):** two shared test files were adapted to the new arguments. No assertion changed.

No finding is closed here. The units that own most of the changed code were already stale or never reviewed on main, so they are left for their own review.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun on both databases, except the end-to-end files, which run in CI only. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.1 Entity hybrid search (BM25 + cosine) | `fc340289-307b-4d19-9290-a6e47b430de2` | `be3c38ac-ae88-4e71-aef6-0a5ed10fb919` ([detail](menhir-section-audit-S3-recheck-candidate-approval-2027-01-01.md)) | `circuit_breaker.py`, `graphiti_client_search.py`, `correlation_service.py`, `correlation_service_checks.py`, `lifecycle_consolidation.py`, `lifecycle_decay.py`, `test_similar_count_send_guard.py` | 73 passed | none | F02, F03, F05, F06, F07, F08, F09, F10 |
| S3.1.4 Source-memory episode lane and recall_memories compact bounding | `9ec6f8aa-496f-4f9b-af0a-464bc9af81cd` | `7b0b12df-5f28-47cb-a42b-272e2d878d68` ([detail](menhir-section-audit-S3-recheck-candidate-approval-2027-01-01.md)) | `erasure_fence_cypher.py` | 165 passed | none | F01, F02, F04, F05 |
| S3.1.5 Still-processing note, observation dedup and node admission | `e7bc6d58-b9a5-4320-b28a-867a2f3650af` | `1e40e6b3-b2ca-456a-b2f7-c2743cf12d7c` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `erasure_fence_cypher.py`, `enrichment_steps_extraction.py` | 167 passed | none |  |
| S3.1.6 Keyword search and ranking | `843c90f0-29ce-4964-968c-49667efd890f` | `c1801dca-b40f-4457-8021-321152575306` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `graphiti_client_search.py` | 205 passed | none | F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13, F14, F15 |
| S3.2.3 Graph adjacency signal and recall reinforcement | `1a45bff6-dbe2-4584-9142-40fe801b39b7` | `7aec3ea5-f79e-4588-83bf-dea66e8646bb` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `test_s3_r3_read_contracts.py` | 216 passed | none | F01, F02, F04, F05, F06 |
| S3.3.1 Oracle contract and bounded executor | `e3bd69a8-841e-4372-a820-79c3925f3a00` | `3a944af5-176d-416c-83cf-46f2d0f1e76e` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `openai_rate_limit.py` | 42 passed | none | F01, F02, F03, F04, F05, F06, F07, F08, F09 |
| S3.4.3 Assertion pipeline | `f031ef9d-6297-4d1c-b09b-fadeba2d1924` | `06a20065-1d7d-45d7-8fef-cac295afaeb6` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `lifecycle_conflicts.py` | 186 passed | none | F13, F14, F15, F16, F19, F20, F21 |
| S3.5.3 recall_history tool | `00c28c8f-d8c0-44d2-88af-7e44f185e5c9` | `41df8466-2267-461b-b274-2a49b2227e89` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `erasure_fence_cypher.py` | 31 passed | none | F09, F11, F12, F13, F14, F15, F16, F17 |
| S3.5.4 recall_timeline | `61bb651e-35cb-44bf-ba66-f5f85e31120f` | `18ab3228-bb6c-468e-8af0-ec63ff02add8` ([detail](menhir-section-audit-S3-recheck-candidate-approval-2027-01-01.md)) | `erasure_fence_cypher.py` | 125 passed | none | F09, F13, F14, F15, F16, F17, F18 |
| S3.6.1 Current scalar authority | `e63c4020-a399-419b-9e05-cee436b120ce` | `385247d5-5bc5-4fa5-80e0-aec2e7db7e12` ([detail](menhir-section-audit-S3-recheck-candidate-approval-2027-01-01.md)) | `retire_judge.py` | 411 passed | none | F15, F20, F22 |
| S4.2.5 Review inbox | `a9340e90-d758-491c-ad74-959e5c104c38` | `fda5e961-6fa9-43b5-b9d9-0e08b81692e0` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `openai_rate_limit.py` | 270 passed | none | F01, F02, F03, F04, F05, F07, F08 |
| S4.4.2 Merge undo | `117f78d4-1a71-4518-a38d-2bc72ffc66a9` | `dde39313-8149-4aaa-a297-d87dfd9a25a8` ([detail](menhir-section-audit-S3-S4-recheck-erase-leftovers-2027-01-01.md)) | `graph_operations_erasure_watermark.py`, `correlation_service.py` | 366 passed | none | F01, F02, F03, F04, F05, F06 |
| S4.4.3 Entity split and split undo | `25e9e4ee-5f27-4144-abdb-b4102ff6fda7` | `9e5f6ce4-6d23-42e1-8df9-a8a6acb05536` ([detail](menhir-section-audit-S4-recheck-2027-01-01.md)) | `graph_operations_erasure_watermark.py`, `name_embedding.py`, `test_departed_subjects.py` | 519 passed | none | F01, F02, F03, F04, F05, F06 |
| S4.4.4 Merge proposals, split suggestions and operator review | `c9b2d994-05f9-4eb9-ae17-af23d4fe4c22` | `ac188004-ac98-4bfa-84b0-6cac8549a4b9` ([detail](menhir-section-audit-S4-recheck-2027-01-01.md)) | `test_departed_subjects.py` | 453 passed | none | F01, F02, F03, F04, F05 |
