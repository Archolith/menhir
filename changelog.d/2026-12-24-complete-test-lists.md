## 2026-12-24 - complete test lists and shorter impact answers (#1487)

- The structure scan indexes up to 5,000 files, not 2,000. Past the cap it drops data files first, then tests, then source. On Menhir's own repository `affected_tests` now returns the complete list for all 1,015 source files that have tests, up from 6.
- `affected_tests` says when its list comes from a partial or unverified index, and suggests the full suite.
- `blast_radius` lists the 20 nearest transitive dependents and counts the rest. The median answer on Menhir's own repository is 44% shorter.
- The scanner version is now 16, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
