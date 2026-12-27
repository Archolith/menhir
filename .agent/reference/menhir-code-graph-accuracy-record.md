---
artifact_schema: 1
artifact_uuid: e5df5f42-cd9e-4666-8056-cf9ccea075c0
artifact_type: investigation
artifact_status: COMPLETE
---

# Code graph accuracy record

Last updated 2026-12-25.

Measured accuracy of the structure scanner, kept so a scanner change can be compared with what came
before it. Consumers: #1487 (scanner quality), #445 (benchmark against change history), #908, #1353.
Read this before changing call resolution, the file cap or blast-radius output, and add new results
here. This note authorizes no implementation.

## The short version

- The 2,000-file cap dropped 1,281 of Menhir's own 3,281 eligible files, mostly tests. `affected_tests`
  then returned the full list for 6 of 1,057 source files. For 720 it returned a short list with no
  warning. Fixed: see [After the first two fixes](#after-the-first-two-fixes).
- The Python call graph had no wrong links in `src/` that the reference could find, but it missed 35% of
  the real ones. The largest gaps are calls on another object and constructor calls.
- Resolution rules, with no guessing by name, took recall from 64.5% to 97.9%. Built: see
  [After the call-link rules](#after-the-call-link-rules).
- `blast_radius` had no limit on its transitive list, which was about 90% of the text. Fixed too.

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

| Kind of call | Real links | Found before the rules | Missed |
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

## After the first two fixes

The file cap is now 5,000 and drops data files, then tests, then source. A separate cap of 20,000 symbols
decides which files keep their functions, source first. A test list from a partial or unverified index
says so. `blast_radius` lists the 20 nearest transitive files and counts the rest.

| On Menhir's own repository | Before | After |
|---|---|---|
| `test_*.py` files indexed | 334 of 1,527 | 1,527 of 1,527 |
| Source files with the complete test list | 6 | 1,015 |
| Source files with a short list and no warning | 720 | 0 |
| Source files where no test exists | 42 | 42 |
| Median `blast_radius` answer, in characters | 6,559 | 3,242 |
| 90th percentile | 33,749 | 9,481 |
| Answers over 24,000 | 228 | 9 |
| Symbols stored | 18,676 | 19,945 |
| Test files with their functions stored | 355 | 400 |
| Call links stored | 17,442 | 18,793 |
| Import links stored | 6,610 | 12,592 |
| Upload from a remote client | 7.3 MB | 8.5 MB |

These answer sizes come from the real formatter with its headings and warnings, so the "before" column is
slightly larger than the line counts above. The 9 long answers are files that many others import
directly; direct dependents and tests are still listed in full.

The scan itself takes about one and a half times as long: 15 s before and 22 s after in one pair of runs
on the same machine, 20 s and 31 s in another.

1,188 test files keep their imports and test links but not their functions. A function-level caller in one
of them is not listed, and the answer says how many files that applies to. No file that had its functions
stored before lost them.

### Why symbols have their own cap

These are the figures for one transaction. A larger project is now saved in several: see
[Saving folder by folder](#saving-folder-by-folder).

One publication is one transaction, and symbols fill it. Peak transaction memory on Neo4j 5 in CI, with a
made-up project shaped like Menhir (13 symbols and 13 calls per file):

| Files | Symbols | First publish | Replacing an older copy |
|---|---|---|---|
| 2,000 | 18,700 | 419 MB, 14 s | 709 MB, 48 s |
| 3,280 | 26,000 | 583 MB, 20 s | 965 MB, 91 s |
| 5,000 | 26,000 | 614 MB, 20 s | 970 MB, 83 s |
| 3,280 | 42,000 | 914 MB, 30 s | stopped at 200 s |

So 1,720 more files cost about 30 MB, while a symbol costs about 22 KB, or 36 KB when it replaces an old
one. Without a symbol cap, indexing every test would have doubled what Menhir's own index needs. Neo4j
allows transactions 70% of its heap by default, so a full 20,000 symbols needs a heap of roughly 1.1 GB
for the rewrite after a scanner change. That is an estimate from the rows above, not a measurement. The
old cap needed about 1 GB for Menhir. A server with less keeps its last good index, because the
transaction rolls back. FalkorDB published 5,000 files and 65,000 symbols in 64 to 119 s, before the
symbol cap.

Two costs were fixed on the way. The prune of stale import and test links compared every stored link with
every current one: 135 s for imports alone at 5,000 files, and under a second now. Rows go to Neo4j 2,000
to a statement, because one list of 65,000 symbols ran a 384 MB test server out of memory and stopped it.

The file cap is 5,000 because a remote client must fit its scan in a 32 MB upload. A denser project that
still does not fit is rescanned with a lower symbol cap, which keeps every file and test link. A made-up project of 6,001 files kept
all 3,000 source files and 1,999 of 2,700 tests, dropped its 300 data files first, and was marked partial.

## After the call-link rules

The rules are in `project_scanner_calls.py`. Beyond the prototype they cover imports inside functions,
dotted imports, star re-exports, `super()`, `with ... as` and Python's order of base classes. A name with
two different values, a parameter that hides an import, a base class from outside the project and a call
on a property's result all get no link. A value annotated as a project class or something else
(`Store | dict`) does count as the project class, as it does for pyright.

| Reference sample | Real links | Found before | Found now | Not confirmed now |
|---|---|---|---|---|
| Menhir `src/`, all files | 14,594 | 9,420 (64.5%) | 14,290 (97.9%) | 53 of 14,343 |
| Menhir `tests/`, 159 files at random | 6,737 | 3,525 (52.3%) | 6,511 (96.6%) | 23 of 6,534 |
| `_pytest`, `oauthlib` and `pip/_internal`, 257 files | 4,551 | 2,287 (50.3%) | 4,308 (94.7%) | 76 of 4,384 |

- The last row is code the rules were not written on, so it is the one to expect elsewhere.
- pyright names no function at most of the unconfirmed calls: `alias = helper`, `cls(...)`, a module from
  `importlib` or code for another platform. The rest were read by hand. None was wrong, except that at 2
  calls behind an `isinstance` check pyright names the subclass's method and Menhir the base class's.
- That sample found two wrong rules during development: base classes searched depth first, and a property's
  setter hiding its getter. Both are fixed and tested.
- 130 of the 304 links still missed in `src/` point at a nested function, which has no node. The rest are
  mostly methods on values without a type, such as the items of a list.
- 223 symbols with a caller show none, down from 2,105.
- 41 links in the `tests/` sample were wrong before and are gone. They pointed at a pytest fixture where
  the test calls its own parameter of the same name.
- Calls inside nested functions and classes now all count for the outer function (#1353).

| On Menhir's own repository | Before | After |
|---|---|---|
| Call links stored, under the same 20,000-symbol cap | 18,793 | 31,053 |
| Upload from a remote client | 8.5 MB | 10.4 MB |
| Scan time, last two pairs of runs | 19.0, 19.4 s | 24.0, 25.2 s |
| Peak memory of the scan process | 61 MB | 168 MB |
| Median / 90th percentile `blast_radius` answer, characters | 3,242 / 9,481 | 3,916 / 10,577 |
| Answers over 24,000 characters | 9 | 11 |

The limit on callees per function is 100, up from 50. One function in `src/` calls 89 others and another
52, and the old limit would have dropped links they already had.

On Neo4j a call link costs about 2 KB of transaction memory, or 5 KB when its function replaces an older
copy. That comes from publishing 3,900 symbols with 3,900, 7,800 and 15,600 links in CI: 96, 105 and
122 MB the first time, and 153, 174 and 211 MB on a rewrite. For Menhir's extra 12,260 links that is an
estimated 27 MB and 61 MB, on top of the figures in the table of the previous section. Publishing the
same scan again took 2 MB.

## Callers That Are Not Certain

Item 4 of the comparison. The scanner counts how often each Python function's name is used where no call
link says who uses it: a call on a value of unknown type, a function passed on, a call by module code, a
property that is read, `getattr(x, "name")` or a decorator that may register it. `blast_radius` shows the
count for the changed functions. Measured on Menhir at `3632abc7`, functions and methods outside tests:

| Group in the answer | Functions |
|---|---|
| No caller found, but the name is used | 3,070 |
| Callers listed, and more callers possible | 1,702 |
| No caller and no other use of the name | 77 |

- pyright shows a call to 90 functions that have no caller here. All 90 are in the first group.
- A search of every Python token found no use of the 77 except imports that re-export them and other
  things of the same name. The same check on `_pytest`, `oauthlib` and `pip/_internal` found none for
  their 171. Some are names that a framework looks up, and the answer says so.
- A count is by name, so it includes uses of another function with that name. `get` is used 11,000 times.
  The answer lists the least used names first and at most 10 per group.
- The new lines add 232 characters on average to an answer for a file in `src/`, and 552 at the 90th
  percentile.
- The counts take 49 KB on the project node, for 2,269 names. A scan takes 1.6 s longer on 25 s, and
  17 MB more memory on 171 MB.
- Each word of a Python file that cannot be parsed counts as one use, so nothing in it looks unused. The
  last group is left out when a file was not read or the file cap left some out.
- Files past the symbol cap have no recorded calls. Their calls count for a function without a caller,
  but do not show as further callers of one that has some.

## Saving folder by folder

A scan estimated at more than 55 MB of transaction memory is saved in steps of at most that much
(`structure_publication.py`). Peak transaction memory on Neo4j 5, in a container on one cloud machine:

| Project | Step | One transaction | By folder |
|---|---|---|---|
| Made up, 20,000 functions | Replacing an older copy | 740 MB, 125 s | 30 MB, 23 s |
| Made up, 40,000 functions | Replacing an older copy | 1,472 MB, 542 s | 30 MB, 52 s |
| Linux 6.8, 10,000 files, 99,982 functions, 137,007 calls | First save | not tried | 56 MB, 195 s, 72 steps |
| The same | Nothing changed | | 2 MB, 3 s |
| The same | One file edited | | 2 MB, 6.5 s |

- The made-up rows come from a prototype of the save. The Linux rows come from the built one, on a heap
  of 384 MB. The longest step took 8.6 s.
- The Linux scan is the 10,000 files that the cap keeps of 78,040 eligible ones. `blast_radius` on
  `include/linux/list.h`, which 525 of them include, took 3 s.

The local caps were raised to 10,000 files and 100,000 functions with it. Transactions no longer limit them, but the scan
holds its result in memory at once. It also held the syntax tree of every file that is not Python, which
is fixed:

| Project | Caps | Peak memory of the scan | Time |
|---|---|---|---|
| Linux 6.8 | 5,000 and 20,000, all trees held | 1,924 MB | 166 s |
| Linux 6.8 | 10,000 and 100,000, all trees held | 3,602 MB | 320 s |
| Linux 6.8 | 10,000 and 100,000, one tree at a time | 404 MB | 357 s |
| Python packages, 11,414 eligible files | 5,000 and 20,000 | 556 MB | 90 s |
| The same, 80,766 functions kept | 10,000 and 100,000 | 824 MB | 153 s |

- The two large Linux scans gave the same result, field by field.
- Several measurements ran at the same time, so the times are rough.
- Python still holds the tree of every file.

## Reading only the files that changed

A scan on the server's own machine remembers what it read from each file (`scan_memory.py`). The local
file cap is 100,000 with it, which fits all 78,040 eligible files of Linux 6.8. The function cap stays at
100,000 unless someone chooses folders (below). The last column lifts it for the test only.

| Linux 6.8, 78,040 files, 372,213 import links | 99,982 functions, 135,504 calls | 798,655 functions, 1,576,336 calls |
|---|---|---|
| First scan | 967 s, 1,014 MB | 2,004 s, 1,609 MB |
| Rescan, nothing changed | 32 s | 46 s |
| Rescan, `mm/slub.c` edited | 40 s | 40 s |
| Rescan, a new function in `include/linux/list.h` | 30 s | 430 s |
| Memory file | 192 MB | 336 MB |
| First save | 255 s, 126 steps, 58 MB | 1,359 s, 540 steps, 104 MB |
| Save, nothing changed | 9 s | 14 s |
| Save, one file edited | 10 s | 16 s |
| Graph nodes | 182,327 | 874,372 |
| `blast_radius` on `list.h`, 1,807 direct and 37,727 transitive includers | 12 s | 11 s |
| `blast_radius` on `mm/slub.c` | 0.04 s | 0.03 s |

- Both columns ran at the same time on one four-core cloud machine, so the times are rough. Neo4j had a
  heap of 384 MB.
- 99,982 functions are 13% of the 798,655. The cap drops the functions of 53,154 files, tests first. In the
  last column 176 files still have more than the 200 functions that one file may hold.
- A changed set of functions in a header has each file that includes it directly parsed again. With the cap
  lifted, that is 1,807 files for `list.h`.
- A rescan with nothing changed gave the same result as the first scan, field by field.
- More than 500 rounds of random edits on parts of Menhir, Linux (C and Rust), pydantic and npm gave the
  same result with and without memory (`tests/test_scan_memory.py` has a smaller version).
- Menhir itself, 3,368 files: 63 s the first time, 5 s with nothing changed, 21 s after a new function in
  `domain/utils.py`, which much of the code imports.

## Keeping the functions of chosen folders

`ingest_project(function_folders=[...])` keeps the functions of the folders it names without a cap. On Linux
6.8 with Neo4j on a 384 MB heap, one choice after the other on the same project:

| | `kernel`, `mm` | then `fs` added |
|---|---|---|
| Functions and calls | 21,961 and 29,311 | 64,462 and 129,651 |
| Scan | 774 s for the first one, 920 MB | 109 s |
| Rescan, nothing changed | 31 s | |
| Rescan, `mm/slub.c` edited | 27 s | |
| Save | 165 s, 79 steps, 57 MB | 83 s, 37 steps, 45 MB |
| Graph nodes | 104,446 | 146,578 |

- The first scan is long for any choice, because every file is parsed for its imports.
- Choosing every folder after that took 1,309 s to scan and gave the same 798,655 functions as above.
- Adding a folder first took twice as long to save. Each step sent the path of every file in the project to
  find old import links. It now does so only when the file cap left files out.

## Filling in the other folders

With `kernel` and `mm` chosen, `fill_large_projects` adds the rest of Linux 6.8 by itself. One run from an empty
graph, on 4 cores with Neo4j on a 384 MB heap:

| | |
|---|---|
| `kernel` and `mm` saved | 20 minutes after the start (17 on an otherwise idle computer) |
| 34 pieces of up to 32 MB of source | 89 minutes, 56 to 225 s each, median 152 s |
| Everything, 798,656 functions | 110 minutes after the start |
| Peak memory of the server process | 2,531 MB |
| Graph | 874,376 nodes, 2,822,923 relationships, 4.3 GB on disk |
| Scan memory on disk | 320 MB |
| `blast_radius` of `mm/slub.c` meanwhile | median 0.09 s, worst 7.9 s; 0.026 s with nothing else running |
| Longest stall of the event loop in each minute | median 1.1 s, worst 1.6 s |

An earlier run was disturbed on purpose:

- A folder that a query asked for was filled in 66 s after the question, and 167 s when a piece had just begun.
  A question late in the fill can wait for one piece of up to 4 minutes first.
- `ingest_project` during a piece: the piece ended within 1 s. The scan took 37 s and the save 13 s.
- `kill -9` in the middle of a save: the fill went on 15 minutes later, when the writer counted as abandoned.
- A real shortage of memory: the fill paused after 20 s, lost nothing, and answers said that it was paused.

What made late pieces slow, before two changes:

- A piece saved every folder that calls into the new files again: 354,940 rows for 21,984 new functions, 5 to
  10 minutes. Those folders are no longer saved again when such calls are all that is new.
- By name, the shared headers came near the end, when nearly every file's calls had to be worked out again.
  That piece was stopped after 15 minutes. Ordered by use, `include/linux` came third and took 218 s.

## Limits

- One repository and one language. Nothing here measures the Tree-sitter languages.
- pyright is a reference, not proof. It returned no target at 5,774 call sites (9%), mostly untyped
  values, so real recall is lower than the figures for every row.
- Nothing here shows that better links help an agent finish a task. #445 and an agent A/B would.
