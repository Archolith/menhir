---
artifact_schema: 1
artifact_uuid: e5df5f42-cd9e-4666-8056-cf9ccea075c0
artifact_type: investigation
artifact_status: COMPLETE
---

# Code graph accuracy record

Last updated 2026-12-24.

Measured accuracy of the structure scanner, kept so a scanner change can be compared with what came
before it. Consumers: #1487 (scanner quality), #445 (benchmark against change history), #908, #1353.
Read this before changing call resolution, the file cap or blast-radius output, and add new results
here. This note authorizes no implementation.

## The short version

- The 2,000-file cap drops 1,281 of Menhir's own 3,281 eligible files, mostly tests. `affected_tests`
  then returns the full list for 6 of 1,057 source files. For 720 it returns a short list with no
  warning.
- The Python call graph has no wrong links that the reference could find, but it misses 35% of the
  real ones. The largest gaps are calls on another object and constructor calls.
- Six resolution rules, with no guessing by name, took recall from 64.5% to 96.9% in a prototype.
- `blast_radius` has no limit on its transitive list, which is about 90% of the text.

## Setup

- Menhir at `9f482ba7`, scanned with `ProjectScanner` on Python 3.13. No graph database was used, so
  every figure describes scan output, not what a live graph holds.
- Reference for calls: pyright 1.1.414 `textDocument/definition`, asked at all 62,409 call sites in the
  988 `src/` Python files that contain a call. The project's dependencies were not installed.
- A call link is a (caller symbol, called symbol) pair where both are in `src/`. Calls inside a nested
  function count for the function or method that holds it.
- Control: shuffling the called symbols dropped agreement from 100% to 0.6%, so the check can fail.
- Test selection was replayed from the scanned edges with the same traversal rules as
  `query_blast_radius` (five hops, tests reached directly or through test helpers).

## File cap

| | Capped at 2,000 (today) | No cap |
|---|---|---|
| Files indexed | 2,000 of 3,281 | 3,281 |
| `test_*.py` files indexed | 334 of 1,527 | 1,527 |
| Name-based test links | 43 | 264 |
| Symbols | 18,676 | 42,010 |
| Scan time | 26.5 s | 44.5 s |

`_cap_files` ranks plain files ahead of tests, so 328 JSON files under `.agent/` keep their place while
1,193 test modules lose theirs. The comment on `_MAX_KEY_FILES` calls it a runaway guard, sized when
Menhir had 845 eligible files.

`affected_tests` for each of the 1,057 `src/` Python files, against the uncapped scan:

| Result with the cap | Files |
|---|---|
| Same list | 6 |
| Short list, no warning | 720 |
| Nothing found (the tool refuses, correctly) | 289 |
| No test either way | 42 |

`_format_affected_tests` uses the partial-index flag only when the list is empty. Calling it with one
test and a partial index printed no caveat. `blast_radius` does print one.

## Call links

| Kind of call | Real links | Found today | Missed |
|---|---|---|---|
| Plain name | 8,706 | 8,018 | 688 |
| Method on another object | 1,923 | 0 | 1,923 |
| Constructor | 1,810 | 0 | 1,810 |
| `self` or `cls` method | 1,325 | 1,159 | 166 |
| Made inside a nested function | 474 | 243 | 231 |
| `module.function()` | 226 | 0 | 226 |
| To a nested function | 130 | 0 | 130 |
| **All** | **14,594** | **9,420 (64.5%)** | **5,174** |

- All 9,420 links Menhir reports were confirmed.
- 6,539 symbols have at least one real caller. Menhir shows none for 2,105 of them (32%).
- The 688 missed plain names are mostly names imported through a module that re-exports them, which is
  how Menhir's own facades work.
- The nested row is #1353. Today 243 inner calls are credited to the outer function and 231 are not.
  Either rule is defensible, but the scanner should apply one.

### Prototype rules

Added in this order, each scored against the same reference:

| Rule | Links added | Recall after | Not confirmed |
|---|---|---|---|
| Today | | 64.5% | 0 |
| Remaining plain calls | 12 | 64.6% | 0 |
| Constructor calls | 1,787 | 76.9% | 0 |
| Follow re-exports | 676 | 81.5% | 0 |
| `module.function()` | 242 | 83.2% | 2 |
| Methods from base classes | 166 | 84.3% | 0 |
| Receiver type from annotations, assignments and return types | 1,666 | 95.7% | 6 |
| Credit nested calls to the outer function | 186 | 96.9% | 0 |

At all 6 unconfirmed receiver links, pyright returned no target, so they may be right. The prototype
took 16 seconds for `src/`, unoptimized.

### Guessing by a unique name

At `obj.method()` calls where exactly one symbol in `src/` has that name, linking to it would be right
1,185 times and wrong 2,623 times. pyright had no target for another 246. This simulates one fallback
rule found in SpannerCG and CodeGraph. It is not a measurement of either tool.

## Answer size

Characters in the file, test and function-caller lines of `blast_radius`, over the same 1,057 files:

| | Median | 90th percentile | Largest | Over 24,000 |
|---|---|---|---|---|
| Today | 6,153 | 33,355 | 54,658 | 225 |
| No file cap | 15,650 | 73,785 | 112,729 | 415 |
| No file cap, first 20 transitive files | 3,336 | 9,630 | 39,526 | 9 |

`affected_tests` already shows 20 downstream files and a count. Memory and TODO lines are not included.

## Limits

- One repository and one language. Nothing here measures the Tree-sitter languages.
- pyright is a reference, not proof. It returned no target at 5,774 call sites (9%), mostly untyped
  values, so real recall is lower than the figures for every row.
- The prototype was written and scored on the same code, so expect less on another project.
- Nothing here shows that better links help an agent finish a task. #445 and an agent A/B would.
- `src/` callers only. Calls from tests were scanned but not scored.
