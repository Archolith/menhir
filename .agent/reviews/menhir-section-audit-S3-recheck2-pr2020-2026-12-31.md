# Section audit: second section 3 recheck for #2020

Reviewed at `367fc41eda01c296eca4f6e109800955cbeb81bf` on 2026-12-31. 2 units.

CI found that the new similar-count query wrote its own View test instead of using the shared `non_derived_view_cypher`. The fix uses the shared test, so replaced legacy counters (`is_quantstate` without `is_view`) no longer count either, and the live parity test covers them.

Only the two units below depend on the changed files. Neither unit's invariants or open findings concern that query, so nothing was closed or added.

This is a recheck, not a second full review: the change was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

| Unit | Record | Replaces | Changed files read | Tests | Closed | Open |
|---|---|---|---|---|---|---|
| S3.5.12 Entity profiles | `430c0157-3af9-4bdb-83f4-a3f683776cb2` | `a87779c6-bd41-48e8-b78e-cfce7d3658ee` ([detail](menhir-section-audit-S3-recheck-pr2020-2026-12-31.md)) | `live_visibility_cypher.py` | 520 passed, 46 skipped | none | F03, F04, F05, F06, F07, F08, F09, F10 |
| S3.6.1 Current scalar authority | `af4944cd-3f36-44e4-846a-a451302de0cb` | `a4c0b6d7-cbe5-4900-b105-3b0bc7a9103b` ([detail](menhir-section-audit-S3-recheck-pr2020-2026-12-31.md)) | `test_falkor_operation_matrix_parity.py` | 171 passed, 88 skipped | none | F14, F15, F20, F21 |
