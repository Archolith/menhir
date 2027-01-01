# Section audit: section 3 recheck after the approved-suggestion erase fix (#1974)

Reviewed at `f8355e68fae18cdc027328c85161ddd48cd7d44d` on 2027-01-01. 3 units.

`create_pending_episode` now stores `copied_from_uuids` on an episode whose text the server copied from another row, which today means the evidence episode of an approved suggestion. An erase uses it to find the suggestion. Other episodes are written as before, and the property holds ids only. State, text, namespace, session and source are unchanged, and neither S3.1.4 nor S3.1.5 reads the new property, so their invariants still hold.

For S3.5.9, `erasure_coordinator.py` now adds the owning suggestion and its evidence to an erase, and follows up late copies of every target. Those extra targets are node ids. The query log is cleared only by a namespace or session erase, and neither that path nor anything that writes the log changed, so its invariants still hold.

Result: no finding is closed and none is new.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun on both databases. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.4 Source-memory episode lane and recall_memories compact bounding | `6608de59-401a-4efe-b051-e8a6b897195c` | `c8f106a9-ebed-404c-a816-68bda2d2e322` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `episode_lifecycle_pending.py` | 165 passed | none | F05, F01, F02, F04 |
| S3.1.5 Still-processing note, observation dedup and node admission | `c337d556-26d3-40e5-b648-f3cae861cfcd` | `f09d303f-9f46-4f37-8125-0f568146ca8b` ([detail](menhir-section-audit-S3-recheck-adjacency-after-time-fence-2027-01-01.md)) | `episode_lifecycle_pending.py` | 167 passed | none | none |
| S3.5.9 Opt-in recall query log | `9ea1223a-f647-48be-8fae-2f256bfc0f44` | `c37f8b3f-8c5e-46e5-99e0-7e109260fd84` ([detail](menhir-section-audit-S3-recheck-s3-5-9-competing-records-2027-01-01.md)) | `erasure_coordinator.py` | 155 passed | none | F11, F12, F14, F15, F16 |
