# Section audit: section 3 recheck after the approved-suggestion erase fix (#1974)

Reviewed at `3d2fe424e6c513d8b7678b72560af8376025edf2` on 2027-01-01. 3 units.

`create_pending_episode` now stores `copied_from_uuids` on an episode whose text the server copied from another row, which today means the evidence episode of an approved suggestion. An erase uses it to find the suggestion. Other episodes are written as before, and the property holds ids only. State, text, namespace, session and source are unchanged, and neither S3.1.4 nor S3.1.5 reads the new property, so their invariants still hold.

For S3.5.9, `erasure_coordinator.py` now adds the owning suggestion and its evidence to an erase, and follows up late copies of every target. Those extra targets are node ids. The query log is cleared only by a namespace or session erase, and neither that path nor anything that writes the log changed, so its invariants still hold.

Result: no finding is closed and none is new.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun on both databases. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.4 Source-memory episode lane and recall_memories compact bounding | `18ba45b6-c1c2-4670-afe9-5bef64675008` | `7d3ce97e-c0b7-452e-b806-b72e3781a2a6` ([detail](menhir-section-audit-S3-recheck-no-strong-match-note-2027-01-01.md)) | `episode_lifecycle_pending.py` | 165 passed | none | F05, F01, F02, F04 |
| S3.1.5 Still-processing note, observation dedup and node admission | `50cc4c6c-104f-48c2-b4db-59edaf801728` | `db566f21-9d17-4436-b625-9485c1ca13bf` ([detail](menhir-section-audit-S3-recheck-no-strong-match-note-2027-01-01.md)) | `episode_lifecycle_pending.py` | 167 passed | none | none |
| S3.5.9 Opt-in recall query log | `27a34461-fe65-4251-b33c-c622eb34bc31` | `c37f8b3f-8c5e-46e5-99e0-7e109260fd84` ([detail](menhir-section-audit-S3-recheck-s3-5-9-competing-records-2027-01-01.md)) | `erasure_coordinator.py` | 155 passed | none | F11, F12, F14, F15, F16 |
