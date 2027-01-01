# Section audit: section 3 recheck after the by-scope list hides erased rows (#898)

Reviewed at `5505ed53086458cd3b2d6375ec0cc4404874986e` on 2026-12-31. 1 units.

The by-scope list now applies EPISODE_NOT_ERASED before the page limit, as the recent list already did. This hides the blank row an erase keeps when the memory was still being processed, also when it has no erase marker. Erases made before markers existed (2026-11-11) could leave such a row. The pinned read, the receipts and the two-step handshake did not change, so every S3.5.2 invariant still holds.

Result: S3.5.2 F21 is closed. The recheck found no new finding. The review of the fix found no defect in the code. The list tests also ran live on Neo4j and FalkorDB; the counts below are the unit's own offline tests.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.5.2 Startup bootstrap handshake | `a5ea72b0-75b4-4256-8fa0-d8bcc7f342b9` | `6f4decf7-d125-4a5c-9d72-fd2496c31f9b` ([detail](menhir-section-audit-S3-recheck-issue898-2026-12-31.md)) | `memory_queries_flagged.py` | 39 passed | F21 (the by-scope fix for #898) | F07, F12, F13, F14, F15, F16, F17, F18, F19, F20, F22 |
