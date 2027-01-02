# Section audit: rechecks after View rebuilds follow the value-history setting

Reviewed at `6bb00831f` on 2027-01-01, except S4.4.2, reviewed at `b2688cd8a`.

Deleting or erasing a memory rebuilds the Views it fed. Those rebuilds did not know whether value history was turned on, so they stored the surviving earlier values as hidden (#1919). `build_graph_adapter` in `src/menhir/core/bootstrap.py` now passes the effective setting to the graph adapter, and `MemoryGraphAdapter` uses it when a caller does not say.

The units below rely on one of those two files, except S4.4.2. It reads `scalar_consolidation.py`, where only the declared default of the same argument changed; the one call there passes the setting itself. The change adds one constructor argument and one default. Recall also builds this service without saying which setting it wants, but it calls only `fold_entity`, `current_authority`, `current_expiries` and `entity_values`, which do not read the setting. Only the rebuild and repair code does. Artifact reads do not use it. No finding is closed here.

The same branch changes the erase lookup for approved suggestions (#2035) and the checks before model calls in counting and typed-value extraction (#1943). The units that own that code were already stale or never reviewed on main, so they are left for their own review.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun on both databases, except the end-to-end files, which run in CI only. Two rerank tests were skipped because they need a downloaded model. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.1 Entity hybrid search (BM25 + cosine) | `e48689ce-23b5-4047-ab9a-3a0e01b067ab` | `6ea17660-14a4-4848-bc5f-611ae9b66366` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `bootstrap.py` | 67 passed | none | F02, F03, F05, F06, F07, F08, F09, F10 |
| S3.2.2 Pinned cross-encoder rerank | `9d9380e6-ba20-45a2-a123-9c7f64d328bc` | `47d46f35-e380-4b5e-910a-58c4e115747e` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `bootstrap.py` | 197 passed, 2 skipped | none | F01, F02, F03, F04, F05, F07 |
| S3.5.10 Token-budgeted context packing | `9bf8464e-2bcb-44fd-ba28-41601b2411f0` | `91fb8575-2515-4736-b76c-4d81917d4bd6` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `bootstrap.py` | 199 passed | none | F01, F14, F15, F16, F17, F18, F19, F20 |
| S3.5.11 Ranked-recall coordinator and policies | `94e3263c-492e-469e-8621-af8136afe517` | `c156a01a-5c5e-478f-993f-8948d3fd3036` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `bootstrap.py` | 319 passed | none | F02, F04, F05, F07, F08, F09, F10 |
| S3.5.5 RecallService facade | `299fbdeb-eb2c-4016-aef2-9eab58603383` | `fe09e3b8-34b7-433e-8d82-7d164dfba30c` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `bootstrap.py` | 142 passed | none | F03, F10, F11, F12, F13, F14, F15 |
| S3.6.1 Current scalar authority | `69c4d118-e8f7-4bfe-a047-ff85eab5c28b` | `d475f34a-4b2f-4c63-9ffc-6490050f21c4` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `bootstrap.py` | 411 passed | none | F15, F20, F22 |
| S3.6.2 Authority lane gating and freshness demotion | `de2df9ef-65ea-4b72-87c5-9bd820c6bd7e` | `df70cdac-0322-4219-882b-17cd9ac725d1` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `bootstrap.py` | 384 passed | none | F15, F16, F18 |
| S4.3.7 L4 institutional artifacts | `dc8367c8-627d-481e-b9bb-95c5068d8321` | `06b5bfde-f763-45c8-8f61-cb326d1cbe1a` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `memory_graph_adapter.py` | 66 passed | none | F01, F05, F06, F08, F09, F10, F12, F13, F14, F15, F16, F17, F18 |
| S4.4.2 Merge undo | `dde39313-8149-4aaa-a297-d87dfd9a25a8` | `cf888e21-7e80-453e-94f5-95e0a1dd2f00` ([detail](menhir-section-audit-S3-S4-recheck-erase-in-progress-2027-01-01.md)) | `scalar_consolidation.py` | 366 passed | none | F01, F02, F03, F04, F05, F06 |
