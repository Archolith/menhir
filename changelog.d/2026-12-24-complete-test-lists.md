## 2026-12-24 - complete test lists and shorter impact answers (#1487)

- The structure scan indexes up to 5,000 files, not 2,000. Past the cap it drops data files first, then tests, then source. On Menhir's own repository `affected_tests` now returns the complete list for all 1,015 source files that have tests, up from 6.
- A project holds at most 20,000 functions and classes, source files first, so indexing every test needs about the memory it did before. Test files past that keep their imports and test links; `blast_radius` and `symbols` say when functions were left out.
- A remote sync whose scan is over the 32 MB upload limit now sends fewer functions, with every file and test link, instead of failing.
- `affected_tests` lists the nearest downstream files first.
- `affected_tests` says when its list comes from a partial or unverified index, and suggests the full suite.
- `blast_radius` lists the 20 nearest transitive dependents and counts the rest. The median answer on Menhir's own repository is half as long.
- The scanner version is now 16, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
- Saving a large project is faster: the check for stale import and test links no longer compares every pair, and Neo4j gets rows in batches inside the same transaction.
