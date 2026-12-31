# GLN proof refresh results and open issues

A restart audit matched **2,915,317 local proof dependencies** and all 9,153 shared statement flags. The most useful next experiment is to refresh only the affected declarations and compare the resulting graph with a complete replacement.

## What the run establishes

This was one isolated Windows run on Neo4j Community 2026.11.0 with the implementation in [PR #1946](https://github.com/Archolith/menhir/pull/1946). The [review commit](https://github.com/Archolith/menhir/commit/0646f3b422564af1cd02cdac814910b0449a18a3) and the local test commit shared Git tree `d4a87e4c5e2620c07dbc04de16df84d32934dd0b`. The run used a local harness outside archolith-bench.

The [GLN source](https://github.com/constantterm/gln/tree/9924a353b78b2920c20fdf585ae0e302d6206451) and [export revision](https://github.com/constantterm/gln/tree/2e2c0bfdd88ec0fd0bc137d3b503558aeb2d7474) differ. All 941,170 mapped declaration paths and lines matched. The reader reported `projected` and withheld verified targets. GLN was not recompiled. The audit covered direct local theorem references and excluded external targets and statement-only links.

The fresh scan took 1,183.16 seconds for 129,502 files, 1,199,554 declarations and 344,046 imports. Each subsequent rescan reused the full snapshot, reparsed `Results/Main.lean` and published through the folder path. The timings below exclude initial scanning, reference preparation and readback.

| Operation | Seconds | Proof links remaining |
|---|---:|---:|
| Initial bulk refresh | 319.17 | 2,915,317 |
| No change | 24.66 | 2,915,317 |
| Timestamp-only rewrite | 24.92 | 2,915,317 |
| Synthetic proof edit with the same timestamp | 24.77 | 2,915,315 |
| Repeat edit | 26.62 | 2,915,315 |
| Restore source | 27.98 | 2,915,315 |
| Full refresh after restore | 210.94 | 2,915,317 |

The in-memory edit moved `Results.grandRiemann` from line 291 to 292 and replaced its proof with a placeholder. Its identifier stayed stable. Its two outgoing links remained pending until refresh. After restart, comparing each source, target and statement flag against the SQLite-derived set found no extra, missing or duplicate links. The graph contained 1,345,139 nodes and 4,604,498 relationships. Logical user database files totaled 2.89 GiB.

## Open issues and acceptance criteria

These are proposed follow-ups under [#1487](https://github.com/Archolith/menhir/issues/1487). The links identify the existing work each experiment extends.

1. **Selective refresh** · [#1880](https://github.com/Archolith/menhir/issues/1880) and [#1881](https://github.com/Archolith/menhir/issues/1881). Restoring two links replayed 941,170 sources. Record the sources and edges written for a one-proof edit, a removed last reference and a flag-only correction. Verify unchanged sources were skipped. Compare the complete result with a clean rebuild after interrupted retry and restart on both paths.
2. **No-change cost** · [#1864](https://github.com/Archolith/menhir/issues/1864). Measure stored graph reads, folder comparisons and writes separately over repeated unchanged and one-file runs. Report median and tail latency alongside the number of rewritten folders. Retain the same-timestamp regression.
3. **Legacy migration and recovery** · [#1881](https://github.com/Archolith/menhir/issues/1881). The first migration invalidated every unhashed proof link. A 5 GiB disk reserve stopped a partial publication with 2,831,324 links. The resumed publication took 547 transactions and 1,333.83 seconds before refresh. Test capacity checks, interruption at several boundaries, concurrent knowledge reads and restart. Verify that no partial generation is served as current. Measure recovery time and peak log space.
4. **Revision and mapping coverage** · [#1878](https://github.com/Archolith/menhir/issues/1878). Repeat with source and compiled evidence from the same revision. Report unresolved, ambiguous and generated declarations separately. Compare representative proof answers with the compiler and keep the mismatched-revision case as a negative control.
5. **Backend and reader coverage** · [#1487](https://github.com/Archolith/menhir/issues/1487). Run the [small fixture](https://github.com/Archolith/menhir/tree/0646f3b422564af1cd02cdac814910b0449a18a3/tests/fixtures/lean_rescan) on each supported backend or document unsupported operations. Verify that public readers distinguish projected, pending, stale, absent and current answers. Raw graph reads can see intermediate batches.

The small Lean 4.34.1 fixtures exercised both publication paths. The full GLN run exercised only the folder path. No alternate backend or concurrent workload was measured.
