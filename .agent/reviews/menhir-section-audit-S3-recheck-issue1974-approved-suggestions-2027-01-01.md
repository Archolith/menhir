# Section audit: section 3 recheck after the approved-suggestion erase fix (#1974)

Reviewed at `44f951122f23066b7087ab77db9c3011fc528129` on 2027-01-01. 2 units.

`create_pending_episode` now stores `copied_from_uuids` on an episode whose text the server copied from another row, which today means the evidence episode of an approved suggestion. An erase uses it to find the suggestion. Other episodes are written as before, and the property holds ids only. State, text, namespace, session and source are unchanged, and neither unit's reads use the new property, so every invariant still holds.

Result: no finding is closed and none is new.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun on both databases. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.4 Source-memory episode lane and recall_memories compact bounding | `bb294895-c67c-40c9-9ab6-978429d70e86` | `54ba483f-a853-441a-8fd7-5cbaa27c849d` ([detail](menhir-section-audit-S3-recheck-issue720-context-limits-2026-12-31.md)) | `episode_lifecycle_pending.py` | 165 passed | none | F05, F01, F02, F04 |
| S3.1.5 Still-processing note, observation dedup and node admission | `cab38fdc-2e2b-457f-b945-22d9a5915ad2` | `7e891455-9100-4f61-9e15-991ddd99fbe6` ([detail](menhir-section-audit-S3-recheck-issue720-context-limits-2026-12-31.md)) | `episode_lifecycle_pending.py` | 167 passed | none | none |
