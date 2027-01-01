# Section audit: S3.5.9 recheck after two competing records

Reviewed at `0908115a62027c3b675da0f9b34b259ae9dd53fb` on 2027-01-01. 1 units.

#2024 and #2027 each rechecked S3.5.9 from the same older record, `2783bee2-e3a4-469e-812b-9a360669ff1f`. With both merged, the report could not tell which one counts and showed the unit as `unknown`. A record can replace only one other, so a later record alone could not settle it.

With the owner's approval, one filed record was edited as a one-time exception to the rule that records are never edited: `supersedes_review_uuid` in `fb1c0b8b-b0fd-42e1-b672-b7cec7325ed5` (#2027) now names `cc0e3718-42f3-49f7-a3cc-b20e0f0a8dda` (#2024) instead of the older record. Nothing else in it changed, and its `prior_review_uuid` still names the record it was written from. The #2024 record is untouched.

This recheck replaces the #2027 record and covers both changes. An erase now skips and does not count query-log rows that are already blank or hold the erased marker. Rows that still hold text are selected as before, so every S3.5.9 invariant still holds. F13 stays closed by #2027; no finding is closed here and none is new.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.5.9 Opt-in recall query log | `c37f8b3f-8c5e-46e5-99e0-7e109260fd84` | `fb1c0b8b-b0fd-42e1-b672-b7cec7325ed5` ([detail](menhir-section-audit-S3-recheck-issue720-context-limits-2026-12-31.md)) | `erasure_purge.py`, `erasure_coordinator.py` | 155 passed | none | F11, F12, F14, F15, F16 |
