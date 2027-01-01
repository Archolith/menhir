# Section audit: section 4 recheck on 2027-01-01

Reviewed at `92e41e8ca703bc541353287a98a09757c7776ed2` (main) on 2027-01-01, and S4.1.3 at `30e3dfe5`. 24 units: all of section 4 except S4.3.4, whose record follows separately. The detail of every finding carried forward is in [the review of 2026-12-31](menhir-section-audit-S4-2026-12-31.md), made at `f8801301`. `main` has changed files that 13 of the 24 units rely on since then.

Result: one P1 is fixed, S4.1.8 F02 (#1974, by #2034). The other seven P1s of section 4 and every other open P2 in these units still happen, on both databases unless the finding names one. One open issue, #2035, was filed from reading; it is now confirmed by running it, and it reaches further than it says. One new P3. No new P1 or P2.

This is a recheck, not a second full review:

- The diff since `f8801301` was read against each unit's invariants and open findings.
- The registered tests of all units were run on Neo4j and FalkorDB at `26c59bdf`: 3,913 passed, 5 skipped. `92e41e8c` adds only audit files to it.
- The reproduction scripts were run on both databases, on the old code and on the code of 2027-01-01 (`69b040fb`, and `26c59bdf` for S4.1.2 and S4.1.7, whose files changed in between), and their output compared. A few scripts stop early with the same script error on both, after the part that matters.
- Models and embeddings were stand-ins throughout. No real model was used.

## Run or read

Each verdict note ends with what it rests on. Of 432 checks, 158 rest on something run again on 2027-01-01 besides the registered tests. The others rest on reading, on the registered tests, and where the note says so on a run of 2026-12-31. Of 238 open findings, 121 were reproduced on a live database on 2027-01-01 and 2 offline that day; 15 were run on 2026-12-31 and not repeated; 100 rest on reading. Those 100 are P3, except S4.3.7 F01 (P2), which is about missing tests. Each record's scope notes list them by ID. What stayed unread or unrun is under each record's unknowns, mostly files a unit watches but does not own.

## What changed since `f8801301`

- **Erasing an approved suggestion (#2034; S4.1.1, S4.1.8).** Erasing any copy of the approved evidence now erases the suggestion and the other copies. Checked on both databases by erasing the evidence message, its processed copy, the turn, the claim and then the message its reply names, the subject and then that message, a row stored before the fix, and the suggestion itself. No copy of the quote and no current value was left. Another tenant is refused, a client cannot claim a suggestion by naming it in `source` or `session_id`, and a second suggestion with the same quote keeps its own evidence.
- **Counting similar memories (#2020; S4.1.2, S4.2.1, S4.2.2, S4.2.4, S4.4.1).** With automatic deletion switched on, a session memory whose count is unknown used to be deleted in the same pass; it is now kept, while one with a known count is still deleted. That a memory can stay undecided on every pass is known (S3.1.1 F10). It changes none of the findings on removed memories: S4.2.2 F08 and F09 give the same result as before.
- **Recall clean-up (#1963, #2018, #2025, #2027, #2028, #2036; S4.1.3, S4.1.6, S4.1.8).** An option and a switched-off step were removed, notes and limits were added, and neighbour weights are read later. The said-by label and its inputs are unchanged.
- **Lists of recent memories (#2021, #2023; S4.2.2, S4.2.4, S4.2.6).** Erased rows and captured chat messages no longer appear. The conflict and warning reads in these units do not go through that code.
- **A label for replaced memories on a question about the past (#2038; S4.1.2, S4.1.7).** The change adds a label after the admission step. It does not touch the intent mapping or the promotion rules that these units own.
- **A new caller (#1946; S4.1.3).** `structure_proofs.py` uses one path helper from a file this unit owns. It has no part in the evidence rules. The unit's tests and the caller's tests were run again on that commit.
- **No change in behaviour:** S4.3.5 (a log line), S4.4.3 (a new query beside the one it uses) and S4.4.1 (one added test).

## Findings that changed

- **S4.1.8 F02** (X01, P1) is resolved. #1974 is closed.
- **S4.1.8 F13** (X01, P2, #2035) An approval saved between an erase's lookup and its seal leaves its evidence behind. Run on both databases by placing the approval in that gap. For a suggestion that names its subject by mention, the evidence message stays and `recall_memories` and `build_context` return the erased quote. For one that names an entity, the message, the fact and its current value all stay. The issue describes only the first case. The erase reports success in both. Expected: the seal covers episodes, turns and facts that an approval of a target saved before it.
- **S4.1.8 F14** (A15, P3, new) Erasing an evidence message also erases the suggestion it came from, even one that is still waiting for a decision, and the reply names only the message. #2034 lists the silent reply as a known limit for approved suggestions.
- **S4.1.8 F07** (A02, P3) is harder to get out of. After a failed approval, erasing the evidence message used to let the next approval make a fresh one. It now removes the suggestion, so it has to be staged again under another `cluster_id`.
- **Five test-gap findings are closed** because the tests exist now: S4.1.1 F06, S4.1.3 F08, S4.1.4 F06, S4.1.7 F08 and S4.3.2 F14 (all P3). Each was read, and the tests were run. What is still untested is in the note of check A11.
- **Partly closed:** S4.1.2 F07 and S4.2.4 F06 (A11, P3). Their notes say which tests are still missing.

## Corrected verdicts

The records of 2026-12-31 marked 24 checks in these units as `pass` although an open P3 sat on the same check. Every other section counts an open finding as `fail`, so they are `fail` here. Nothing new was found on them; only the verdict was wrong.

- S4.1.2: A08 (F03), A13 (F08)
- S4.1.7: A02 (F06), A14 (F09)
- S4.2.1: A07 (F03), X02 (F06)
- S4.2.2: A01 (F04), A05 (F05), A08 (F07)
- S4.2.3: A04 (F05), X03 (F09)
- S4.2.4: A10 (F07)
- S4.2.5: A08 (F02)
- S4.2.6: A07 (F05)
- S4.3.1: A07 (F03), A15 (F05), X02 (F01)
- S4.3.2: A04 (F01), A07 (F05), A08 (F13)
- S4.3.5: A03 (F07), X02 (F05)
- S4.3.7: A10 (F10), X01 (F14)

Some verdict notes of 2026-12-31 also used a reviewer's own numbering instead of the record's finding IDs. Every note here ends with the right IDs of the findings that are open on that check. The finding lists themselves were correct.

## Wiring

Every entry point of the units was traced again through the diff, and the ones with a script ran on both databases over MCP, REST and the internal routes. None was added, removed or disconnected. `section_audit unwired` lists the same leads for these units as at `f8801301`, and their `unwired_code` entries are carried forward. The new `limit` and `counted_verdict_limit` options of `build_context` reach recall on both the tool and REST (read, not run here; they belong to section 3).

## Units

"Run" counts the checks with something run again besides the registered tests. Each record replaces the one of 2026-12-31 for its unit.

| Unit | Record | Changed files it relies on | Registered tests | Run | Closed | Open |
|---|---|---|---|---|---|---|
| S4.1.1 Candidate staging store and review transitions | `ac9be50d-d7eb-4871-ba3e-f7606d484e09` | `your-data.md`, `candidate_approval.py` | 146 passed, 0 skipped | 9 of 18 | F06 | F07, F08, F09, F12, F13, F14, F15, F16, F17, F18, F19, F20, F21 |
| S4.1.2 PROMOTED ground-truth authority tool | `42f29bf1-713a-458a-bff5-f3245788bfd0` | `assertion_pipeline.py`, `lifecycle_consolidation.py` | 64 passed, 0 skipped | 6 of 18 | none | F02, F03, F06, F07, F08, F09, F10, F11, F12, F13, F14 |
| S4.1.3 Truth vocabulary SSOT | `771fbbfa-43c5-4b83-b68d-721e7967f765` | `recall_service.py` | 66 passed, 0 skipped | 3 of 18 | F08 | F01, F02, F03, F09, F10, F11, F12 |
| S4.1.4 User-tier admission gate and assertion spans | `7e551418-8404-499a-bfd8-9ac77ff23a82` | none | 112 passed, 0 skipped | 12 of 18 | F06 | F01, F08, F09, F10, F11, F12, F13, F14, F15, F16 |
| S4.1.5 get_provenance receipt expansion | `bcbaf952-454b-48ce-85a6-cb75d137c888` | none | 49 passed, 0 skipped | 6 of 18 | none | F02, F04, F05, F06, F07, F08, F09 |
| S4.1.6 Recall result provenance (said-by) | `62752dc8-ae9b-4212-a134-22cdeddf58a0` | `endpoints.md`, `routes_recall.py`, `recall.py`, `context_builder.py`, `recall_pipeline_run.py` | 30 passed, 0 skipped | 6 of 18 | none | F03, F05, F06, F07, F08, F09, F10, F11 |
| S4.1.7 Belief domain substrate | `47c62813-6c4a-4c43-8bf0-2d8e4a5d2698` | `assertion_pipeline.py` | 17 passed, 0 skipped | 4 of 18 | F08 | F01, F06, F09, F10, F11 |
| S4.1.8 Structured candidate approval | `f041ab8f-7ba4-4b80-9c75-4ed37ad88f89` | `endpoints.md`, `episode_lifecycle_twins.py`, `typed_assertion_write_repository.py`, `candidate_approval.py`, `erasure_coordinator.py`, `recall_pipeline_run.py`, `test_erasure_evidence_closure.py` | 647 passed, 3 skipped | 7 of 18 | F02 | F01, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13, F14 |
| S4.2.1 Conflict scan, LLM confirmation and stale auto-resolve | `c7fe4cea-68e8-4f32-a1b0-e37cef3ac45d` | `endpoints.md`, `lifecycle_consolidation.py` | 54 passed, 0 skipped | 9 of 18 | none | F01, F03, F06, F07, F08, F09, F10, F11, F12, F13, F14, F15 |
| S4.2.2 Conflict group state persistence | `cddb6002-8483-4841-8cd8-55382344b5a7` | `memory_queries_overview.py`, `lifecycle_consolidation.py` | 173 passed, 0 skipped | 8 of 18 | none | F03, F04, F05, F06, F07, F08, F09, F10, F11, F12 |
| S4.2.3 Conflict listing and resolution tools | `7ecbe645-6221-4377-88ef-b8f0fd322478` | none | 177 passed, 0 skipped | 10 of 18 | none | F02, F03, F05, F07, F09, F10, F11, F12, F13, F14, F15 |
| S4.2.4 Resolution transaction, listing queries and bridges | `ad89734d-9e10-4db5-8b0d-7054228c5e99` | `memory_queries_overview.py`, `startup_memory_reads.py`, `lifecycle_consolidation.py` | 307 passed, 0 skipped | 9 of 18 | none | F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12 |
| S4.2.5 Review inbox | `90888c66-d087-45aa-91ff-c540e2469ff3` | none | 120 passed, 0 skipped | 3 of 18 | none | F01, F02, F03, F04, F05, F06, F07, F08 |
| S4.2.6 Operator warning acknowledgement | `77459143-b131-4620-a8f8-731c63184496` | `memory_queries_overview.py` | 105 passed, 0 skipped | 4 of 18 | none | F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12 |
| S4.3.1 WorkArtifact lifecycle model and document shape | `8ec8a32e-7412-4c04-9ee8-2dddff818e8c` | none | 178 passed, 1 skipped | 1 of 18 | none | F01, F03, F04, F05, F06, F07, F08, F09, F10, F11 |
| S4.3.2 WorkArtifact registry persistence and lifecycle/link tools | `811bfc9c-439c-4bf8-b5bc-cd1653b785b8` | none | 136 passed, 0 skipped | 7 of 18 | F14 | F01, F02, F05, F07, F08, F09, F10, F12, F13, F15, F16, F17, F18, F19, F20, F21, F22, F23, F24, F25, F26 |
| S4.3.3 Artifact reconciliation planner | `36ad9bf1-c728-489b-b14b-0ef3a5367f2c` | none | 261 passed, 0 skipped | 3 of 18 | none | F03, F04, F05, F06, F07, F09, F10, F11, F12, F13 |
| S4.3.5 Todo persistence, lifecycle and tools | `b0b5b363-163f-4572-8816-ee50bfedb2ec` | `lifecycle_decay.py` | 210 passed, 0 skipped | 8 of 18 | none | F05, F06, F07, F10, F11, F12, F13, F15, F18, F19, F20, F21, F22, F23, F24, F25, F26 |
| S4.3.6 Todo location normalization | `5e3707b9-69c0-46f8-8ab0-a80fe8612446` | none | 214 passed, 0 skipped | 4 of 18 | none | F06, F09, F10 |
| S4.3.7 L4 institutional artifacts | `bc432899-9ddd-4204-a6ef-d0b2ad746aea` | none | 66 passed, 0 skipped | 4 of 18 | none | F01, F05, F06, F08, F09, F10, F12, F13, F14, F15, F16, F17, F18 |
| S4.4.1 Entity merge | `f11f1ea8-aad4-4e33-acca-e01369e39f3b` | `test_consolidation_pair_containment_938.py` | 559 passed, 0 skipped | 14 of 18 | none | F01, F02, F03, F04, F05, F06, F07, F08, F09 |
| S4.4.2 Merge undo | `36d6f4d7-d955-4ce1-87e2-03bb15f3dd29` | none | 366 passed, 0 skipped | 8 of 18 | none | F01, F02, F03, F04, F05, F06 |
| S4.4.3 Entity split and split undo | `9e5f6ce4-6d23-42e1-8df9-a8a6acb05536` | `live_visibility_cypher.py` | 519 passed, 0 skipped | 6 of 18 | none | F01, F02, F03, F04, F05, F06 |
| S4.4.4 Merge proposals, split suggestions and operator review | `ac188004-ac98-4bfa-84b0-6cac8549a4b9` | none | 453 passed, 0 skipped | 7 of 18 | none | F01, F02, F03, F04, F05 |

The units share test files, so the rows add up to more than the total.
