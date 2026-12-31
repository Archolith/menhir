# Section audit: S3.5 (startup lanes, history, timeline, context, beacon, recall and profiles)

Reviewed at `7830a0cc03f40ea5305df82013a86da3a0d09d23` on 2026-12-30. Eleven units, all 18 audit codes.

Result: no P1, 8 P2 and 87 open P3 findings.

P2 fixed during the audit: S3.5.4 F12 (#1904, PR #1906); S3.5.10 F12 (#1903, PR #1906); S3.5.10 F13 (#1905, PR #1906); S3.5.11 F01 (#1907, PR #1909); S3.5.11 F03 (#1908, PR #1913); S3.5.11 F11 (#1916, PR #1917); S3.5.12 F01 (#1910, PR #1912); S3.5.12 F02 (#1911, PRs #1915 and #1918).

P2 still open: none.

An old finding that is still wholly open keeps its ID. Every other old finding is closed; where part of one is left, the remainder has a new ID.

One reviewer at a time read the units. The orchestrator then checked the findings against the code and ran the ones marked 'reproduced offline'. The fixes for #1910, #1911 and #1916 were run on Neo4j and FalkorDB; nothing else was run on a live database.

S3.5.11 F06 (include_superseded) needs the owner's decision, because it is public API.

## S3.5.2 Startup bootstrap handshake

Record `f9f0b981-cee0-47ed-88d8-3293cf44800c`, replaces `8cee7d8d-240d-404a-b7ef-ada5b6bc474c`.

Old findings closed: F01, F02, F03, F04, F05, F06, F08, F09, F10, F11. Still open: F07.

Audit codes with open findings: A02, A04, A07, A08, A10, A11, A15.

- **F07** (A04) The pinned-memory receipt can cover rows the client did not see. Rows are read first and the version after, so a pin changed in between is covered by the receipt without being sent. The version also hashes only the pins' ids, so editing a pin's text or priority does not change it. *Fix:* Read rows and version together, and include the content in the hash or document that edits do not count. (confirmed from code)
- **F12** (A10) The relevant lane reads each memory one at a time. recall_context_memories calls fetch_memory_by_uuid once per hit, up to 50 round trips. *Fix:* Fetch the rows in one query. (confirmed from code)
- **F13** (A07) Startup receipts can grow without limit. reader_id has no length limit and the receipt store has no cap, so one signed-in client can add any number of keys. *Fix:* Limit the length of reader_id and the number of receipts kept. (confirmed from code)
- **F14** (A08) The bootstrap_required message leaves out the namespace. It names only reader_id and workspace. A client using a namespace that follows the text records a receipt for a different slot. *Fix:* Include the namespace in the message. (confirmed from code)
- **F15** (A15) A failed to-do read at startup is silent, and the recent list can come back short. The to-do step swallows every exception and reads up to 200 rows only to count stale ones. The recent list over-reads by three times the limit, so many pinned rows can still leave it short. *Fix:* Log the failure, count in the query, and filter pins in the query. (confirmed from code)
- **F16** (A08) The REST startup route filters its relevant list less than the MCP tool. It does not skip pinned or withheld rows and does not remove rows already in the recent list. *Fix:* Build the lists with one shared helper. (confirmed from code)
- **F17** (A02) The REST startup route cuts relevant results to 7 whatever limit is asked for. It never passes limit_is_explicit, so with rerank on the default cap applies, and it drops recall's note. *Fix:* Pass limit_is_explicit when the caller sets the limit, as routes_recall.py does, and return the note. (confirmed from code)
- **F18** (A08) The REST pinned route returns raw rows. MCP returns clipped items with scope, priority and a lifecycle note, plus operator warnings; REST returns the stored rows and no warnings. *Fix:* Use the same item formatter and return the warnings. (confirmed from code)
- **F19** (A08) Bad arguments are reported as a missing receipt. recall_context_memories checks the receipt, which reads the database, before it validates limit and recent_limit. *Fix:* Validate arguments first. (confirmed from code)
- **F20** (A11) The offline tests check query text, not which startup rows are left out. Hiding rows not yet active and rows being erased is exercised only by the database tests. *Fix:* Add an offline test that names both conditions for the pinned and recent lanes. (confirmed from code)
- Accepted (X02): A caller with no namespace sees pinned and recent rows from every namespace. This is the documented opt-in isolation model; clients pinned to a namespace are held to it on both transports.

Unwired code:

- TEST_ONLY, undecided: `mcp/tools/recall/read_flagged_memories.py#read_flagged_memories`. Searched src: the tool registry uses the Tool class; only tests/test_mcp_server.py imports the module function. Duplicates the tool class's signature. Can go once that test uses the class.
- TEST_ONLY, undecided: `mcp/tools/recall/recall_context_memories.py#recall_context_memories`. Searched src: the tool registry uses the Tool class; only tests/test_mcp_server.py imports the module function. Duplicates the tool class's signature. Can go once that test uses the class.
- TEST_ONLY, undecided: `infrastructure/memory_queries_flagged.py#FlaggedLookupMixin.fetch_flagged_memories`. Searched src: production goes from MemoryGraphAdapter to the backend's _impl method; only database tests call this wrapper. Pass-through wrapper. Can go once the tests use the adapter.
- TEST_ONLY, undecided: `infrastructure/memory_queries_flagged.py#FlaggedLookupMixin.fetch_flagged_pin_counts`. Searched src: production goes from MemoryGraphAdapter to the backend's _impl method; only database tests call this wrapper. Pass-through wrapper. Can go once the tests use the adapter.
- TEST_ONLY, undecided: `infrastructure/memory_queries_flagged.py#FlaggedLookupMixin.fetch_flagged_memory_bootstrap_version`. Searched src: production goes from MemoryGraphAdapter to the backend's _impl method; only database tests call this wrapper. Pass-through wrapper. Can go once the tests use the adapter.
- TEST_ONLY, undecided: `infrastructure/memory_queries_flagged.py#FlaggedLookupMixin.fetch_memory_by_uuid`. Searched src: production goes from MemoryGraphAdapter to the backend's _impl method; only database tests call this wrapper. Pass-through wrapper. Can go once the tests use the adapter.
- BENCH_ONLY, undecided: `domain/structural_memory.py#STRUCTURE_ROLES`. Searched src: no reference. Only scripts/migrate_flagged_bootstrap_scope.py and its manifest script use it. Goes with those one-time migration scripts. (A constant or re-export, so it is listed here and not in the record.)

Not established:

- Neo4j and FalkorDB may order pinned and recent rows differently when a stored date is not in the usual UTC form; no data was checked.

## S3.5.3 recall_history tool

Record `af8c827a-3d6e-49cf-8bba-9222fecd445c`, replaces `71cac7bb-5579-4191-80dd-5fd7f4a87593`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F10. Still open: F09.

Audit codes with open findings: A08, A10, A11, A13, A15, X03.

- **F09** (X03) History search has no bound for episodes dated in the future. recall_history applies no valid_at or activation_pending check, so a future-dated episode is returned like any other. *Fix:* Apply the same start-time bound as the startup lanes, or say in the tool text that future-dated rows are included. (confirmed from code)
- **F11** (A15) History drops match scores and cuts long text without saying so. The tool removes the similarity and rank, and content over 4,000 characters ends in '...' with no field that marks the cut. *Fix:* Return a truncated flag, and document that scores are left out. (confirmed from code)
- **F12** (A10) Query logging writes to SQLite on the event loop. render_recall_json writes the log row inline. Only when recall query logging is switched on. *Fix:* Move the write to a thread, as build_context does. (confirmed from code)
- **F13** (A13) The tool text does not say that history covers source messages only. It searches stored messages. Replaced facts and conflicts are never read, and 'retired' refers to the message, not to a fact. *Fix:* Say so in the tool description and point to recall_timeline. (confirmed from code)
- **F14** (A13) 'Oldest first' means the best matches, sorted by date. The best N by similarity are picked first and sorted after, so the oldest matching message can be missing. *Fix:* Say so in the tool description. (confirmed from code)
- **F15** (A08) An empty namespace and a blank one mean different things. '' searches every namespace the caller may see; '   ' searches only the default one. *Fix:* Treat both the same, or document it. (confirmed from code)
- **F16** (A08) A direct caller passing an infinite or missing limit gets a raw Python error. int(limit) raises OverflowError or TypeError. The MCP tool and REST check the value first, so only in-process callers are affected. *Fix:* Validate in run_recall_history. (confirmed from code)
- **F17** (A11) No offline test covers the erase fence or namespace scope of history. The test stub skips both; only the database tests exercise them. *Fix:* Assert that both conditions are in the query text. (confirmed from code)

Unwired code:

- ORPHANED, remove: `mcp/tools/recall/recall_history.py#recall_history`. Searched src, tests and scripts: every importer takes RecallHistoryTool. It repeats the tool class's execute and can drift from it.

Not established:

- Whether approximate vector search on Neo4j can pick a different top N from FalkorDB's scan was not measured.

## S3.5.4 recall_timeline

Record `629327fd-7eb5-46c1-ad98-34b9917bc73d`, replaces `419cb248-5e1a-4c66-911f-30550417acb0`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F10, F11. Still open: F09.

Audit codes with open findings: A02, A10, A11, A15, X02, X03.

- **F09** (A10) Timeline reads value histories and anchors one at a time. Up to 10 histories are read in turn with several queries each, and query mode tries up to 20 anchors one by one. A history's total and its page come from two queries, so a write between them gives a stale total. *Fix:* Read histories together, and take the total and page from one query. (confirmed from code)
- **F12** (P2, A08) The REST timeline dropped the retired label. RecallTimelineEntryResponse had no retired field, so a REST caller saw replaced memories as ordinary live ones. *Fix:* Fixed by adding the field. (fixed: #1904, PR #1906)
- **F13** (X03) Value histories never say whether a date is world time or recorded time. timeline_service.py sets time_basis to None, although the repository returns it for each entry. *Fix:* Pass the stored time_basis through. (confirmed from code)
- **F14** (A02) An empty timeline page does not say that the other direction has rows. Cursors are built only when the page has entries, so 'nothing before this date' looks the same as 'nothing at all'. *Fix:* Check the other side when the page is empty, or return a note. (confirmed from code)
- **F15** (A02) An entry silently keeps at most 20 facts. The query cuts the list at 20 with no marker, and facts with the same start time have no fixed order, so the ones kept can vary. *Fix:* Add a second sort key and a marker when facts were cut. (confirmed from code)
- **F16** (A15) Timeline failures are not logged. timeline_service.py has no logger, and the routes turn a ValueError into a client error without logging it. *Fix:* Log unexpected failures. (confirmed from code)
- **F17** (A11) No database test covers the timeline's erase fence or duplicate ids in two namespaces. The fence is only checked as query text, and the FalkorDB timeline pages have almost no database coverage. *Fix:* Add both cases to a two-engine test. (confirmed from code)
- **F18** (X02) Timeline and recall read a different scope when no namespace is given. Timeline returns value histories from every namespace; recall reads only the default one. *Fix:* Use one rule. Same cause as the S3.5.5 finding on timeline history scope. (confirmed from code)

Unwired code:

- ORPHANED, remove: `mcp/tools/recall/recall_timeline.py#recall_timeline`. Searched src and tests: only RecallTimelineTool is imported, and registration uses its endpoint method. Its argument docs never reach clients; move them to the endpoint first.
- TEST_ONLY, undecided: `domain/timeline.py#decode_cursor`. Searched src: only its definition and a docstring mention. Kept as the two-value form of the cursor contract; only tests/test_recall_timeline.py uses it.

Not established:

- Neo4j and FalkorDB may spell the same time differently (Z against +00:00) in entries and cursors; not run on databases.
- Some boundary forms Python accepts, such as an hour-only time, may be refused by Neo4j's datetime(); not run.
- Timeline text is shortened before the secret scrub, so a credential cut in half in an old row might not be recognised; not reproduced.

## S3.5.5 RecallService facade

Record `741880fb-0186-4296-89d1-aeee2e23c27e`, replaces `30bc65d0-22b9-424b-8ab6-0d718e39a649`.

Old findings closed: F01, F02, F04, F05, F06, F07, F08. Still open: F03.

Audit codes with open findings: A02, A04, A12, A15, X02.

- **F03** (A02) With rerank off, leading values are not protected and verdicts are not pruned. The branch without a rerank score takes the first rows as they are. Leading values rank first anyway, so they survive in practice; with more leading values than the limit, a verdict stays in the answer without its row. Nothing tells the caller that the rerank model was not loaded. *Fix:* Use the same cut and pruning in both branches, and add a note when rerank is unavailable. (reproduced offline)
- **F09** (X02) Inferred self facts are not labelled when no namespace is given. label_and_collapse_self_tiers is skipped for a call without a namespace (#1499). *Fix:* Tracked in #1499. (confirmed from code)
- **F10** (X02) Timeline still reads value history from every scope when no namespace is given. Recall limits such calls to the default scope; timeline_service.py keeps rows of every scope. *Fix:* Use the same scope rule in both. (confirmed from code)
- **F11** (A04) rerank_model_dir is read without the lock that guards it. The model is loaded under a lock, but the directory is read outside it, so a reader can see the old value. *Fix:* Read it under the lock. (confirmed from code)
- **F12** (A15) Some recall steps hide programming errors. Several broad exception handlers turn any error into a smaller result; only some of them tell the caller. *Fix:* Let programming errors through, and add a note for the rest. (confirmed from code)
- **F13** (A12) recall_support.py re-exports about 60 names nothing imports. The list includes standard-library modules, and several imports exist only to feed it. *Fix:* Remove the names with no importer. (confirmed from code)
- **F14** (X02) A blank namespace gets results but no preference labels. Recall resolves '   ' to the default namespace; the preference lookup uses the text as given and finds nothing. *Fix:* Pass the resolved namespace to label_preferences. (confirmed from code)
- **F15** (A12) _rehydration_tasks can be passed to the constructor. It is internal state, but the field is an init argument, so two services could share one set. *Fix:* Mark it init=False. (confirmed from code)

Unwired code:

- TEST_ONLY, undecided: `services/recall_service.py#FILE_LINKED_BASELINE_SIMILARITY`. Re-exported here; src imports it from its own module and only tests import it from recall_service. Can go once the tests import from the owning module. (A constant or re-export, so it is listed here and not in the record.)
- TEST_ONLY, undecided: `services/recall_service.py#_blend_oracle_order`. Re-exported here; src imports it from its own module and only tests import it from recall_service. Can go once the tests import from the owning module. (A constant or re-export, so it is listed here and not in the record.)
- TEST_ONLY, undecided: `services/recall_service.py#_build_temporal_facts`. Re-exported here; src imports it from its own module and only tests import it from recall_service. Can go once the tests import from the owning module. (A constant or re-export, so it is listed here and not in the record.)
- TEST_ONLY, undecided: `services/recall_service.py#_filter_to_current_beliefs`. Re-exported here; src imports it from its own module and only tests import it from recall_service. Can go once the tests import from the owning module. (A constant or re-export, so it is listed here and not in the record.)
- TEST_ONLY, undecided: `services/recall_service.py#_oracle_similarity`. Re-exported here; src imports it from its own module and only tests import it from recall_service. Can go once the tests import from the owning module. (A constant or re-export, so it is listed here and not in the record.)

Not established:

- Whether label_preferences receives its arguments unchanged is not asserted by a test that was read in full.

## S3.5.6 Beacon evidence

Record `adc1f1fc-5562-493e-8b98-942ec3353ad8`, replaces `199c01e4-c681-4f7f-bf25-5f16283ae530`.

Old findings closed: F01, F02, F04, F05, F06, F07, F08, F09, F10. Still open: F03.

Audit codes with open findings: A02, A05, A06, A07, A08, A12, A15.

- **F03** (A08) A remote client pinned to a namespace cannot use query_structure or beacon evidence. The route refuses with 403 because query_structure is not on the list of operations pinned clients may call. It fails closed. *Fix:* Decide whether structure reads are allowed for pinned clients, and document it either way. (confirmed from code)
- **F11** (A05) A crashed writer's registration blocks evidence until someone clears it. The refusal names the writer and its age, but never expires it; that is deliberate. *Fix:* Say in the refusal how to clear it. (confirmed from code)
- **F12** (A02) Two rare repository address spellings are read wrongly. ssh://host//org/repo keeps a double slash, and github.com:org/repo without a user loses the host. *Fix:* Handle both, in step with Beacon's own rule. (reproduced offline)
- **F13** (A07) Menhir's own git calls receive the whole process environment. run_git_strict removes only GIT_* variables, and git status can run a filter set in the repository's own config. That needs someone who already controls the checkout. *Fix:* Use the same allowlisted environment as the Beacon child process. (confirmed from code)
- **F14** (A15) Evidence silently stops at 32 documents and 256 files. Nothing in the document says rows were left out; the entity totals still show the full number. *Fix:* Add a truncated marker or counts of what was left out. (confirmed from code)
- **F15** (A06) Documents with the same path have no fixed order. They are ordered by name only, so equal names can swap places between runs or databases. *Fix:* Add the id as a last sort key. (confirmed from code)
- **F16** (A06) The edge count includes nodes the evidence leaves out. Entity counts exclude ingested documents and removed files; edge counts do not. *Fix:* Apply the same exclusion to edges. (confirmed from code)
- **F17** (A12) The git timeout shown in the error is a separate constant. _GIT_TIMEOUT_SECONDS is only printed; the real limit lives in git_binding.py. *Fix:* Use one constant. (confirmed from code)
- Accepted (A10): Each generation scans the checkout twice. The second scan is the freshness check just before publishing.

Unwired code:

- TEST_ONLY, undecided: `services/beacon_evidence.py#dump_evidence`. Searched src and scripts: no caller. Deliberately left out of __all__ (see CHANGELOG.md). Used by tests to print the document.
- ORPHANED, undecided: `mcp/tools/ops/get_beacon_evidence.py#get_beacon_evidence`. Searched src and tests: registration uses the tool class's endpoint method. Same pattern as the other tool modules; decide for all of them together.

Not established:

- Whether Beacon's reader accepts the background_errors key Menhir adds when warnings are waiting was not checked.

## S3.5.7 Beacon subprocess boundary and publication

Record `81eb0f30-78ad-4b16-9189-7d8cb68871e0`, replaces `b4904621-b81b-4b5d-921e-552412c75928`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09. Still open: none.

Audit codes with open findings: A05, A07, A08, A10, A12.

- **F10** (A07) Part of a password containing @ can appear in the refusal message. The address redaction stops at the first @. Shown only in the operator's own terminal, and only if the @ was not encoded. *Fix:* Redact up to the last @ before the host. (reproduced offline)
- **F11** (A10) Beacon's output is held in memory before its size is checked. The 1 MiB limit applies after the process ends, so a faulty interpreter can write for up to 120 seconds. *Fix:* Read with a limit and stop the process when it is passed. (confirmed from code)
- **F12** (A05) A killed run leaves its lock behind with no way to recover. Later runs refuse and name the process id, but do not check whether it is alive or say what to delete. An interrupt just after the lock is taken has the same effect. *Fix:* Check the process id, or say in the message that the lock file can be deleted. (confirmed from code)
- **F13** (A05) A published manifest can be lost in a power cut. The file is flushed to disk but its folder is not, so the rename may not survive. *Fix:* Flush the folder where the system supports it. (confirmed from code)
- **F14** (A08) The Beacon process inherits the terminal's input. An interpreter that reads input would wait until the timeout. *Fix:* Pass stdin=subprocess.DEVNULL. (confirmed from code)
- **F15** (A08) A missing working folder is reported as a missing interpreter. Both raise the same Python error and _run gives one message for them. *Fix:* Check the folder first. (confirmed from code)
- **F16** (A08) First publication fails on drives without hard links. os.link is required for a new file; refresh uses os.replace and works. *Fix:* Document it, or fall back to an exclusive create. (confirmed from code)
- **F17** (A12) Manifest file names are repeated in the scanner. beacon_publication.py and project_scanner_core.py each hold them, and no test ties them together. *Fix:* Share the constants. (confirmed from code)

Unwired code: none found.

Not established:

- A Beacon that lists only --memory-evidence would pass the probe and fail at build; no such version was found or tried.
- Whether git started by Beacon can delay the timeout on Windows was not tested.

## S3.5.8 Beacon generation and CLI

Record `dd6e8a0e-9886-4d75-8fd5-42b8abfc9ed9`, replaces `39bb0261-da2a-4f4a-a3ec-8bc02c4597fb`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08. Still open: none.

Audit codes with open findings: A08, A10, A11, A12, A13, A15.

- **F09** (A10) A wrong --refresh choice is reported only after all the work is done. Whether the target exists is checked at publication, after the scan and the Beacon build. *Fix:* Check it in the preflight as well. (confirmed from code)
- **F10** (A15) A refresh that changed nothing still prints 'refreshed'. Identical content is detected and not written, but the result does not say so. *Fix:* Report it as unchanged. (confirmed from code)
- **F11** (A08) Exit code 2 means both a refusal and a wrong command line. The command-line library uses 2 for usage errors too. *Fix:* Use another code for refusals. (confirmed from code)
- **F12** (A15) An unexpected ValueError is shown as a normal refusal. The handler catches ValueError in general, so a bug inside the scan or build loses its traceback. *Fix:* Catch only the specific error classes. (confirmed from code)
- **F13** (A15) Log lines can appear before the one-line refusal. configure_logging writes warnings to stderr and also creates log files. *Fix:* Document it, or keep warnings out of stderr for this command. (confirmed from code)
- **F14** (A13) The guide says at least one indexed document is required. Menhir does not check for one. Whether Beacon refuses was not checked. *Fix:* Correct the guide or add the check. (confirmed from code)
- **F15** (A12) The digest format rule is written twice. beacon_generation.py and beacon_publication.py each check for 64 lowercase hex characters. *Fix:* Share one check, and accept upper case. (confirmed from code)
- **F16** (A11) No test opens a real database through this command. The command tests replace the reader, and the end-to-end tests run only when a Beacon interpreter is set, as CI does. *Fix:* Add one two-engine test of the reader. (confirmed from code)

Unwired code: none found.

Not established:

- Beacon runs its own git in the checkout; whether it hardens those calls is outside this repository.

## S3.5.9 Opt-in recall query log

Record `09d139f0-73bb-4a50-9c3e-820532108b8e`, replaces `120b482f-bc06-456a-b8e2-c49426d53912`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10. Still open: none.

Audit codes with open findings: A02, A10, A12, A13, A15, X01.

- **F11** (A13) The privacy guide does not say what MENHIR_SECRET_POLICY=refuse does to the query log. The recall still runs and the logged query is redacted. *Fix:* Add a sentence to docs/your-data.md. (confirmed from code)
- **F12** (A15) A failed query-log write is invisible at the normal log level. Both writers log the failure at debug level, so a full or read-only file goes unnoticed. *Fix:* Warn on the first failure. (confirmed from code)
- **F13** (A02) Logged build_context rows have no limit or preset. The tool passes only the namespace. *Fix:* Pass both. (confirmed from code)
- **F14** (A12) The logging rules exist in two copies. The MCP and REST helpers repeat the settings check, session lookup and redaction choice. *Fix:* Use one helper. (confirmed from code)
- **F15** (X01) A recall running while its namespace is erased can leave its query text behind. The purge boundary is fixed when the namespace is sealed and recall does not check for an erase in progress. Only with query logging on and MENHIR_PRIVACY_REDACT off; the 90-day clean-up still removes the row. *Fix:* Refuse or skip the log write for a namespace being erased. (confirmed from code)
- **F16** (A10) Settings are read again on every recall before the opt-in check. This lets the switch take effect without a restart, but costs work even when logging is off. *Fix:* Read the one switch first. (confirmed from code)
- Accepted (A07): The query's hash is kept even when the text is not. A short query could be confirmed by hashing guesses. docs/your-data.md discloses it.

Unwired code: none found.

Not established:

- When the telemetry queue is full the row is written on the event loop; the delay was not measured.

## S3.5.10 Token-budgeted context packing

Record `d7d8bc95-1033-41ca-a7b4-326bad856530`, replaces `06e24db6-921b-45f8-b528-bb36ff69a8e6`.

Old findings closed: F02, F03, F04, F05, F06, F07, F08, F09, F10, F11. Still open: F01.

Audit codes with open findings: A02, A06, A08, A09, A10, A11, A15.

- **F01** (A02) One verdict that does not fit drops every later, smaller verdict. The authority loop stops at the first block over budget, while memories and sources skip it and go on. The result is marked truncated. Also listed in #1290. *Fix:* Continue instead of break, with a test for the order. (confirmed from code)
- **F12** (P2, A02) A memory containing a tokenizer control string made build_context fail. Text such as <|endoftext|> made the token counter raise, and nothing caught it, so the whole call failed. *Fix:* Fixed by counting such text as ordinary text. (fixed: #1903, PR #1906)
- **F13** (P2, A14) Two memories stating different values were merged into one. Texts sharing more than 80% of their words were merged even when a day, number or name differed, and the higher score won. *Fix:* Fixed: both are kept when they state different values. (fixed: #1905, PR #1906)
- **F14** (A06) Merging near-duplicates depends on their order. A memory joins the first kept entry it matches. When a better one replaces that entry, it is not compared with the other kept ones. *Fix:* Compare the replacement with the remaining entries. (confirmed from code)
- **F15** (A10) Packing counts the same text again and again. Every offered block recounts the whole text so far, source memories are rendered again, and the full pack can run several times to fit labels. All of it runs on the event loop. The cost was not measured. *Fix:* Keep a running count, or move packing to a thread. (confirmed from code)
- **F16** (A09) MENHIR_FRONTIER_SHADOW has no effect on build_context. The context builder never asks recall for a trace, and the shadow comparison is only recorded in one. *Fix:* Document it as recall only, or request the trace. (confirmed from code)
- **F17** (A08) The token budget is checked only at the public edges, with two different defaults. The service and the hook route accept any number, and the default is 4000 in some layers and 2000 in others. *Fix:* Validate in the service and share one default. (confirmed from code)
- **F18** (A15) REST callers cannot tell a failed search except by reading the text. ContextResult has no search_error field; the failure appears only as a sentence in the context. *Fix:* Add the field to the result and the REST response. (confirmed from code)
- **F19** (A15) Some trims do not set truncated. At most three to-dos are included and each is cut to 80 characters, without setting the flag. *Fix:* Document that truncated covers the token budget only, or set it here too. (confirmed from code)
- **F20** (A11) No test covers a verdict that does not fit the budget. Only the order of verdicts is tested, not what happens to later ones when one is too large. *Fix:* Add it with the fix for the verdict loop. (confirmed from code)
- Accepted (A08): MCP adds a time header, warnings and a footer outside the token budget. The returned text is larger than max_tokens by design; REST returns the context alone.

Unwired code:

- ORPHANED, remove: `mcp/tools/recall/build_context.py#build_context`. Searched src and tests: only BuildContextTool is imported, and registration uses its endpoint method. It holds a second copy of the argument docs that can drift.

Not established:

- When labels are dropped to fit the budget, truncated may stay false; read from code, not run.
- Whether to-do text is scrubbed before it is counted was not settled; the finished context is scrubbed on every route.

## S3.5.11 Ranked-recall coordinator and policies

Record `79ca6298-9440-4ad1-b06b-17bc1a04cdda`, the first for this unit.

Audit codes with open findings: A02, A05, A08, A09, A11, A13, A15.

- **F01** (P2, A02) Recall about one person added another person's value history. The history lane did not check whose value it was, so 'how many coins do I have' could return Bob's past values. *Fix:* Fixed with the same subject rule as the current-value lane. (fixed: #1907, PR #1909)
- **F02** (A02) 'My sister's ...' is taken to mean the user. The subject resolver matches 'my' to the user and does not map the family word to the named person, so that person's values and history are left out. *Fix:* Resolve the family word before 'my' in replaced_value_match.py. (confirmed from code)
- **F03** (P2, A14) A confirmed fact about the user can hide a different inferred one. Facts sharing more than 80% of their words are treated as the same, so 'is allergic' hides 'is not allergic' and rent 1200 hides 1500. The confirmed fact is then marked as backed up by the one it hid. *Fix:* Keep both when they state different values, as build_context does since #1906. (fixed: #1908, PR #1913)
- **F04** (A15) Several recall steps fail without telling the caller. Failures in file context, temporal facts, provenance, stale-anchor labels and access updates are only logged. The stale-anchor steps also hide programming errors. *Fix:* Add a note for each step, and let programming errors through as the provenance step does. (confirmed from code)
- **F05** (A05) One failed metadata read fails the whole recall. fetch_candidate_metadata has no error handling. It also reads without a namespace; rows outside it are dropped afterwards. *Fix:* Pass the namespace and return a degraded answer on failure. (confirmed from code)
- **F06** (A09) include_superseded is accepted and does nothing. The code behind it was removed in 9e4bacb3f. The REST description still promises replaced View versions. *Fix:* Remove the parameter or document that it has no effect (public API, needs a decision). (confirmed from code)
- **F07** (A02) The stale-anchor check ignores a project worked out from the file path. It gets the project the caller typed, not the resolved one that ranking uses. *Fix:* Pass resolved_file_context_project. (confirmed from code)
- **F08** (A08) Two parts of the recall answer are not bounded by the limit. authority_layer can hold about 20 verdicts whatever the limit, and an in-process caller that does not mark its limit as explicit can ask for more than 50. *Fix:* Bound both, or document them. (confirmed from code)
- **F09** (A13) Two comments in domain/recall.py are out of date. The verdict kind comment leaves out 'history', and the weights comment sits above the wrong constant. *Fix:* Correct both. (confirmed from code)
- **F10** (A11) The subject rule for value history has untested cases. No test covers inferred facts about the user, names of several words, family words, or a failure in the lane. *Fix:* Add them with the resolver fix. (confirmed from code)
- **F11** (P2, A14) Nothing was current between learning of a future change and the change itself. After 'moving to Rome on March 1' recall labelled 'lives in Paris' superseded at once and Rome future. *Fix:* Keep the old fact current until the change date. (fixed: #1916, PR #1917)

Unwired code:

- SHADOW, undecided: `services/recall_pipeline_run.py#_facet_shadow_from_active`. Reached only when enable_facet_shadow is set; it defaults to False and no setting turns it on. Goes with the facet lane decision in #348.

Not established:

- Whether one memory can appear twice in the ranked list, and so exceed the limit, was not settled.
- Unused imports in recall_policies.py and recall_pipeline_run.py were not checked.

## S3.5.12 Entity profiles

Record `4a6f5d3b-44d8-4eed-b9e5-f1d118dd4e7c`, the first for this unit.

Audit codes with open findings: A08, A10, A13, A14, A15.

- **F01** (P2, A02) Filtering entities by kind always returned nothing. Kinds are stored in lowercase, but the filter used the capitalised name the API accepts. Only with MENHIR_ENTITY_TYPES on. *Fix:* Fixed by comparing in lowercase. (fixed: #1910, PR #1912)
- **F02** (P2, A14) An entity profile shows facts that have not started yet as current. is_live does not check valid_at, so 'lives in Rome from March' is listed as current beside 'lives in Paris'. Recall leaves such facts out. *Fix:* Check the start time, and decide whether to list these facts separately. (fixed: #1911, PRs #1915 and #1918)
- **F03** (A14) The short profile line drops a value's scope and unit. 'watched = 12; watched = 3' reads as a contradiction when the two have different scopes. Only when profiles in recall are switched on. *Fix:* Carry both into the line. (reproduced offline)
- **F04** (A15) The short profile does not say when it is incomplete. The full profile marks cut facts and names; the short one drops the marks. Only when profiles in recall are switched on. *Fix:* Add a partial marker. (reproduced offline)
- **F05** (A15) The full profile ignores the marker for cut mention rows. fetch_mention_bands reports when it stopped at its limit, and the service does not use it. *Fix:* Include it in truncated. (confirmed from code)
- **F06** (A13) The list_entities description is wrong about the last page. It says next_cursor is absent; it is returned as null. *Fix:* Correct the description. (confirmed from code)
- **F07** (A10) A profile reads every fact of an entity before applying its limit. A heavily linked entity pays for all of them on each call. Not measured. *Fix:* Limit per node in the query, after measuring. (confirmed from code)
- **F08** (A08) The kind accepted by list_entities differs from the kind it returns. The filter takes 'Person' and the rows say 'person', so a returned kind cannot be used as a filter. *Fix:* Accept either spelling. (confirmed from code)
- **F09** (A10) The fact limit can cut a fact that is still current before one that has not started. The query puts facts without an end first, so a fact held until its change date sorts after every other live fact and after its own replacement. Only for an entity with more facts than the limit. *Fix:* Order facts still held before upcoming ones. (confirmed from code)
- **F10** (A14) If a planned change is withdrawn before it starts, nothing is current after its date. The old fact keeps the end date the withdrawn replacement gave it. Recall behaves the same. *Fix:* Restore the old fact's end when its replacement is withdrawn first. (confirmed from code)

Unwired code:

- UNWIRED, undecided: `infrastructure/memory_queries_provenance.py#MemoryProvenanceMixin.fetch_candidate_fact_edges`. Searched src: only the adapter and backend forwarding methods. Written for a context-composition plan that is archived. Decide with the archived plan; tests still cover it.
- TEST_ONLY, undecided: `infrastructure/memory_queries_provenance.py#MemoryProvenanceMixin.find_entities_by_relation_said`. Searched src: forwarding methods and a comment only. Two database test files call it. Subject binding by relation uses its own query; confirm before removing.

Not established:

- A profile asked for without a namespace may use the default namespace's user for an entity in another one; read from code, not run.
- Five or more retired entities with the same name may hide the visible one from a lookup by name; not run.
- A current mention folded into a past fact may lose its current mark; not run.
- Erasure, namespace and effective-time behaviour was read in the queries but not run on a database.
