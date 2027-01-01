# Section audit: rechecks after recall's keyword search left out code rows

Reviewed at `c923c2e3e94c25f2b8dbf322539f0e245d474e83` on 2027-01-01. 3 units.

Result: S3.1.1 F04 (code-index rows take candidate slots before they are refused) is closed. The entity keyword search now applies `non_structural_memory_cypher`, the rule recall's admission read already used, before it ranks. It drops only rows recall already refused. Word counts still cover the whole database, so BM25 scores do not change; memories that sat behind code rows move up.

The live keyword tests passed on Neo4j and FalkorDB, including one where 20 better-matching code rows compete with one memory. Median search time over 16,000 synthetic memories and 44,000 code rows, before and after: FalkorDB 862 and 547 ms unscoped, 608 and 283 ms in the default namespace; Neo4j 1293 and 883 ms, 845 and 450 ms. A named namespace did not change beyond noise (263 and 271 ms; 447 and 446 ms).

New: S3.1.6 F15 (P3). A damaged row can now make this keyword search fail. It was reproduced on both engines; no writer of such a row was found.

S3.5.2 is rechecked because it owns the shared rule and the keyword search is a new caller of it. The rule itself and the startup code did not change.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. The counts below are the offline runs; the live keyword and search-operation tests were run separately on Neo4j and FalkorDB (14 passed).

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.1.1 Entity hybrid search (BM25 + cosine) | `796e6c4d-4fcd-46de-82e7-7c364fbc10cc` | `a6647a25-a238-4e7d-8f47-ff79ce93a0f7` ([detail](menhir-section-audit-S3-recheck-no-strong-match-note-2027-01-01.md)) | `graphiti_keyword_search.py` | 67 passed | F04 (#2033) | F02, F03, F05, F06, F07, F08, F09, F10 |
| S3.1.6 Keyword search and ranking | `629135a7-942b-425a-9a01-744feff107f7` | `9270ab0b-bd12-4e6e-9105-60526ba4ad72` ([detail](menhir-section-audit-S3-recheck-no-strong-match-note-2027-01-01.md)) | `architecture.md`, `graphiti_keyword_search.py`, `test_keyword_ranking_backend_parity.py`, `test_keyword_search_wiring.py` | 191 passed, 14 skipped | none | F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13, F14, F15 |
| S3.5.2 Startup bootstrap handshake | `9d63c9d0-7c5c-4943-a98b-4cfbea1bfa82` | `19334922-9d4c-4660-ac37-1ece7d4fd298` ([detail](menhir-section-audit-S3-recheck-no-strong-match-note-2027-01-01.md)) | `graphiti_keyword_search.py` | 39 passed | none | F07, F12, F13, F14, F15, F16, F17, F18, F19, F20, F22 |
