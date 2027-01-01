# Section audit: section 3 recheck after the memory list fix (#898)

Reviewed at `96bff104f3b9021c374560783a0d9bbc6a7da2a9` on 2026-12-31. 1 units.

The recent, by-scope and by-type lists now leave out captured chat messages, the copy Menhir makes of each, project-scan structure rows and old raw-capture copies. All of it is filtered before the page limit. The pinned read, the receipts and the two-step handshake did not change, so every S3.5.2 invariant still holds.

Result: no S3.5.2 finding is closed. The review of the fix found two P3 problems that stay open, recorded here as F21 and F22. The recheck found no new P1 or P2. The live tests for the lists passed on Neo4j and FalkorDB (125 passed, none skipped, at 96bff104f); the counts below are the unit's own offline tests.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.5.2 Startup bootstrap handshake | `6f4decf7-d125-4a5c-9d72-fd2496c31f9b` | `1ad9d3a1-7480-4d13-b9fa-e3de752ca859` ([detail](menhir-section-audit-S3-recheck-pr2018-2026-12-31.md)) | `memory_queries_flagged.py`, `memory_queries_overview.py`, `startup_memory_reads.py` | 39 passed | none | F07, F12, F13, F14, F15, F16, F17, F18, F19, F20, F21, F22 |
