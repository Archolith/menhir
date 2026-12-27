## 2026-12-25 - v0.4.0: erases that survive crashes and retries, an embedded FalkorDBLite backend, a people registry and project sync

FalkorDBLite, the people registry and project sync are off until you turn them on. FalkorDBLite needs the `falkor` extra and does not run on native Windows.

Before upgrading from 0.3.22:

- Stop every server on the older version, then back up the graph database and the state directory (default `~/.menhir`). Older versions ignore the new erase records and can open fences that are still held.
- Do not try to finish an unfinished namespace erase or reset on 0.3.22. Its replay (`MENHIR_SAGA_RECONCILE_STARTUP_MODE=live`) deletes everything now in the namespace, including memories stored since. Upgrade first; 0.4.0 sets such an erase aside for review instead.
- Replace blank settings with `false`. `X=` now means "not set", so a feature you turned off that way comes back on, including some that call a paid model.
- If a client policy file lists tools one by one (version 1 or 2), add `add_preference`, `erase_status`, `get_entity_profile`, `host_repository`, `list_entities`, `list_hosted_repositories`, `review_merge`, `review_split` and `unhost_repository`, and remove `rate_recall`, which is gone, or the server refuses to start. A version 3 policy also stops the server if `rate_recall` is in its `allow` or `deny` list, and gets `add_preference` and `erase_status` only once it is re-pinned to profile catalog 10. In both cases remove `rate_recall` by hand first, then run `python scripts/update_client_policy.py <policy> --out <new policy>` (add `--profile-catalog 10` for a version 3 policy) from a 0.4.0 source checkout with `PYTHONPATH=src` set: run against an older installed Menhir, it computes the old catalog and can add `rate_recall` back. Without `--out` it is a dry run. Deploy the new policy and set `MENHIR_CLIENT_POLICY_DIGEST` to the digest it prints. Keep the old policy and digest, which a rollback needs.
- Update remote scan clients with the server: it refuses a scan from an older scanner (this release's scanner version is 24).
- Some old text is cleared for good after the upgrade, so export anything you still need from it first:
  - recall-history rows that never recorded a namespace lose their query text;
  - details already saved in the consolidation and recall audit logs are cleared at the first start (#942);
  - the old `payload_preview` and `error` text of MCP call-log rows that no erase can reach is cleared at the first start, including rows accepted earlier with a waiver (#894);
  - saved Recall Lab and Extraction Lab runs are deleted at the first start, and names on old View repair receipts are blanked at every normal start (#895);
  - history rows about items that are gone from the graph and never recorded a namespace lose their text at the first start a day or more after the upgrade (#895);
  - failure records saved before the upgrade lose their error text, reply previews and tracebacks at the first memory erase in any namespace, unless their message is known to live in another one (#895).

After upgrading:

- Run `menhir saga list --state PREPARED` and `menhir saga list --state NEEDS_REVIEW` to find unfinished erases. Menhir retries `PREPARED` ones itself: it finishes a single-memory erase and moves an old namespace erase to review. A namespace whose erase is in review refuses writes that derive from stored memories until you finish it.
- `menhir saga complete-erasure OP_ID --by NAME` shows what finishing one would delete. Adding `--apply` runs it. A namespace erase left by 0.3.22 also needs `--include-newer`, which deletes everything now in the namespace, so save what you want to keep first. A reset left by 0.3.22 finishes as an erase: later writes that reuse its old retry keys are refused.
- `menhir erasure-blank-views` previews the Views that older erases retired but left with their text; `--apply` blanks them permanently. It cannot find an older version that is not linked to an erased View.
- Each local project is rescanned once. On Neo4j, saving the first index of a large project into a new database could stall for minutes; it now takes seconds (#1700).
- Counting reads each install's stored turns once more, which uses model calls in proportion to history; counts can change while it runs.
- An existing FalkorDBLite store builds a search index at its first normal start; until then a candidate-readonly start refuses it. A store written before this release can hold an entity stored twice under one uuid, which this release does not repair; `MATCH (n:Entity) WITH n.uuid AS uuid, count(n) AS copies WHERE copies > 1 RETURN uuid, copies` finds them (#1633).
- A local scan keeps up to 100,000 files and 100,000 functions; a remote client still sends at most 5,000 files and 20,000 functions. For a large project the server fills in the remaining functions in the background (`MENHIR_STRUCTURE_FILL_ENABLED=false` turns that off), and each project folder gets a `scan-memory` SQLite file in the state directory, about 190 MB for a project the size of Linux (#1487).
- `scripts/accept_erasure_residue.py` now needs `--column table.column` for each column it accepts; `resolve_conflict` refuses a group that spans namespaces unless the call names one; `POST /api/recall` answers 422 for a query over 8,000 characters.
- 0.4.0 installs a Neo4j Python driver older than 6.4, and downgrades a newer one. Drivers 6.4.0 and 6.4.1, which a fresh install of 0.3.22 can pick up, can hang a request forever when several writes run at once (#1704).

What an erase still leaves behind is listed in `docs/your-data.md`.

- `pyproject.toml`, `uv.lock`, `sbom.json`, `README.md`, `docs/governance.md`, `docs/post-install.md`, `docs/model-governance.md`: version 0.4.0. The version bump changes no dependency; the Neo4j driver limit is in the step above.

## 2026-12-27 - Safer setup updates to dotenv files (#1204)

- Multiline quoted values are updated in place instead of being split or duplicated.
- Values containing literal `${...}` interpolation are rejected before the file is written.
- Earlier duplicate entries referenced by an intervening `${KEY}` interpolation are preserved.
- Bare keys are distinguished from explicit empty values, so `KEY=` is written for an empty value.
- All updates are validated and planned before anything is written to disk.

## 2026-12-27 - FalkorDB fence writes are all or nothing

- On FalkorDB an error part way through no longer leaves an episode marked READY without its receipt, or a fence claimed or released in some namespaces and not others.
- A seal, release or epoch bump now updates every affected namespace or none of them.
- A memory release still skips a namespace that no longer lists the operation.

## 2026-12-27 - Opening and closing the graph store on FalkorDB (#1319, #1496, #1498)

- In FalkorDB mode, opening the graph store with a database, user, password or any extra argument now raises an error naming them instead of ignoring them.
- Opening the graph store without settings or a full set of connection arguments now raises a clear error naming the missing ones instead of an AttributeError.
- Commands that will not retry (serve preflight, beacon, artifacts, turn capture, explorer and hooks) release the FalkorDB lock and server even when the final save fails; server startup, hooks and turn capture also release it when setup fails after the store was opened. The save error is still raised or logged.
- Normal server shutdown releases the FalkorDB lock and server too, even when the final save fails.
- The saga and erasure-backfill commands release the graph store when they finish.
- Closing the graph store now really stops the FalkorDB server, which used to keep running when other connections were open.

## 2026-12-27 - Cancelling a FalkorDB publish, and write limits

- In FalkorDB, cancelling a memory publish while Menhir is still waiting to learn whether the
  write took effect now cancels the caller. It used to be reported as an "outcome unknown"
  error.
- In FalkorDB, deleting expired session memories or entities now runs under the same 30
  second write time limit as other guarded writes. A write stopped by the limit is undone in
  full and reported as an error. A write waiting behind a long one can use up its limit while
  it waits.
- In both FalkorDB and Neo4j, writes that refresh or replace the source history of stored facts
  now run under the same 30 second write time limit (on Neo4j, only when they are not part of a
  larger transaction).

## 2026-12-27 - FalkorDB recall scores match Neo4j

- On FalkorDB, recall no longer drops matching saved values because their similarity score was measured on a different scale from Neo4j. The same minimum similarity setting now means the same thing on either database.
- Similarity scores shown for past messages on FalkorDB now match Neo4j. Their order is unchanged.
- If you set `MENHIR_PERSONAL_MEMORY_SCALAR_VERDICT_MIN_SIMILARITY` to suit FalkorDB's old scores, convert it: the new value is (1 + old value) / 2.

## 2026-12-27 - FalkorDB writes are all or nothing

- In FalkorDB mode, a new todo, a new or registered work artifact, and the cleanup of a leftover duplicate memory are now saved completely or not at all, even if the write fails or the process stops part way.
- In FalkorDB mode, a duplicate memory whose processing finished is now treated as finished even when nothing is linked to it or a leftover processing status is still set, so it and the link to it are kept.

## 2026-12-27 - FalkorDB: an ingest no longer brings back a fact that ended or was deleted

- An ingest that loaded a fact before another writer ended or deleted it could save its old copy
  over the change on FalkorDB: the fact became current again, or came back. FalkorDB now keeps the
  end of an expired fact and never recreates a deleted one, as Neo4j already did (#258).
  The rest of the episode is saved as usual.
- `MENHIR_FACT_ENDED_BY` is documented as Neo4j only; on FalkorDB it logs a warning and records
  nothing.
- Updates `archolith-graphiti-core` to the release that has the FalkorDB save rules this needs.

## 2026-12-27 - FalkorDB opens reliably and its saga check stops warning about Neo4j

- On FalkorDB, Menhir no longer fails to start when the graph server is still a moment away from accepting connections. It also waits up to about a minute, instead of about 12 seconds, for a large graph file to load.
- On FalkorDB, `menhir saga-preflight` and startup no longer warn about a missing Neo4j read deadline.

## 2026-12-27 - FalkorDB startup waits for every index build

- On FalkorDB, startup now waits for Graphiti's index setup to finish instead of giving up after 15 seconds.
- On FalkorDB, startup also waits until the node and relationship indexes it starts, or finds still being built, are finished before anything can save; Neo4j is unchanged.

## 2026-12-27 - Restart Menhir on Linux without waiting for the port

- Starting Menhir soon after it stopped no longer fails with "already in use; another server owns it" when nothing is running. `menhir serve-watch` also no longer gives up for this reason after the server crashes.

## 2026-12-25 - queue counts, explorer lists and episode maintenance ignore Graphiti episodes (#219)

- The memory overview's `ready_count` and the explorer's queued, failed, recovered and successful episode lists now select only Menhir's own queue `:Episodic` (`valid_at IS NULL`), not Graphiti's stamped episodes that the node-defaults migration marks READY.
- Zero-extraction reset and SESSION orphan-episode cleanup apply the same discriminator on both the Neo4j and FalkorDBLite backends, so a bootstrap-stamped Graphiti episode is never requeued or deleted.

## 2026-12-27 - Erasing a memory clears failure text in its namespace

- Erasing a memory now also clears the error text, model reply previews and tracebacks saved in the
  failure records of the same namespace, because that text can quote the erased memory (#895). A
  message being processed during the erase stores its failure without text. When each failure
  happened, its stage, classification and error type are kept.
- Failure records written before this version have no namespace. The first erase clears their text
  too, unless the message is known to live in another namespace.
- The background retry job's failure records now name the retry decision instead of copying the
  message's error, and the `episode_failed` and `circuit_breaker_requeue` lifecycle events keep only
  the error type. A failed model call in an episode's trace (`episode_task_events`) now stores an
  error code instead of the provider's error text. Erasing a memory clears the older copies too.
- The failed message's own last error in the graph (`processing_error`) is cleared too. Only the
  fixed words that decide whether the message is retried are kept, so retries do not change. The
  queue health report can then show "error text cleared" as the top cause.
- Erases that finished before this version are not repeated. Failure text they left stays until
  the next memory erase in that namespace.

## 2026-12-27 - To-dos behave the same on Neo4j and FalkorDB

- An empty or whitespace-only todo is refused on Neo4j, as it already was on FalkorDB, and
  spaces around the text are dropped. `add_todo` says the text is empty. Blank todos saved
  earlier are kept (#1517).
- On Neo4j, a new todo is no longer linked to a source memory in another namespace, as on
  FalkorDB. Links made earlier are kept (#1518).
- `add_todo` reports the source memory only when the link was made. When the id is unknown or
  belongs to another namespace, it says the source was not linked. The todo is still
  saved (#1519).
- Todo keyword search on FalkorDB skips the same common words as Neo4j. For example, a search
  containing "because" or "first" now also finds todos with those words, while "above" or
  "needs" in a longer search no longer finds todos on its own (#1518).

## 2026-12-26 - `MENHIR_STRUCTURE_MAX_FILES` lowers the file cap of a structure scan

- A structure scan keeps at most 100,000 files (#1487). `MENHIR_STRUCTURE_MAX_FILES` lowers that
  for every scan the server runs, for a machine that cannot hold a large index or a test that needs
  the cap to bind. It cannot raise the cap. Unset or empty keeps 100,000. A value that is not a
  whole number above 0 keeps it too, with a warning in the log.
- The scan-cap step of the `stdio-e2e` isolation lane wrote one file more than the cap, so once the
  cap rose to 100,000 its scan outlasted the call and the nightly run failed. That lane now runs its
  backend with a cap of 200.
- Setting, changing or clearing `MENHIR_STRUCTURE_MAX_FILES` re-scans a project that did not change
  on disk, so its index takes the new cap.

## 2026-12-27 - README quick start covers the embedded backend

- `README.md`: the quick start starts with embedded FalkorDBLite (`pip install "archolith-menhir[falkor]"`, `menhir setup --backend falkor`, `menhir up`), with no Docker or database server; the Neo4j route follows. The prerequisites, configuration table and step-by-step section name both backends.
- `docs/usability/first-run.md`: the first-run journey lists the embedded install and setup.

## 2026-12-27 - Bound turn capture and preserve structured provenance (#1782, #1780)

- REST, internal callers and both graph writers accept prompts up to 48,000 characters while retaining the existing 8,000-character storage prefix and full prompt identity.
- Neo4j and FalkorDB validate path and label limits, scrub nested metadata values and enforce a 16 KiB UTF-8 budget before and after scrubbing. Unsafe keys and identifiers are rejected.

## 2026-12-26 - pull request pushes run only the affected tests

- A push to a pull request now runs only the tests the change can affect, on Ubuntu with Python 3.12. The merge queue still runs the whole suite, Windows and Python 3.13 included, before the change reaches `main`.
- `python scripts/select_tests.py --base origin/main` prints the pick. It follows imports from each test file to the changed files, and tests that read the repository itself always run. When it cannot tell what a change affects, everything runs as before.
- The run's summary names every test file it left out.
- The release script and the PyPI publish workflow no longer accept a pull request run as proof that a commit is green, because it can be partial.

## 2026-12-26 - Audit logs keep no memory values or text (#942)

- The two optional audit logs (consolidation audit and recall audit, phases `consolidation_audit`
  and `recall_audit` in `lifecycle_events`) no longer store memory values or text from memories: no
  values, attribute names, scopes, units, source-derived times, vote labels, view keys or exception
  messages.
- They keep ids (assertion ids, View uuids), counts, outcomes, fixed reason codes and exception
  class names. They also keep the namespace and a hashed query reference.
- So the logs no longer show which value was accepted or rejected. On the first open with this
  version, details already saved in both logs are cleared once, and Menhir cannot show them again.
  Their bytes normally leave the database file straight away. If another process is reading the file
  at that moment, they stay until a later SQLite checkpoint. Copies in backups made earlier are not
  touched.

## 2026-12-26 - Require an explicit permission tier for every backend operation (#1269)

- `routes_support_admin.py` rejects missing, overlapping or unknown tier assignments at startup and refuses unclassified operations at dispatch. All 112 existing operations retain their permissions.
- `memory_graph_adapter.py` points to the explicit read permission for structure queries.
- `test_api_tier_enforcement.py` checks tier coverage, invalid configurations and the nine operations added since the original proposal.

## 2026-12-26 - Negated yes/no facts are read more accurately (#1505, #1506)

- "I have no passport.", "I have not finished the course." and "She has never smoked." no longer count
  as a yes, so the correct "no" is kept. The sentence, or the line it starts on, must say nothing
  else. With more in it ("I have no passport, so I stay home"), the "no" is still dropped, as before,
  because the rest can change what is denied ("I have no car insurance", "I have not been married
  long").
- A yes/no fact named by several words is no longer stored as yes when "no", "not" or "might" stands
  right before one of the later words: "I have cats but no allergy" is not a cat allergy. This can also
  drop a correct yes, such as "I work at a no frills gym" for working at a gym.
- A memory is no longer taken to state such a yes when its text denies it the same way.

## 2026-12-26 - The call log and erasure (#894, #892)

- An erase now reports `erased_incomplete` when the MCP call log (`mcp_events`) still holds old text
  that no erase can reach. Before, rows from older versions with no memory id, namespace or session
  were stamped with a placeholder session and then counted as reachable.
- The first open with this version clears that unreachable text once (`payload_preview` and `error`)
  and keeps the ids, times and outcomes. It cannot be undone. It includes rows accepted earlier with
  a waiver. If the clear fails, Menhir still starts, logs a warning and tries again at the next start.
- The log row for an erase call is no longer dropped. It is kept without text, and so are later calls
  that name an erased memory. The erased memory's id therefore stays in the call log until the row
  ages out (30 days by default).

## 2026-12-26 - Erased claims no longer come back

- Erasing a typed claim now erases every version of it, and marks the source message it was read from so Menhir never reads claims from that message again. The message and its other claims stay, and the message text is still stored until the message itself is erased.
- Erasing an entity does the same for the source message of every claim it deletes, so Menhir stops reading any message a claim about that entity came from.
- The delete reply names the marked messages (up to 10 ids). `erase_status` and the REST routes show the full list.
- Claims erased before this version are not covered: they can still be read again. Erasing the message itself is unchanged.

## 2026-12-26 - Resolving a conflict stays inside one namespace

- `resolve_conflict` now refuses a conflict group whose memories are in more than one namespace,
  unless the call names one. Before, it could change memories in a namespace the caller never
  mentioned, and only the kept memory's namespace was checked for an erase in progress. The refusal
  lists the namespaces; call again with `namespace` set to one of them and only its members change.
  Where a namespace has only one member, only `keep_both` can resolve it.
  Groups inside one namespace, which is every group Menhir creates today, work as before (#1346).

## 2026-12-26 - Counting reads events that name nobody (#1110)

- "The deploy failed again." said three times, in separate messages, now counts as 3. Before,
  sentences that did not say who did something were usually not read as happenings, and the repeat
  check treated the same words on the same day as one happening even when they said "again".
- The same sentence repeated on one day without "again", "another" or "once more" is still normally
  counted once, since it may be a retelling. With one of those words it is taken as a new happening,
  so retelling the same failure in those words can count it twice. The exceptions are a message that
  refers back ("like I said") and a word shared by a whole list ("A and B failed again").
- UPGRADE NOTE: the counting version changes from `+x2` to `+x3`, so each install reads its stored
  turns for counting once more after the upgrade. That uses model calls in proportion to history,
  and counts can change while it runs.

## 2026-12-26 - Counts stay right after an erase meets a counting-version change

- After erasing a memory while the counting version was changing, one event could be counted twice. The next counting pass now keeps one of the two readings and retires the other. That repair itself needs no model call.
- With count matching on, an item from the old version could stay uncounted because it was never decided again. Later counting passes now decide it, within the usual limits on attempts and model calls.

## 2026-12-26 - Erasing a memory also removes its text from a memory that absorbed it and was compressed (#902)

- Conflict resolution can merge one memory's text into another. If the surviving memory was then compressed, erasing the merged-in memory used to leave the compressed summary, which could repeat the erased text.
- The surviving memory now goes back to its own full text, without the erased part, and is active again. This also covers a memory that was woken up with new context, or whose text was replaced by a longer duplicate; what was added after its own text was saved is dropped. If no text is left that is known to be clean, for example because it was compressed twice, its content is blanked.
- This applies to erases from now on. Erases that already ran are not repaired: they removed the link that shows which memories were affected.

## 2026-12-26 - An erase no longer forgets counts that still have to be rebuilt

- Erasing a memory or a namespace made Menhir read the affected namespaces again, but also threw away
  their list of counts still waiting to be rebuilt, so those counts could stay wrong. The list is now
  kept, without the erased memories. Erasing a whole namespace still deletes that namespace's own
  list. (#1656)
- A counting pass that is running while an erase happens is still stopped and starts again.

## 2026-12-26 - The erase cleanup no longer abandons a copy it found

- The regular cleanup looks for a processed copy of an erased memory that was never linked to it.
  If another worker linked a different copy at that moment, the cleanup gave up on the one it had
  found, and that copy kept the erased text. It is now erased too, unless the other worker also
  finished its own erase in that moment. An interrupted erase is finished by a later cleanup
  (#883). Only a worker without the current write check, such as one
  from an older version, can create such a second copy.

## 2026-12-26 - Erasing a memory follows its text through a chain of merges (#902)

- Conflict resolution can merge memory A into B, and later B into C. If B or C was rewritten in between, C no longer showed which part came from A, so erasing A left it there.
- Each merge now records which memories' text came along. Erasing A also cuts B's part out of C, and C usually keeps its own text when a clean copy of it is left. If A reached C twice, C can be blanked even then. B is not deleted: it goes back to its own text.
- This applies to merges from now on. Still missed: older chains, and text carried by a duplicate merge that was rewritten before or after it. See `docs/your-data.md`.

## 2026-12-26 - The erase cleanup finds older copies of an erased memory

- A memory that was processed more than once can have several processed copies, and only one is
  linked to it. The regular cleanup skipped the others when there were several, when one was
  already linked, or when a copy came from an earlier attempt, so they kept the erased text. It now
  erases them too, also when the memory itself is already gone (#883).
- A copy is erased only if its name ends with the erased memory's ID, both are in the same
  namespace, no memory links it, and no live memory has the same name. This can take a little over
  an hour after the erase.
- A copy whose erase keeps failing no longer holds back the cleanup of other copies.
- Not found: copies whose name was changed, copies of captured messages, copies left by a namespace
  erase, and copies of memories erased by a release that kept no erase record.

## 2026-12-26 - Clearer results for erases that did not fully work (#882)

- When a memory erase could not start, or content was still found after it, the reply now says so.
  Before, if a linked copy had appeared in the meantime, the reply could describe the erase of that
  copy instead. The background sweep still erases the copy. If leftover content was found, it can
  do so only after an operator finishes that erase (`menhir saga complete-erasure`), as before.
- The scheduled erase retry job lists erases that ended but left something behind under
  `finished_incomplete`. Before, they were listed under `finished` with the complete ones.

## 2026-12-26 - An erase no longer reports success when its delete matched nothing

- If a memory disappears while it is being erased, the erase now also cleans up the copies and notes
  it left behind. Before, it reported success and left them.
- If a memory changes namespace while it is being erased, the erase now stops with an error and stays
  unfinished, so it is retried. Before, it reported success and the memory was still there. An erase
  limited to one namespace never follows a memory out of it on its own. Writes in the old namespace
  stay blocked until an operator finishes it with `menhir saga complete-erasure OP_ID --by NAME
  --memory UUID --apply`, which erases the memory, its twin and its source messages where they are now.
  Without `--apply` it lists what moved where. The caller's error says an operator is needed.
- Retrying an erase whose memory changed namespace now also blocks writes in the new namespace while
  it deletes there.
- `scripts/migrate_namespace_default.py` now gives a node without a namespace the one its group names.
  Before, it filed every such node under `default`.

## 2026-12-26 - FalkorDB: counting on the default namespace no longer stops the database

- On FalkorDB, saving the counting place of the `default` namespace stored an empty key in a property that must be unique, which stopped the database server. Those messages now use a key that is never empty (#1787).
- The same happened for a namespace whose name begins or ends with a space, tab or line break. On FalkorDB, counting now skips messages in such a namespace. They are still stored.
- On FalkorDB, erasing in the `default` namespace now also resets the reading place of messages stored without a namespace.
- Neo4j was not affected.

## 2026-12-26 - A large project fills in by itself (#1487)

- A project with more than 100,000 functions, or with folders chosen for it, no longer stays without the functions of its other folders. The server adds them in the background, some folders at a time: chosen folders first, then those with recent commits or uncommitted edits, then those that other code uses most.
- A query for functions that are not indexed yet says `NOT INDEXED YET` instead of finding none, and the server fills in that part next. This holds for `symbols`, `context` and `blast_radius`, which also counts the directly affected files whose calls it cannot show.
- `query_structure` names the folders that still miss functions until all are filled in.
- The fill goes on after a restart, makes way for any other scan of the project, and pauses while the computer is short of memory. `query_structure` says when it is paused.
- It is on by default. `MENHIR_STRUCTURE_FILL_ENABLED=false` switches it off; then `ingest_project(function_folders=[...])` keeps only the functions of the folders it names, as before.
- With the fill on, a new choice of folders keeps what was already filled in.
- A project that already has all its functions is not touched. A remote client's upload is not affected.
- Adding a folder to a large project no longer saves every folder that calls into it again.
- A scan that finds another scan of the same project under way now waits up to 30 seconds for what that one remembers, instead of reading every file again.
- A connected agent sees the changed description of `function_folders` after it reconnects.

## 2026-12-26 - Choose the folders of a large project whose functions are kept (#1487)

- `ingest_project(path=..., function_folders=["kernel", "mm"])` keeps the functions and calls of those folders, whatever their number. The limit of 100,000 functions does not apply to them. Every file, import and test link of the project is still indexed.
- Menhir remembers the choice for later scans, also those of the watcher. `["."]` means every folder, and `[]` goes back to the default. A folder that does not exist is refused.
- `query_structure` says which folders have functions when it cannot list callers from the others.
- A project without a choice works as before. A remote client's upload is not affected.
- A connected agent sees the new argument after it reconnects.

## 2026-12-26 - Research proposal for explaining memory corrections

- `docs/research/direction/memory-research-directions.md` proposes tests for how deletion affects derived claims, including indirect disclosures and namespace isolation.
- `docs/research/README.md` records the criteria for promoting the experiment.
- `docs/research/direction/README.md` links the proposal from the architecture notes.

## 2026-12-26 - Erase also reaches entities that were merged away

- Erasing a memory removed a shared entity's merge history from the graph before reading it, so saved history of entities that had been merged away could keep the erased text (#904).
- The erase now reads that history first, purges the saved history of merged-away entities that came from the erased memory, and counts those merges as no longer reversible.
- History removed by an earlier erase cannot be recovered this way. See `docs/your-data.md`.

## 2026-12-26 - Docs for what is on by default (#1138)

- New page `docs/default-features.md`: how to turn off each feature that is on by default, what happens to
  the data it already wrote, and its known gaps.
- New page `docs/release-evidence.md`: what was run before 0.3.0, on which commit, and what was not run.
- The activation ledger lists every decision from #169 to #173 with its date, its comment and what it is
  now, plus nine switches that ship off and were missing.
- Corrected text that named removed settings or described scalar authority as off by default.

## 2026-12-26 - Bound recall queries before retrieval (#1282)

- `domain/recall.py` defines an 8,000-character query limit.
- `api/routes_support_recall.py` rejects oversized queries with HTTP 422 on `POST /api/recall`.
- `services/recall_service.py` enforces the same limit before running the retrieval pipeline for direct callers.
- `tests/test_api_routes.py` checks ASCII and Unicode boundaries and verifies that rejected queries never reach retrieval.

## 2026-12-26 - a release needs a complete test run on its exact commit

- The release script and both publish workflows now check that the whole test suite ran and passed on the tagged commit. Before, a green nightly run or a manual `e2e_only` run, which run only `stdio-e2e`, could pass for a full test run.
- When no complete run exists, the refusal names what was missing and the command that starts one.

## 2026-12-26 - A rescan reads only the files that changed, and local scans keep all files of a project (#1487)

- Menhir remembers what it read from each file of a project it scans on its own machine, so the watcher and `ingest_project` read only the files that changed since. A rescan of Linux takes 30 to 40 seconds after one edit, and a first scan 16 minutes. A rescan of Menhir itself takes 5 seconds instead of 60.
- The result is the same as that of a scan that reads everything. After an edit, the call links of other files are worked out again when they could have changed.
- A project keeps up to 100,000 files when Menhir scans it on its own machine, up from 10,000. The limit of 100,000 functions stays, so a project the size of Linux has every file and import, and the functions of part of them. A remote client still sends at most 5,000 files and 20,000 functions.
- A project of more than 10,000 files gets the rest of them at its next scan after an edit, or at once with `force=True`.
- The memory is one SQLite file per project folder in `scan-memory` under the state directory, readable by its owner only. It takes about 190 MB for Linux and 35 MB for Menhir. It empties itself when the scanner changes, and `force=True` empties it too. You can delete it at any time. See `docs/your-data.md`.

## 2026-12-26 - Recall rating is removed (#1397)

- The `rate_recall` MCP tool and the `recall_id` in recall responses are gone.
- Nothing writes `recall_receipts` rows any more. Existing rows hold no memory text and go when they
  age out (90 days by default); as before, no erase removes them.
- The opt-in recall query log (`MENHIR_TELEMETRY_RECORD_RECALL_QUERIES`) still works.
- UPGRADE STEP: a client policy file that names `rate_recall` stops the server at startup. Remove
  the name, then from a source checkout of this version run
  `python scripts/update_client_policy.py <policy> --out <new policy>` with `PYTHONPATH=src` set. It
  rewrites the policy and recomputes its `canonical_digest` (without `--out` it is a dry run).
  Without `PYTHONPATH=src` the script uses the installed Menhir, and an older one can add the name
  back.
  Deploy that policy together with this version and set `MENHIR_CLIENT_POLICY_DIGEST` to the printed
  digest. Keep the old policy and digest: rolling back to an older version needs both.

## 2026-12-26 - Remember where a preference applies (#1747)

- Use `add_preference` for standing instructions. Menhir can infer a general preference from identical wording in two indexed projects. A scope stated by the user takes priority.
- Scanner proposals can include project evidence for review. Recall labels preferences from other projects so agents can tell which instructions apply.

## 2026-12-26 - Require same-namespace evidence for user and manual claims (#1273)

- `admission_gate.py` treats omitted and blank namespaces as the default silo. Evidence from another namespace downgrades the stored source to `agent_inference`.
- `test_admission_gate.py`, `test_temporal_repository.py` and `test_episode_admission_link.py` check scope, stored source and admission links.
- `S4.1.4.json` records the distinct namespace and session rules.

## 2026-12-26 - Retire the previous turn before attempting capture (#1779)

- `menhir_turn_evidence_common.py` clears the session's prior association before triage, ignores late responses and omits rejected provenance from failure logs.
- `test_turn_stash.py` covers all three producers, concurrent completion, failed capture, independent sessions and repeated admissions.

## 2026-12-26 - Accepting unreachable leftover text names each column

- `scripts/accept_erasure_residue.py` now needs `--column table.column` for each column whose
  unreachable rows you accept (repeat it for more than one). It used to accept every column at
  once, which could hide leftover text nobody had looked at. `--dry-run` lists the columns and
  their row counts. An unknown column, or one whose table has no integer primary key, is refused
  and nothing is recorded. Waivers you already recorded keep working unchanged.
- The accepted row count and the cut-off row id now come from one read, so a row written in
  between is no longer accepted without being counted.

## 2026-12-25 - C calls into other files, and deeply nested files no longer stop a scan (#1487)

- A C call is linked to the definition in another `.c` file, or in a header that another header includes. The calling file, or a header it reaches, must declare the function. With two possible definitions there is no link.
- When a header declares a function and also defines an empty stand-in for builds without it, the link goes to the real function.
- On the part of Linux that a standard build compiles, 88% of the calls written in the code are found, up from 49%, with the size limits lifted for the measurement. In Redis it is 93%, up from 47%, with the limits in place.
- A file nested thousands of levels deep, such as `lib/test_bpf.c` in Linux, no longer ends the scan with a `RecursionError`. This holds for C, C++, Go, Java, Kotlin and Rust.
- The size limits are unchanged: a project keeps 5,000 files and 20,000 functions, so most of Linux is still left out.
- The scanner version is now 22, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.

## 2026-12-25 - more complete call links, and stale ones removed (#908, #1353)

- The Python call graph follows constructors, re-exports, `module.function()`, methods of base classes and calls on values with a known type. On Menhir's own source it finds 98% of the real call links, up from 65%; on code the rules were not written on, 95%, up from 50%. A call whose target is not certain still gets no link.
- Calls inside a nested function or class all count for the function around it. Before, one level was counted and deeper ones were lost.
- A scan removes call links it no longer finds, also in files that did not change. A scan that could not read every file, or left some out because of the file cap, removes nothing.
- A project that refers to another in two ways keeps both references, and a reference that is gone is removed.
- A file that cannot be read during a scan keeps its stored functions, and the next scan rewrites them.
- After a scanner update, a file left out by the file cap is rewritten when it comes back.
- The scanner version is now 17, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.

## 2026-12-25 - old View repair receipts no longer keep an erased subject's name (#895)

- Before 0.4, an erase left a repair receipt that could hold the subject's name. Menhir now clears those names, and old error text, at every normal start (not in candidate-readonly mode); `menhir erasure-blank-views --apply` still does it by hand. If the clearing fails, Menhir logs a warning, starts anyway and tries again at the next start.
- The last error of a repair that will be retried is cleared too, so it shows again only after the next attempt.
- Claiming a repair no longer copies a name from the View back onto its receipt.

## 2026-12-25 - saved lab runs are deleted once at upgrade (#895)

- Older versions saved Recall Lab and Extraction Lab runs, which can quote a memory that was erased later. The first start of this version deletes them all, so the lab history in the Explorer becomes empty. The labs already stopped saving new runs. If the deletion fails, Menhir logs a warning, starts anyway and tries again at the next start.

## 2026-12-25 - Clear unmatched history text once at upgrade (#895)

- A background job runs once after upgrade and blanks the text of history rows about items that
  are gone from the graph and whose namespace was never recorded: `memory_revisions`,
  `lifecycle_actions`, `pending_actions`, `failure_events`, `episode_task_events`,
  `lifecycle_events`, `llm_usage_events` and closed delete rows of `graph_operations`. This is
  irreversible.
- The first start after the upgrade only records the time. The text is cleared by the first start
  at least a day later.
- It keeps rows about items still in the graph, items with a recorded namespace, rows naming
  several items unless all are unmatched, undo-merge and undo-split data and the items it could
  bring back, rows older than the graph's oldest item, and rows from the hour before that first
  start or later.
- It clears nothing and tries again at the next start if the graph is empty, unreadable, younger
  than that cutoff or holds no item the older history names, or if the `departed_subjects` backfill
  has not finished. It never clears if normal starts have recorded two graphs in the same history
  file; a graph served only in benchmark or candidate-readonly mode is not recorded.
- `delete_namespace` now adds `undo-merge history that no longer names its namespace` to
  `not_covered` when an unattributed undo-merge row is kept, or `undo-merge history could not be
  checked` when the check cannot finish. This applies to `dry_run` and a real erase, and a real
  erase's `complete` is then false. Nothing else about the reply changes.

## 2026-12-25 - Purge the history of items that already left an erased namespace (#895)

- A namespace erase now also purges the sidecar history of items that already left that
  namespace, whether deleted, merged away, expired or rebuilt: revision, lifecycle and failure
  rows, and finished journal snapshots. It finds them through `departed_subjects`, plus the
  uuids reserved by the namespace's Episodic queue nodes.
- An item the graph still holds elsewhere keeps its history. Erasing a single memory is
  unchanged.
- `departed_subjects` is also filled from older journal and merge-audit rows, once when the
  journal is first opened (guarded by the new one-row marker table
  `departed_subjects_backfill(done_at)`) and again at every namespace erase.
- `erasure_subjects` gains the subject type `DEPARTED_UUID`: purged and denylisted like
  `NODE_UUID`, never a graph delete target.
- If the departed list or the graph liveness check cannot be read, the erase deletes nothing
  before it starts, or stops before the graph delete and is retried. A dry run includes these
  items and writes nothing for them.
- Limits: old history that nothing can match to a namespace is still left, and a snapshot of
  another delete or merge that is still unfinished during the erase is cleared only by a later
  erase of the same namespace.

## 2026-12-25 - Erasing a memory handles entities that change while the erase runs (#883)

- An entity or fact that an erase only planned to delete, and that survives because another
  memory now supports it, is no longer blocked forever: history recorded after the erase finishes
  is saved again. One exception: if the erased memory was already gone and the erase named no
  namespace, a kept fact's history stays blocked, because nothing says which namespace it is in.
- An entity that lost its other sources while the erase was running is now deleted too.
- If another unfinished operation holds such an entity: if that operation is still in progress,
  the erase stops before deleting anything and can be retried; if it is waiting for operator
  review, the entity is left and the erase reports `erased_incomplete` with the new reason
  `entity_held_by_other_operation`.
- A refused erase no longer leaves the previewed items hidden.

## 2026-12-25 - erasing by the id of a missing episode removes the copy it left behind (#895)

- Releases before 0.3.0 erased only one of a memory's two stored copies. Erasing again with the id of the missing Graphiti episode now finds the surviving queue copy, and erases it with its captured turns and their projections.
- A caller limited to one namespace reaches only copies in that namespace. Without a namespace, copies found in more than one namespace are left alone.
- If the queue copy was the one erased, the surviving episode has no link back to it, so only erasing the namespace, or erasing by the episode's own id, removes it.

## 2026-12-25 - erase replies name the erase, and its final result is saved (#895)

- Erase replies now carry the erase's id: `op_id` in REST and structured replies, `Erase id: <id>.` in the `delete_memory` text. When an erase fails or does not finish, the id is in the error message.
- Menhir saves each finished erase's final result (fixed result and reason codes only) with its journal record. Erases finished by older versions have none.
- A namespace erase that leaves content behind now fails with a message that names the erase and says it waits for an operator (`menhir saga complete-erasure`). REST answers with the code `erasure_unfinished`; before, it returned a generic server error without the id. The leftover table names are in the server log only.

## 2026-12-25 - Feature: read one erase back with erase_status

- New MCP tool `erase_status` (read-only, operator tier, curate profile, catalog 9): read back one erase's recorded progress and outcome using the `op_id` its reply gave. It reports `found` and `erase` (`op_id`, `target`, `status` finished|closed_unfinished|unfinished|needs_operator|not_started|unknown, `result`, `result_recorded`, `started_at`, `finished_at`, `next_retry_at`, `next_step`) and changes nothing. `closed_unfinished` means an operator closed the erase with `menhir saga clear-review`, so some text may remain. A blank `op_id` is refused (`invalid_argument`); an erase the caller cannot see is refused (`not_found`). `namespace` is optional, and empty means any namespace; a pinned client's silo is forced. The backend operation is `erase_status`; there is no named REST route and no CLI command.
- A client policy whose `profile_catalog` is pinned to an older catalog (version 3) does not get `erase_status` until it is re-pinned (`scripts/update_client_policy.py <policy> --profile-catalog 9 --out <new policy>`; without `--out` it is a dry run). A version 2 policy (explicit tool list) fails startup until `scripts/update_client_policy.py <policy> --out <new policy>` adds it. In both cases deploy the new policy and set `MENHIR_CLIENT_POLICY_DIGEST` to the printed digest. Connected clients see `erase_status` after they reconnect.
- Docs: `.agent/endpoints.md`, `docs/your-data.md`, `.agent/workflows/operations_runbook.md`, `.agent/mcp-tools.yaml` and `.agent/concept-ids.yaml`.

## 2026-12-25 - FalkorDB rescans with ordinary file times

- `src/menhir/infrastructure/falkor.py`: FalkorDB replies with floats cut to 15 significant digits, so a stored file time with microseconds never matched itself and every rescan of such a project was refused with `StaleStructureScan`. The project publication now reads file times as whole numbers, which come back exact.

## 2026-12-25 - FalkorDB saves no longer lose their links while an index is built

- On FalkorDB, the first background consolidation added a search index to `Entity` while saves were running. A save at that moment could keep its new nodes but lose every link between them, without an error, or crash the embedded database. Startup now builds that index before anything writes, on existing stores too (#1633).
- The same overlap could also store an entity twice under one uuid. This change removes the known cause but does not repair a store that already has such entities. To check one, run `MATCH (n:Entity) WITH n.uuid AS uuid, count(n) AS copies WHERE copies > 1 RETURN uuid, copies`.
- An existing FalkorDB store needs one normal start to build the index. Until then, a candidate-readonly start refuses the store because its schema is incomplete.
- As a safety net, a FalkorDB save whose links were not all written is undone and retried a bounded number of times, instead of being kept with links missing.
- A stored fact whose endpoint was erased or merged in the meantime is still skipped, and does not fail the save.

## 2026-12-25 - TypeScript and JavaScript imports are followed through aliases, packages and re-exports (#1487, #911)

- The code graph follows `paths` and `baseUrl` from `tsconfig.json` or `jsconfig.json`, packages of the same workspace, `package.json` `imports`, and `import()`. In a front end that imports through `@/`, 87% of the import links are now found, up from 33%; in Excalidraw all but one, up from 73%.
- `blast_radius` and `affected_tests` list what those imports reach. In three TypeScript projects every file now gets all the tests that reach it.
- An imported name leads to the function it stands for, also when an `index.ts` re-exports or renames it. Between 57% and 59% of the real call links are found in those projects, up from 37% to 54%.
- A TypeScript or JavaScript call to a name the file never imported no longer links to an imported file that happens to define one.
- When some files import project code in a way Menhir cannot follow, `blast_radius` and `affected_tests` say how many, and an empty answer no longer says "project fully indexed". Imports inside `.astro`, `.svelte` and `.vue` files are not read, so such a file counts when it uses project code. The note is left out for files that no script can import, such as Python ones.
- The scanner version is now 19, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.

## 2026-12-25 - Keep the "you" entity when a memory is erased (#883)

- Erasing a memory no longer deletes the anchored "you" entity of its namespace: its text is
  scrubbed and it is rebuilt from the remaining sources, which can leave it with an empty summary.
  The separate inferred "you" entity can still be deleted, and erasing a whole namespace deletes
  both. Deleting the "you" entity by its own id still works.
- After an erase finishes, also one retried after a restart, history recorded afterwards for the
  "you" entity is saved. Before, it was silently dropped forever.
- A background pass at startup repairs databases already affected, except ids whose erase epoch is
  unknown, which stay blocked.
- On FalkorDB, a memory erase no longer lists an entity as deletable when a fact from another
  memory still supports it.

## 2026-12-25 - a nested repository links to the project at its folder (#908)

- A nested repository is now linked to the project registered at that folder, whatever its name. A folder that is a symlink or junction counts as the checkout it points at, for a project on this machine; for a project uploaded from another machine the link cannot be followed, and a placeholder may be linked instead. An unrelated project that only shares the folder name is no longer linked, and an old wrong link is replaced on the next scan.
- A scan that finds nothing changed still saves the umbrella project when its stored `CONTAINS_REPO` links disagree with the repositories bound under its folders: a link missing for a child that has a project row, a link pointing at another project, or a link pointing at a project whose identity belongs under another root.
- The watcher, project ingest and uploaded observations check this before skipping an unchanged scan, and a folder-by-folder save of an unchanged umbrella no longer skips its project rows when those links are wrong. An umbrella whose links are right is still skipped as before (#908).

## 2026-12-25 - Call links outside Python follow components, constructors, objects and types (#1487)

- TypeScript and JavaScript: using a component in JSX, `new` and `super()` count as calls. Functions held in an object or a namespace, class fields that hold a function, components wrapped in `memo` or `forwardRef`, constructors, abstract classes and interface methods are stored. A call through a value follows its written type, `new`, a declared return type or the object it was taken from, over any number of steps.
- In three TypeScript projects, 76% to 93% of the real call links are now found, up from 55% to 59%, and none of the links is known to be wrong. Functions that wrongly show no caller fell from 44% to between 12% and 22%.
- A TypeScript or JavaScript method is never linked because it is the only one of that name in a file.
- Go: the methods of a type are found in every file of its package. In Caddy, 78% of the real call links are found, up from 73%.
- Java, Kotlin and C++: making an object is a call of its class. Java constructors, and the methods of Go interfaces and Rust traits, are stored.
- A file outside Python can hold 200 functions in the graph, as a Python file can; the limit was 60.
- The scanner version is now 21, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.

## 2026-12-25 - Record which namespace a departing item belonged to (#895)

- When a memory, episode, candidate, todo or rebuild target leaves the graph other than by
  an explicit erase, menhir now writes down which namespace it belonged to first, in the
  same SQLite sidecar as the journal. A later change will let a namespace erase use this
  to find the history rows about it.
- Only identifiers are stored: the item's id, its namespace name, a kind label and a time.
  Never any memory text. These rows are never pruned and stay after a namespace erase.
- Where there is a journal, the note lands in the same transaction as the journal row, so a
  delete cannot commit without it. Elsewhere the note is written just before the delete.
- This change only records. It does not change what any erase removes, and it closes no
  erase-grid gap on its own.

## 2026-12-25 - Large projects are saved folder by folder, and local scans keep more (#1487)

- A large scan is saved in steps, each its own transaction, so the graph database needs about the same memory at any project size. The first save of part of Linux (10,000 files, 100,000 functions) took 72 steps of at most 56 MB, on a Neo4j with a 384 MB heap. In one transaction, a made-up project of 40,000 functions took 1.5 GB.
- A save that is stopped continues at the next scan. Folders that are already saved and have not changed are skipped.
- While such a save is under way, `query_structure` says how many folders are still to come and does not call an empty answer complete. During a first save those folders have no functions or links yet. During an update they still show the previous scan.
- A project keeps up to 10,000 files and 100,000 functions when Menhir scans it on its own machine, up from 5,000 and 20,000. A remote client still sends at most 5,000 files and 20,000 functions, because an upload is limited to 32 MB.
- Scanning code other than Python needs much less memory: 404 MB instead of 3.6 GB for that part of Linux. The result is the same.
- A small project is saved in one transaction, as before.
- The scanner version is now 24, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
- Update all Menhir processes that share a graph together. An older process does not know the marks of a save that is under way.

## 2026-12-25 - a memory erase says when saved search queries were not checked (#895)

- With the opt-in query log on (`MENHIR_TELEMETRY_RECORD_RECALL_QUERIES`), erasing one memory now replies `erased_incomplete` with the reason `saved_queries_unchecked` while saved query text exists, because those queries cannot be checked for the memory's text. Before, it replied `erased`.
- The erase is still finished: nothing is blocked or retried. Saved queries go when the namespace they were saved in is erased, or when their retention period ends.

## 2026-12-25 - structure rows adopted when a name gets a new identity (#915, #907)

- `src/menhir/infrastructure/structure_queries_adopt.py`, `src/menhir/infrastructure/structure_queries_index.py`: after a project gets a new identity under the same name, a publish adopts the old rows instead of leaving them as a second copy, and memory links on the removed duplicate rows move to the surviving ones (#915, #907). Scanned rows that the project still holds under another name move to the published name; ingested documents stay where they were filed.

## 2026-12-25 - code graph answers name non-file paths and host-bound projects (#911, #104)

- `src/menhir/infrastructure/graph_structure_reads.py`, `src/menhir/infrastructure/structure_queries_reads.py`: only a node whose role is an indexed file role counts as indexed. A directory, a symbol path, the project path `.` and a retired (removed) file stay in `unindexed_paths`; the first three are named with their role in `non_file_paths`, and the retired row is left out. A mixed file and directory request reports only the directory, and a real file stays indexed. `query_context` on a directory answers "File not found" with an `error` key.
- `affected_tests` still treats `.` as the project's own suites, so `unindexed_paths` and `non_file_paths` leave `.` out. The tool says what a non-file path is instead of asking for a re-scan. For a file whose language links by something other than an import (Java, Kotlin, Go, C, C++, Rust), or whose import links Menhir does not read, an answer names that gap instead of "project fully indexed".
- `src/menhir/domain/structure_paths.py`: the project root and `./` spellings normalize to `.` for exact queries and to the whole project for prefix queries, so root paths and trailing-slash filters match the stored spelling.
- `src/menhir/infrastructure/graph_structure_reads.py`, `src/menhir/infrastructure/structure_queries_reads.py`: `files` lists scanned documents and skips documents written by document ingest, and `documents` normalizes a relative path filter. Imports, tests and the blast-radius test lookup are qualified by `structure_project` on both sides, so they no longer return another project's files.
- `src/menhir/infrastructure/neo4j_backend/entity_reads.py`, `src/menhir/infrastructure/falkor_backend/reads_provenance.py`: `list_structure_projects` reports each project's `bound_host` (empty when it has no ProjectIdentity), `indexed_commit` and `indexed_dirty`. A project bound to another host shows OTHER HOST instead of STALE, and the scheduled rescan skips it instead of reporting a missing path.
- `src/menhir/infrastructure/structure_queries_reads.py`: once a project has been scanned, a `documents` filter under its root, relative or absolute, finds both scanned documents (stored repo-relative) and ingested ones (stored under absolute paths): it matches the repo-relative form and that form joined to the recorded root, in both slash styles. So `docs`, `c:\repo\docs` and `/c/Repo/docs` give the same answer. A filter that is the root itself means the whole project.
- `src/menhir/mcp/tools/recall/query_structure.py`: `tests` with no path and no rows says `Menhir maps tests only for Python, TypeScript and JavaScript files.`
- `src/menhir/infrastructure/polyglot_treesitter_core.py`, `src/menhir/mcp/tools/recall/query_structure.py`: `symbols` and `context` on a file Menhir has no parser for say `Menhir does not read symbols from <kind> files` instead of `(none)` or an empty symbols list.
- `src/menhir/mcp/tools/recall/query_structure.py`: a failed indexed-path probe no longer ends in `(project fully indexed)`; the answer says it could not check whether this path is indexed, so it is not evidence of absence.
- `src/menhir/mcp/tools/recall/query_structure.py`: `tests` with the project root as its path answers as `tests` with no path.
- `src/menhir/mcp/tools/recall/query_structure.py`: an empty filtered `documents` answer names the filter, e.g. `No documents found for <project> under '<filter>'`.

## 2026-12-25 - structure name locks, nested-repo edges and Spring endpoints (#907, #908, #909)

- `src/menhir/infrastructure/structure_queries_writes.py`: the `CONTAINS_REPO` edge is keyed by `rel_path`, so two nested repositories that share a basename keep two separate edges (#908).
- `src/menhir/infrastructure/structure_write_fence.py`, `src/menhir/infrastructure/neo4j_backend/schema_structure.py`, `src/menhir/infrastructure/structure_queries_writes.py`: a project publication also locks the names of the projects it refers to, and document writes now take their name lock and the rival-owner check, so a document cannot land under a name another bound identity owns (#907, #908).
- `src/menhir/infrastructure/project_scanner_edges.py`, `src/menhir/infrastructure/project_scanner_core.py`: Spring mapping annotations give endpoint names as `"<METHOD> /x"`, and `SCANNER_SCHEMA_VERSION` is 23, so each local project is rescanned once (#909). Remote clients must update: a server refuses a scan sent by an older scanner. A `)` inside a quoted path (`"/{id:(a|b)}"`) no longer ends the annotation, so that mapping is still found.
- `src/menhir/api/routes_handlers.py`, `src/menhir/mcp/tools/ingest/ingest_document.py`, `src/menhir/mcp/tools/ingest/ingest_project.py`: a refused structure name is a clean refusal, HTTP 409 on the backend route and `name_conflict` from the `ingest_document` tool, and a refused document queues no episode. `ingest_project` answers `name_conflict` when its rename check refuses the name; a name recorded at another root is refused before the scan with a different error, and any other name another project owns is found in the background write and logged as a background error (#907).

## 2026-12-25 - removed files keep their memory and todo links (#910)

- `src/menhir/infrastructure/structure_queries_retire.py`, `src/menhir/infrastructure/structure_queries_cleanup.py`, `src/menhir/infrastructure/structure_queries_project.py`, `src/menhir/infrastructure/graph_structure_reads.py`, `src/menhir/infrastructure/tool_event_repository.py`: a memory or todo linked to a file stays linked when a complete scan no longer sees that file, and is on the same row when the file comes back (a branch switch). A memory about a removed file is reported as stale, and stays reported after the file comes back, even with the same content. The removed file is no longer counted or listed as a file. A removed file that nothing links to is deleted at the end of the publish. A capped scan removes nothing. A new or returned file that was missing for a moment during a scan (an editor's save) now gets its symbols from the next scan; before, they stayed missing until a file in the project changed, because `src/menhir/infrastructure/project_scanner.py` gave both scans the same fingerprint and the second was skipped (#910).

## 2026-12-25 - blast_radius says when it can't tell who calls a function (#1487)

- For each changed Python function, `blast_radius` now says when its callers are not certain: how often the name is used in ways no call link shows, such as a call on an object of unknown type or a function passed to other code. Before, such a function looked as if nothing called it.
- It also lists the changed functions with no caller whose name nothing else in the Python code uses. They may be unused, or reached by a framework or a name built at run time.
- The counts are by name, so they can include another function with the same name. Other languages do not have them yet.
- The scanner version is now 18, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.

## 2026-12-24 - erasing a memory whose graph node is gone removes its leftovers (#895)

- Erasing a memory whose graph node no longer exists now also removes its leftover raw captures together with their facts and conflict records, blanks and retires Views still naming it, and deletes stale-anchor notes.
- An erase whose only work was such a View or note now reports `erased` instead of `nothing_to_erase`.
- The same cleanup runs for items erased together with a live memory once they are gone from the graph, such as its raw captures: Views and notes naming them are cleaned too.

## 2026-12-24 - erasing an entity removes its fact edges' invalidation conflicts (#895)

- Erasing an Entity deletes the fact edges attached to it. The conflict records that copied those edges' text were left behind because cleanup only knew edges whose episodes named the erased id; they now go by edge uuid or by the entities they connect.
- Kept-edge conflict records now store the endpoint entity ids of both facts, so a conflict whose cause edge was never saved is still found when either endpoint is erased. Existing records keep working through their edge ids.
- Facts that named a dropped edge as their ended-by link lose that link.
- On FalkorDB, erasing one memory deleted every edge-invalidation conflict record in the same namespace, resolved ones included. It now deletes only the records about the erased memory.

## 2026-12-24 - Fix: code graph answers for impact, tests and calls (#912, #913, #1523, #1524)

- `src/menhir/infrastructure/graph_structure_reads.py`, `query_structure.py`: "Cross-project impact" in `blast_radius` now lists the projects that depend on the changed one. Before, it listed the projects the changed one depends on; those now have their own section, marked as not impacted.
- `structure_queries_reads.py`, `structure_queries_core.py`: `affected_tests` gives a full-suite command for each stack that has a changed file but no selected test. Before, a TypeScript change next to a Python change with tests got only the pytest command. Changed files with no known test runner are listed.
- `polyglot_treesitter_rust.py` (new), `polyglot_treesitter_imports.py`: Rust `use` trees (`use crate::{a, b::c}`, `self`, `super`, aliases, inline modules) now give import edges to the right files.
- `polyglot_treesitter_bindings.py`, `polyglot_treesitter_call_resolve.py` (new): a call gets an edge only when the scoping rules the scanner knows lead to one definition; with several candidates it gets none. Import aliases, same-package functions and parameters that hide an import are followed; a name imported from outside the repository, or whose target does not hold the definition, gets no edge. Before, the scanner picked a same-named function from any imported file.
- `polyglot_treesitter_scope.py`, `polyglot_treesitter_fields.py` (new): names are resolved in real lexical scopes (hoisting, closures, shadowing) and field types come from the enclosing class only. A call on a local of unknown type now gets no edge, and neither does one on an array, slice, tuple or union of several types. In TS/JS only a written type counts for a local, so `const x = new C()` gives `x` none.
- `polyglot_treesitter_chain.py`, `polyglot_treesitter_file_vars.py` (new): `a.b.m()` follows one typed field and longer chains get no edge; Go explicit import aliases and `T{}` literals are read; a C or C++ `static` function is called only from its own file or a file that includes it directly, and `obj.m()` on an unknown C or C++ receiver gets no edge.
- `polyglot_treesitter_type_text.py` (new), `polyglot_treesitter_js.py`; Java, Kotlin and TypeScript: dotted types match by full name. A Java or Kotlin type from another file must be top-level, and the same package wins over a star import. A Kotlin same-package function in another file is called only from a top-level, non-extension function, outside lambdas and nested functions. A method called on an imported class, or on an imported `export const api = new Api()`, goes to that class or the nearest class it extends; for most other imported objects, and when a parent is not a plain class name (`extends Mixin(Base)`), it goes to the only function of that name in their file, as before, which can be the wrong one. Methods written in `module.exports = { f() {} }` are found, unless the file replaces them in one of the usual ways. `const self = this` keeps the class, also for `self.field.method()`. A name that an import also binds to something outside the repository gets no edge. In TS/JS a type name is looked up in the file that writes it, and one that is both imported and declared inside a function or namespace of that file gets no edge.
- `polyglot_treesitter_rust_calls.py`, `polyglot_treesitter_rust_uses.py`, `polyglot_treesitter_rust_types.py` (new): Rust `use` through another `use`, globs included, works in any order; written type paths resolve through bindings, with no crate-root fallback; a method from an `impl` in an imported file is found; a `fn` beside a `use` of the same name wins, and a call gets no edge when either has `#[cfg]`.
- `affected_tests` also covers changed test files that no selection runs, names selected tests with no known runner, and no longer adds a root `pytest` for paths missing from the index. A graph not scanned since the update has no stack recorded and keeps that `pytest`.
- In a project past the 20,000-symbol cap, a call gets no edge when the scanner finds that a file without stored functions could also hold the definition. The per-file cap (60 functions, 200 for Python) has no such check.
- The scanner schema is now 20, so each project is scanned in full once after the update. Remote clients must update: a server refuses a scan sent by an older scanner.
- The `query_structure` description changed; connected clients see it only after they reconnect.

## 2026-12-24 - Refresh the SBOM, the third-party license list and the model record

- `sbom.json` now matches the locked runtime dependencies. It was missing 17 packages, among them `onnxruntime`, `tokenizers`, `huggingface-hub`, `tree-sitter` and `detect-secrets`, and listed old versions of 7 others, including `pydantic`.
- `THIRD-PARTY-LICENSES.txt` is regenerated from `uv.lock` and lists 123 packages, up from 111. The new ones are the tree-sitter packages, `detect-secrets` and the packages of the optional `falkor` extra.
- `docs/model-governance.md` now lists the two anchored-time models (`MENHIR_ANCHORED_TIME_MODEL`, `MENHIR_ANCHORED_TIME_ATTACH_MODEL`).

## 2026-12-24 - Change: recall shows a memory whose value was replaced instead of hiding it (#1672, #1252)

- `src/menhir/domain/scalar_view_suppression.py`: `HIDE_REPLACED_MEMORIES` is off, so a "now" question no longer leaves out a memory that states an older value. The label with the newer value is not in yet. This reverses the default kept in #568. It changes recall only for values stored with the uuid of the episode that mentions the memory (older or directly ingested data); for values learned from a user's message the hiding never worked. The step stays in the code, unused, until a reader test decides whether to delete it.
- `src/menhir/infrastructure/typed_assertion_write_repository.py`: `suppressible_provenance` compared an assertion's source id only with the uuid of the episode that mentions the memory. In production that id is a user turn's id, so the read found nothing. It now also follows the turn's evidence projection and the episode the projection resolved to. An erased, withheld or out-of-namespace projection or turn closes that route. `ADMITTED_ON` is not followed, because it also links an agent's own memory to the turn it cites.
- The same read now returns the View's own `current_value`, `current_display` and `current_valid_at`, which count later changes such as "I sold 17".
- `src/menhir/services/retire_judge.py`: `menhir retire` can now give the `scalar_replaced` signal to a memory learned from a user message. The signal needs a memory whose name, content and summary say nothing but the replaced value, and a current value that is later and really different (1500 and 1500.00 are the same). For such a memory the judge now sees all of its text, and it is told that a memory of the past stays true. The node that stands for the user never gets this signal. The report still changes nothing.
- Tests: `tests/infrastructure/test_suppression_turn_source_live.py` covers the lookup, and `tests/infrastructure/test_user_turn_suppression_live.py` stores two user messages with the real writers and checks recall and retire. Both run on Neo4j and FalkorDB.

## 2026-12-24 - complete test lists and shorter impact answers (#1487)

- The structure scan indexes up to 5,000 files, not 2,000. Past the cap it drops data files first, then tests, then source. On Menhir's own repository `affected_tests` now returns the complete list for all 1,015 source files that have tests, up from 6.
- A project holds at most 20,000 functions and classes, source files first, so indexing every test needs about the memory it did before. Test files past that keep their imports and test links; `blast_radius` and `symbols` say when functions were left out.
- A remote sync whose scan is over the 32 MB upload limit now sends fewer functions, with every file and test link, instead of failing.
- `affected_tests` lists the nearest downstream files first.
- `affected_tests` says when its list comes from a partial or unverified index, and suggests the full suite.
- `blast_radius` lists the 20 nearest transitive dependents and counts the rest. The median answer on Menhir's own repository is half as long.
- The scanner version is now 16, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
- Saving a large project is faster: the check for stale import and test links no longer compares every pair, and Neo4j gets rows in batches inside the same transaction.

## 2026-12-24 - damaged erase requests wait for review; erasing only derived data answers erased

- An erase replay never runs from a stored request it cannot read. The operation waits for review and its fence stays closed.
- `menhir saga complete-erasure OP_ID --by NAME` has new `--memory UUID` and `--namespace NAME` options. They are needed when the stored request is damaged or the row's recorded subjects are missing. A name that does not match the row changes nothing, and it restores only from the row's own column.
- A row with no recorded subject at all is never closed as done: replay moves it to `NEEDS_REVIEW` with `subject inventory is missing`. A namespace erase with no recorded namespace but with unpurged node UUIDs goes to `NEEDS_REVIEW` with `stored erase request is damaged`; an operator finishes either by name. Limit: a namespace erase with no recorded namespace whose recorded node UUIDs are all already purged is still committed as skipped.
- An erase finished over missing subjects reports the incomplete reason `stored_request_damaged`, with the row closed but the result incomplete.
- Missing-twin, unknown-provenance and unfenced-in-flight gaps are still reported when a crashed erase is finished later.
- An erase that only removed or hid derived data now answers `erased` instead of `nothing_to_erase`.
- Upgrade: finish namespace erases left unfinished by 0.3.22 after upgrading, not before (see v0.4.0 above). One left unfinished can need `menhir saga complete-erasure OP_ID --by NAME --apply --include-newer`, plus `--namespace NAME` if its stored request is damaged or its recorded subjects are missing, including when a namespace erase has no recorded namespace.

## 2026-12-24 - delete_namespace refuses a name with spaces around it (#1548)

- `delete_namespace(" ns-a ")` counted a namespace that does not exist, so the `max_nodes` limit passed, and the erase then trimmed the name and ran on `ns-a`. A name with spaces or line breaks around it is now refused before anything is counted or deleted, with or without `force` or `dry_run`, and the error suggests the trimmed name. REST answers 400.

## 2026-12-24 - an erase also removes check notes, artifact evidence, read markers and merge rebinds

- A check note (the stored result of a stale-anchor verification, with its free-text notes) is erased with its memory by `delete_memory` or with its namespace by `delete_namespace`.
- An artifact's evidence note and reference are erased when the artifact's memory is erased with `delete_memory` on its id; evidence another memory also uses is kept. These artifact memories belong to no named namespace, so `delete_namespace` does not reach them.
- Read markers and merge rebind records (ids only, no text) are removed too: rebinds with the namespace and with erased typed assertions, read markers with the erased turn or episode.
- `delete_namespace` counts the check notes that carry the namespace, and the evidence and merge rebinds, in its preview, in `deleted` and against `max_nodes`, so a namespace just under the limit may now need a higher one. Older check notes written without a namespace are deleted with their memory but are not in the preview, in `deleted` or in `max_nodes`.
- Writing a check note is refused when an erase covers the memory or namespace: `erased` (REST 410) or, while the erase runs, `erase_in_progress` (REST 503).

## 2026-12-24 - Docs: list the erasure gaps that remain

- The known limitations now name three more cases where erased text can remain or return: a compressed memory that absorbed the erased text (#902), a typed assertion erased without its source turn (#903), and history text stored only under the id of an item that was already gone (#895). The docs no longer say that deleting a namespace removes everything.

## 2026-12-24 - Extraction Lab no longer saves runs

- Extraction Lab still shows its results, but new runs are not saved and do not appear in its history. A saved run could quote a memory that a later single-memory erase would not reach. Runs saved earlier stay readable until the diagnostic retention window ends (90 days by default).

## 2026-12-24 - Fix: FalkorDB indexes the link from a queue row to its episode (#1349)

- `src/menhir/infrastructure/schema.py`, `falkor_schema.py`: `Episodic.resolved_episode_uuid` is now a required index. Neo4j already created it; on FalkorDB every lookup of the row behind an episode (recall labels, provenance, pins, enrichment stamps) scanned all episodes. With 40,000 messages the recall-label lookup went from about 300 to 100 ms.
- An existing FalkorDB store builds the index at its first start after the update. FalkorDB rebuilds all indexes of the label for this, so that start takes longer: about 13 s with 40,000 messages of 700 characters, 76 s with 4,000 characters each.
- FalkorDB startup now waits as long as an index build advances, and refuses to start only when it stalls for 10 seconds. Before, it gave up after 10 seconds in all, so the first start on such a store failed.

## 2026-12-24 - Feature: recall says when a stated value has changed since (#1672)

- `recall_memories`, `recall_context_memories`, `/api/recall` and `build_context` label a memory or source message whose text states a value that a later message changed: `user's rare coins owned: 20 on 1 Jan 2026, later 37 on 1 Feb`. At most three changes per recall are labelled, the ones closest to the question. The label says what was stated when, never that a memory is wrong. A question about a past date (`as_of`) is answered as before.
- New output fields, present only when a value changed: `changed_values` on a result and on a source memory (sentences in the MCP tools, objects over REST), and `later_value` on a temporal fact (`rare coins owned: later 37`).
- Up to two replaced facts per memory are now shown by default, marked `superseded_belief`, in the fact slots that current facts leave free. Before, they needed `include_invalidated=true`, which still adds the rest. `recall_memories` shows these two in short (fact, role and days), and leaves out one that `changed_values` already covers. It spells out a change once per response; a repeat names only the later value. Within a memory, the lines and facts that still hold come first; an old line that no label covers moves only when the whole text fits the 160 characters that list surfaces show.
- With a small token budget, `build_context` drops label text before anything else, so no memory, source message or note that fitted before is left out.
- A current fact on the inferred self is no longer dropped as a duplicate of a replaced fact on the anchored self.
- `MENHIR_RECALL_CHANGE_LABELS_ENABLED` (default true) turns all of this off and returns the output from before.
- `src/menhir/infrastructure/typed_assertion_change_reads.py`: the new read behind the labels (`GraphBackend.changed_values`, Neo4j and FalkorDB). It starts from the few messages behind the returned text, not from every message that mentions a memory.
- Agent-facing text: the `recall_memories` argument text describes the new fields, and one word of the server instructions changed. Connected clients see this only after they reconnect.
- `TurnEvidence.turn_id` is now a required index, because the labels look user turns up by id on every recall. Neo4j already created it; an existing FalkorDB store builds it at the next start. On FalkorDB the lookup also gains from the `Episodic.resolved_episode_uuid` index of #1363.

## 2026-12-24 - More reads agree on which namespace a memory belongs to (#899)

- `src/menhir/infrastructure/memory_queries_flagged.py`, `src/menhir/infrastructure/temporal_repository.py`: the `memory://scope/...` and `memory://type/...` resources and the reminder list decided a memory's namespace from its `namespace` property alone. An older memory that carries only a `group_id` was shown to the `default` namespace and hidden from its own, and one stored with an empty namespace was hidden from `default`. They now use the shared namespace rule. A memory with neither property still reads as `default`. A reminder read with a blank namespace returns the whole default namespace.
- `src/menhir/infrastructure/neo4j_backend/timeline_replay.py`, `src/menhir/infrastructure/falkor_backend/exports_reads.py`: the conflict scan called such a `group_id`-only memory `default`, so it searched the default namespace for conflicts instead of the memory's own. No conflict or link could be written across namespaces.
- `src/menhir/infrastructure/memory_queries_overview.py`, `src/menhir/infrastructure/falkor_backend/queries.py`: the graph overview (`memory://system/metadata`) for the default namespace now counts captured turns stored without a namespace, so its `admission_provenance` is no longer worked out from too few turns. `get_memory_stats` does not print these fields.
- `src/menhir/services/projection_coverage_service.py`: a coverage audit of the default namespace gives the same result for `''` and `'default'`.

## 2026-12-24 - the explorer and other reads withhold a covered memory's text (#884)

- The explorer leaves out a node covered by an erase marker or an unfinished erase in its namespace, or shows a `withheld` notice without its text.
- `GET /views` counters and their history leave covered nodes out.
- The session-entity listing (admin backend operation) leaves covered nodes out.

## 2026-12-24 - memories withhold their text while an erase is unfinished (#884)

- While an erase is running or stuck in a namespace, `memory://node/...` returns that namespace's memories with no text and says why (`withheld`).
- The `memory://scope/...` and `memory://type/...` lists leave such memories out, and `recall_context_memories` no longer shows a search hit for them.

## 2026-12-24 - more reads withhold a covered memory's text (#884)

- While an erase marker sits on a memory or an erase is unfinished in its namespace, `get_provenance` answers `withheld`, never "not found", and returns no name, episodes, evidence or anchor paths. For a memory no erase covers, its episodes leave out the covered ones.
- A processing status read of a covered episode keeps its identity and state, with no name, content, summary or error text.
- Conflict group listings leave covered members out; a lookup by group id keeps a member held only by an unfinished erase, with its id and status but no name or content.
- While an erase is unfinished, `resolve_conflict` refusing to remove a PROMOTED member gives its id, not its name.
- The enrichment queue listing leaves covered episodes out, and the stale-enrichment read keeps the row with no name or error text.
- A todo's inbound links leave covered memories out.

## 2026-12-23 - Project scans list every Python dependency (#1582)

- `src/menhir/infrastructure/project_scanner_dependencies.py`: a dependency with extras, such as `"uvicorn[standard]"`, ended a multi-line `dependencies` list, so everything after it was missing from the scan. Single-quoted entries were missed too. The `[project]` list is now read with a TOML parser, so a list in another table, such as a Hatch environment, no longer counts, and a file that is not valid TOML falls back to its Poetry tables or `requirements.txt`. Optional group names, such as `dev`, are no longer listed as dependencies. An unchanged project picks this up the next time one of its files changes or it is re-ingested with `force`.

## 2026-12-23 - Recall shows the changed file that needs attention (#1582)

- `src/menhir/services/stale_labeling.py`, `src/menhir/services/recall_pipeline_run.py`: a memory linked to several changed files was labeled with the one that changed longest ago, and only that file's check result was looked up. A `still_valid` result for one file could hide another file nobody had checked. Recall now looks up results for all of the memory's changed files and shows one found `outdated` first, then the newest one not confirmed. `still_valid` appears only when every changed file has that result.

## 2026-12-23 - The recall hook recovers from a damaged turn counter (#1584)

- `src/menhir/cli/output.py`: Two sessions writing the turn counter at once could leave it unreadable, and nothing repaired it, so `menhir hook run` stopped recalling for every session. The file is now replaced in one step, and a damaged file skips one turn and is reset (`S6.3.3 F05`).

## 2026-12-23 - `menhir setup --check` works for an installed package (#1584)

- `src/menhir/cli/cli_setup_apply.py`: Outside a source checkout the command stopped with a Git error instead of printing the status. Git hooks are now reported as skipped there, as `menhir setup` already does (`S6.3.2 F08`).

## 2026-12-23 - The stdio bridge writes telemetry to the file set in .env (#1585)

- `src/menhir/mcp/server.py`: `python -m menhir.mcp.server` read `.env` after its telemetry store had already chosen a file. With `MENHIR_STATE_DIR` or `MENHIR_MCP_TELEMETRY_DB` set only in `.env`, the bridge wrote to the default file under `~/.menhir`, where the server's retention and erasure do not look. `.env` is now read first. Rows already in the default file are not moved.

## 2026-12-23 - An erase is no longer undone by a relationship fact written at the same time (ADR 0028 step 3)

- `src/menhir/infrastructure/base/graph_writes.py`: After extracting a memory, Menhir writes the text of its relationship facts once more. That write now checks, in the same step, that no erase has run or is running in the namespace since the text was read. If one has, nothing is written and the memory is processed again. Before, the write could put erased text back.
- A fact that is waiting for its text to be rebuilt after an erase is left alone.
- The write now finds its facts through the relationship index instead of scanning every relationship.

## 2026-12-23 - Feature: split a person into two and undo it

- New backend ops `request_entity_split` and `request_entity_split_undo` (operator tier) on the protocol, the in-process runtime and the HTTP client. A split embeds the new name, moves the picked episodes' mentions, fully sourced facts and claims to a new person in one fenced journaled statement, and records a keep-separate decision so the pair is not merged automatically again. Undo reverses a committed split. Both preview unless `execute` is exactly `True`; refusals use stable codes and carry no new name. A split is refused before anything is journaled when an erase of the person or a picked episode is unfinished, or finished while the split was being planned. After an erase, undo waits until the affected person's text has been rewritten (`source_rederive_pending`).
- `review_split` (operator tier, curate, catalog 8) gains decisions `split` and `undo` beside `same_person` and `clear`, and becomes destructive-hint. `split` takes `entity_uuid`, `episode_uuids` and `new_name`; `undo` takes `op_id`, and without it `entity_uuid` lists that entity's standing split op ids through `op_id_required`. An argument that does not belong to the chosen decision is refused by name (`invalid_argument`). Split and undo preview by default and report counts, what stays on the original, and the pending scalar warning. Refusals carry uuids, codes and counts only.
- `review_inbox` shows one line per side of a split suggestion with its episode uuids (capped at 10) and points at the new `review_split` arguments. `.agent/endpoints.md` and `README.md` document the arguments, preview default, undo and limits.

## 2026-12-23 - Erases blank the text of every dependent View version (ADR 0028 step 4, #901)

- All four erase paths (single memory, namespace, and the turn-evidence purge on both engines) now
  leave a View built from the erased memory as an empty node. Its text, values and subject names
  are removed from every version (current, superseded and retired), including text that came from
  other memories, and the node keeps its identity and retire stamp.
- Current-value and value-history Views (`scalar_state`, `scalar_history`) can be rebuilt from what
  is left when consolidation runs with scalar state enabled. Timelines, counters and admission
  records are not rebuilt.
- Views retired by erases done before this change are not yet cleaned. Docs updated in
  `docs/your-data.md` and `.agent/data_models.md`; ADR 0019 decision 6 is amended with a note
  pointing to ADR 0028.

## 2026-12-23 - Todos, reminders, candidates and artifacts refuse writes an erase forbids (ADR 0028)

- `add_todo`, `add_candidate` and `add_memory` with a dated reminder now refuse a write that an erase forbids, answering `erase_in_progress` (try again later) or `erased` (do not retry). They also refuse while an erase is running in that namespace, and a candidate erased by a namespace erase is refused when the same source, cluster id and namespace are sent again.
- Todos, their reminders and location rows, dated reminders, candidates, L4 artifacts, and work artifact create, register, attach source, declare from frontmatter and open-question writes now take one erase-checked write admission. Artifact reconciliation reports such a refusal as a skipped action and retries it on the next run.
- `scripts/backfill_todo_locations.py --apply` skips and reports a todo whose namespace is being erased.
- Not covered: todos and reminders carry no retry key, so the same text sent after an erase is stored as new; a candidate absorbed by a merge loses its own key; a citation of something removed by a namespace erase is not recognised; after an erase, startup reconciliation can register documents still on disk again.

## 2026-12-23 - Value views are rebuilt just after an erase reopens writes

- When an erase removes a source of a value view, the view is rebuilt just after writes to the
  namespace open again, so it can be missing for a moment.
- If that rebuild fails, or another erase holds the namespace, a scheduled job repeats it, even when
  scalar processing is off.

## 2026-12-23 - An erase keeps a hashed record of the retry keys it removes (ADR 0028 decision 2)

- `src/menhir/infrastructure/erased_key_records.py` and `src/menhir/services/erasure_coordinator.py`: Before an erase deletes a memory or a namespace, it stores a SHA-256 hash of each turn key and ingest key it is about to remove, with the namespace name and the operation id. No erased text is stored. A reset stores nothing. Nothing reads these records yet; a later change uses them to stop a retried write from bringing erased text back. If they cannot be stored, nothing is deleted and the erase is retried.
- `src/menhir/infrastructure/schema.py` and `src/menhir/infrastructure/falkor_schema.py`: Two new required indexes. An existing install creates them at its next start.
- A namespace reset left unfinished by an older release counts as an erase, so finishing it after the upgrade records its keys. Do not finish it on 0.3.22 (see v0.4.0 above).

## 2026-12-23 - A retried memory write can no longer bring erased text back (ADR 0028)

- `src/menhir/services/ingest_intake.py` and `src/menhir/infrastructure/episode_lifecycle_pending.py`: Every new episode now passes the erase check. Once an erase has removed a memory, repeating the call with the same `idempotency_key` is refused. While an erase is running, no memory is stored in that namespace, with or without a key. A repeated call is not answered "already stored" during an erase.
- `add_memory` and `add_memory_and_track` refuse with the code `erased` (do not retry; use a new key only if it should be stored again) or `erase_in_progress` (try the same call later). `POST /api/memory` answers 410 or 503 with `Retry-After`.
- `ingest_document` and `ingest_project` can store the same content again after an erase, under a derived key. During an erase they refuse with `erase_in_progress`; the document entity or project scan is still written. For a project, run it again with `force=True`.
- `integrations/hermes/menhir/__init__.py`: The Hermes plugin says when an approved memory was refused because it had been erased, instead of asking for the approval to be sent again.
- Not covered: `TEMPORAL` memories with `valid_at`. The added cost of the namespace fence lock has not been measured.

## 2026-12-23 - A retried turn capture can no longer bring erased text back (ADR 0028)

- `src/menhir/infrastructure/base/graph_writes.py`: Once an erase has removed a captured turn, sending it again is refused, also after the erase has finished. While an erase is running, no turn is stored in that namespace.
- `src/menhir/api/server_support.py` and `src/menhir/core/backend_client.py`: `POST /api/turn-evidence` now answers 410 (`erased`, do not retry) for erased content, and keeps 503 with `Retry-After` (`erase_in_progress`) for a running erase. Before, both answered 503.
- A producer that sends neither `prompt_id` nor `turn_key` is also refused when it captures the same text again in the same session, source and directory.
- `src/menhir/infrastructure/falkor_publish.py`: On FalkorDB, captures that wait behind a publish can no longer stop that publish from checking whether it was committed after a dropped connection.

## 2026-12-23 - blank Views left behind by older erases

- A new command, `menhir erasure-blank-views [--apply] [--json]`, blanks the Views that erases done before this version retired but left with their text, including older versions linked to them by `SUPERSEDES`. It also clears leftover subject names and error text on View repair receipts.
- The command previews by default and prints only counts (and View uuids with `--json`). `--apply` blanks permanently and cannot be undone. It cannot find an older version that is not linked to an erased View, such as one that was already replaced before the erase by a View that is still in use.
- View repair receipts now record an error type name, a fixed message, or the missing field or View kind names, not the exception message.

## 2026-12-23 - Fix: a pinned client cannot change a shared artifact or todo (#941)

- `src/menhir/core/tenancy.py`: adds `foreign_object_write_refusal`, the ownership check for a write. It does one unscoped lookup and requires the stored namespace to be exactly the caller's, because artifact and todo reads widen a scoped lookup to the shared default namespace. Each write-guard refusal says what failed, that nothing was changed, and what to do instead; records that keep the read rule keep its existing refusal text. `require_own_object` gains an `exact` flag, default False (the read rule); the backend's artifact and todo write helpers pass True.
- `src/menhir/core/backend_runtime_admin_ops.py`: the backend `supersede_artifact`, `link_artifacts` and `relocate_artifact_source` now check ownership themselves with the same rule. Before, they checked nothing; only the internal backend route's refusal of pinned clients kept them closed there.
- `src/menhir/mcp/ownership.py`: exposes it to tools beside `foreign_object_refusal`.
- `src/menhir/mcp/tools/ops/supersede_artifact.py`: both artifacts must now be exactly the caller's. Before, a client pinned to one namespace could supersede two shared artifacts, which moved the old one to SUPERSEDED for every client.
- `src/menhir/mcp/tools/ops/relocate_artifact_source.py`: the artifact must be exactly the caller's.
- `src/menhir/mcp/tools/ops/link_artifacts.py`: the source must be exactly the caller's. The target may still be the caller's own or shared, as the domain's namespace rule allows, and is still refused when it is another client's.
- Todo writes follow the same rule, as `close_stale_todos` already did. `close_todo`, `supersede_todo`, `resolve_todo` and `reopen_todo` (MCP tools), and `close_todo`, `delete_todo`, `supersede_todo`, `resolve_todo` and `reopen_todo` (backend methods), now refuse a shared default-namespace todo for a caller scoped to another namespace. **Behaviour change:** a pinned client that used to close or update shared todos is now refused. A client pinned to `default` still owns default todos. Records the write only points at keep the read rule (the caller's own or shared, never another client's): the replacement in `supersede_todo`, the todo and memory in `link_memory_to_todo`, and the memory in resolve and reopen. A shared-record refusal uses the existing `outside_namespace` code; its message names the shared namespace.
- `src/menhir/mcp/tools/ops/review_inbox.py`: for a scoped caller, a stale shared todo is marked `[shared: read-only here]`, and the action hint says it applies to the caller's own todos only.
- `src/menhir/mcp/tools/ops/list_todos.py`, `src/menhir/mcp/tools/ops/get_todo.py`: for a scoped caller, a shared todo is marked `[shared: read-only here]`, and `list_todos` explains the mark. `src/menhir/core/tenancy.py` adds `read_only_for_scope` and the mark, so the listings and the write guard use one rule.
- `src/menhir/cli/hook.py`, `src/menhir/cli/output.py`: the session bootstrap's `### TODOs` list marks a shared todo the same way for a pinned client. An unpinned client's list is unchanged, because its tools can still change shared todos.
- The five todo tools' docstrings document `namespace`.
- `.agent/data_models.md`: states the write rule beside the read rule.
- The three artifact tools' docstrings now document `namespace`. Connected clients see the new text only after they reconnect or reload their tool list.
- A stored namespace that is missing, NULL or blank reads as the default namespace, as `normalize_namespace` and the todo readers read it.
- Unpinned callers that pass no namespace are unchanged. An unpinned caller that passes a namespace now gets the exact rule too, as `transition_artifact_status` already gives it, and can no longer change a shared artifact or todo under that namespace.
- `tests/test_write_ownership_exact.py`: new tests for the guard, the artifact and todo tools, the backend methods, and the internal backend route's existing refusal of these writes for a pinned client. `tests/core/test_todo_close_delete_ownership.py`: the test that pinned shared-todo writes as intended now expects them refused, and a client pinned to `default` still closes default todos. `tests/test_object_ownership_at_load.py`, `tests/mcp/test_error_contract_ops.py` and `tests/test_namespace_argument_discipline.py` now know the write guard and return a namespace from their fake lookups.

## 2026-12-23 - Fix: the Explorer refuses a client pinned to one namespace (#1562)

- `src/menhir/explorer/explorer_app_helpers.py`, `src/menhir/api/route_tools.py`: a client pinned by `MENHIR_CLIENT_NAMESPACES` now gets 403 on every Explorer data route, including the bench packet route. Explorer reads take no namespace, so such a client could read every namespace. This includes a client pinned to `default`; to declare a client without pinning it, use `MENHIR_KNOWN_CLIENTS`.
- Unchanged: unpinned clients, `/api` and MCP, and direct loopback requests to the Explorer (SSH tunnels included), where the server does not read client identity, so no pin applies.
- `tests/test_explorer_namespace_pin.py`: new tests through the real auth middleware and Explorer mount.
- `docs/security-posture.md`, `docs/runbooks/local-operator-hardening.md`: state both Explorer refusals and the loopback exception.

## 2026-12-23 - FalkorDB parity fixes (#1509, #1335, #1533, #1566)

- On FalkorDB, stamping the world-end expiry used Neo4j's `datetime()`, which FalkorDB does not have; it is now written by its own FalkorDB statement. The direct persist path, which production does not currently use, had the same fault and is fixed too.
- On FalkorDB, a quarantined held projection row is now superseded when its target is marked dirty again, or when reconciliation drops the target, as on Neo4j. Reconciliation still stops on a quarantined row whose stored target cannot be decoded, on both engines; marking the target dirty repairs it.
- Publishing a project name on FalkorDB checks ownership and writes the project in one command; this is now documented and covered by a race test, with no behaviour change and no lock added.
- The FalkorDB decay delete now bridges the neighbours and deletes the node in one command, so a failure cannot leave a bridge behind; when FalkorDB rejects the command with one of the listed statement errors, the journal row now closes as rolled back instead of staying prepared.

## 2026-12-23 - Feature: review merge proposals from the inbox and a new `review_merge` tool

- New MCP tool `review_merge` (operator tier, curate, catalog 7) answers one identity proposal for a pair `(keep_uuid, merge_uuid)`: `approve` runs the journaled merge saga and reports its operation id, `keep_separate` records a durable decision so the pair is never merged, and `clear` removes a stored decision. A merge can be undone with `scripts/unmerge.py`. Refusals use stable codes (`invalid_argument`, `no_proposal`, `not_found`) and echo no stored text.
- New backend ops `list_merge_proposals` (readonly) and `decide_merge_proposal` (operator) on the protocol, the in-process runtime and the HTTP client, beside `list_entities` and `approve_candidate`. The runtime resolves the namespace as `list_entities` does, runs the blocking reads and the saga off the event loop, and uses the correlation service's own `merge_coordinator` property rather than building a second coordinator. A pinned client's silo is forced onto both ops.
- `review_inbox` gains a "Possible duplicate people" section: for each pair it shows both uuids and which one is kept, the sources, the recorded similarity and identity confidence when present, and one line per person (names, relations, first/last seen, one sample fact). Every value is passed through `excerpt()` and the section opens with the same unreviewed, untrusted banner as Candidates; the footer points at `review_merge`. A capped scan shows `at least N` and never claims `none` when it found nothing. A server without the new op shows only this section as unavailable. The per-section read budget is lowered to 16s (six sequential reads stay inside the 120s call budget).
- Registered `review_merge` everywhere `review_candidate` is: the tool profile catalog (7, curate), the keyless default-deny set, the feature taxonomy, the client-policy fixture, `.agent/mcp-tools.yaml`, `.agent/concept-ids.yaml`, `.agent/endpoints.md` and `README.md`.

## 2026-12-23 - merging and undoing a merge respect erases (ADR 0028 step 3)

- A merge or a merge undo (including the legacy undo) that started before an erase no longer writes the erased text back into the graph. The graph write is refused and the operation ends as `FAILED`, so the two entities are free for a later attempt.
- The operation journal no longer accepts a new merge or undo entry holding text of an item an erase has since removed; the call reports `PREPARE_FAILED`. Running it again reads the current data.
- The stored merge history skips a merge whose text an erase removed while the merge ran.
- An undo refused this way reports `UNMERGE_REFUSED_BY_ERASE`; a refused merge reports `MERGE_REFUSED_BY_ERASE_FENCE`. A replayed merge or undo that an erase has overtaken is closed as `FAILED`, and the dry run predicts it.
- Merge and undo entries that were still `PREPARED` when this version was installed carry no erase marker: if their change was already applied they are marked committed, otherwise they are closed as `FAILED` and can be run again.
- A merge write now waits its turn behind other writes to the same namespace, and any erase finishing in that namespace while a merge or undo is in flight refuses it.
- An undo dry run, including the legacy undo preview, reports the refusal the live undo would get.
- Startup recovery reports a merge or undo it closed because of an erase as `CLOSED_UNAPPLIED` (`closed_unapplied` in a coordinator's sweep). It does not block write readiness.
- `scripts/backfill_merge_audit.py` now counts only stored entries as backfilled and prints a separate count of those not stored: an erase covers them, they carry no namespace, or the write failed.

## 2026-12-23 - Fix: a pinned client cannot delete, reset or promote another namespace by naming it (#1642, #1380)

- `src/menhir/core/tenancy.py`: adds `NAMESPACE_TARGET_OPERATIONS` (`delete_namespace`, `reset_namespace`, `promote_namespace_scope`) and `namespace_target_refusal`, the one refusal both surfaces below use. `require_namespace_target` uses it too.
- `src/menhir/api/routes_handlers.py`: the internal backend route refused nothing here. It rewrote a pinned client's request to delete, reset or promote another namespace into a request on the client's own, which then ran. It now returns 403 before anything changes, and before the destructive-operation audit record. Naming its own namespace, or none, still acts on the client's own namespace, and filters still force the pin.
- `src/menhir/mcp/contracts_tool.py`: the same refusal for the `delete_namespace` MCP tool, as an `outside_namespace` error, also before the audit record. Unpinned clients are unchanged.
- `tests/test_namespace_target_pin_refusal.py`: new tests with a real pinned request session, covering both surfaces, the audit record and the unchanged filter behaviour.
- `tests/test_backend_build_ops.py`: the promote test that expected the old rewrite now expects the refusal.

## 2026-12-23 - SECURITY.md: namespaces are not a security boundary
- `SECURITY.md` - memory crossing between namespaces is a correctness bug to report as a normal issue, not a vulnerability, matching "Namespaces are not tenancy" in the README.

## 2026-12-23 - Setup checks write nothing, and blank or malformed values are handled safely (#1577, #1659, #1579, #1558, #1456, #1457)

- `src/menhir/config/settings_helpers.py`, `src/menhir/config/settings_model_env.py` (#1577): an empty environment variable now counts as unset. `X=` therefore no longer turns off a feature that is on by default; use `false`. If you used `X=` that way, default-on features that call or download a model come back on, including counting (`MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED`), the anchored time resolver (`MENHIR_ANCHORED_TIME_RESOLVER`) and rerank auto-download (`MENHIR_RECALL_RERANK_AUTO_DOWNLOAD`). The OAuth scope lists, allowed algorithms and trusted proxy peers are the exception, where empty still means none, and a blank auto merge/delete mode, `MENHIR_STARTUP_SCOPE` or `MENHIR_RUNTIME_MODE` is rejected. An API key of only spaces counts as unset.
- `src/menhir/mcp/telemetry/tracker.py`, `src/menhir/infrastructure/telemetry/helpers.py`: a blank `MENHIR_MCP_TIMEOUT` or `MENHIR_TELEMETRY_BUSY_TIMEOUT_S` uses the default instead of crashing at import.
- `src/menhir/config/settings_helpers.py` (#1659): an address that cannot be parsed is now shown as `[unparseable-uri]` instead of being passed through with its credentials. One known limit: a password that starts with digits followed by `/`, `?` or `#` in an `http(s)` address is not redacted.
- `src/menhir/infrastructure/view_embedder.py`: an embedding address that cannot be parsed is stamped as `[unparseable-uri]-<hash>`, so two endpoints do not share a stamp (an address the URL parser rejects outright, such as a malformed IPv6 host, still gets the bare marker). Rows stamped with such an address's earlier value are re-embedded by the next backfill.
- `src/menhir/env_file.py` (#1579): an `ENV_FILE` that does not point to a file now logs a warning. It was skipped silently.
- `src/menhir/cli/up.py`, `src/menhir/cli/cli_setup_apply.py`: `menhir up --check` now reports an embedded store it cannot use or copy as a MISS, names the real store path in failures, says when it would write `docker-compose.yml` or create the state directory, and suggests a command that keeps your options. An `ENV_FILE` that is a directory stops `menhir up`, with or without `--check`.
- `src/menhir/cli/cli_setup_command.py`: `menhir setup --check` no longer creates the state directory.
- `src/menhir/cli/up.py`, `src/menhir/cli/cli_setup_apply.py`, `src/menhir/cli/cli_setup_discovery.py` (#1558): `menhir up --check`, and `menhir` with no arguments, no longer write `.env`, create the state directory, or create or re-save an embedded Falkor store. They print the `.env` changes they would make.
- `src/menhir/services/secret_scan.py`, `src/menhir/infrastructure/secret_scan_queries.py` (#1456): `menhir secrets scan` now reads a node's `kind`.
- `src/menhir/services/secret_scan.py` (#1457): `menhir secrets scan` now reads a node's `type`, and prints it only when it is a short plain identifier with no recognised credential.

## 2026-12-23 - Fix: `menhir sync` sends only what the scanner reads, checks it, and the server checks again (#814)

- `src/menhir/snapshot/sync_scope.py` (new): by default a sync sends only what the structure scanner reads: source files (including code it keeps as file rows, such as `.rb`, `.groovy` or `.sql`, but not shell scripts), dependency and build manifests, READMEs, `CLAUDE.md`, `AGENTS.md` and `.gitignore`. Other tracked files stay on the machine and are declared as `not_selected` omissions. A `.menhir-sync` file at the repository root adds patterns (`*.yaml`, `deploy/*.json`, `docs/`). Patterns are matched by git itself (`git ls-files --cached --ignored --exclude-from=...`), so they follow `.gitignore` exactly; a leading `./` anchors at the root as `/` does, repeated `**` segments are collapsed, more than eight are refused, a second approval for one path is refused, a byte-order mark is ignored, a tracked file that is missing but out of scope is not counted as deleted, and a `..` or `.` segment is refused. A line `approve sha256:<digest> <path>` lets one in-scope file a secret rule matches through, for exactly those contents; any edit voids it, and an approval never puts a file in scope. `--allow-path` puts its path in scope too.
- `src/menhir/snapshot/bundler.py`: asks git which tracked files the `.menhir-sync` patterns select, applies the scope, omits an over-limit file a name rule matches (it is never sent) instead of refusing it, then refuses an in-scope file a secret name or content rule matches, unless `.menhir-sync` approves its current sha256; an approval whose digest no longer matches is refused with a message saying the file changed since it was approved. New `approve_secret_paths` writes approvals. When the file-count limit is hit, the error says that files past the limit were not checked. An invalid `.menhir-sync` stops the sync with `snapshot.source.sync_list_invalid`.
- `src/menhir/snapshot/policy.py`: the name rules refuse `credentials`, `.git-credentials`, `kubeconfig` and `*.kubeconfig`, `.kube/config`, `.docker/config.json`, `service-account*.json`, `*.tfvars`, Terraform state and its backups under any name, `*.ovpn`, renamed SSH private keys such as `id_rsa_work`, `id_rsa~` or `id_rsa2`, and every file under `.ssh/`, `.aws/`, `.azure/`, `.gnupg/`, `.secrets/`, `.config/gcloud/` or `.config/gh/`. A content check finds a private key block however its line breaks are written, a base64-encoded key such as a Kubernetes `tls.key` at any offset, wrapped or not, including one after a certificate in a combined bundle, AWS access key ids, and common access tokens (GitHub, GitLab, Slack, Stripe, Anthropic, OpenAI and Google). New text patterns redact credentials (keys, AWS ids, GitHub, GitLab, Slack, Stripe, Anthropic, OpenAI and Google tokens) from free text.
- `src/menhir/snapshot/observation.py`, `src/menhir/mcp/tools/ingest/observation_staging.py`: an observation's free text (signatures, docstring lines, descriptions, routes, dependency names, reference evidence) is redacted before it is sent, and the server refuses one that still holds a credential with `observation.secret`. The server also refuses an observation that lists a secret directory.
- `src/menhir/snapshot/protocol.py`, `src/menhir/snapshot/protocol_records.py`: the manifest carries `allowed_secret_paths`, the paths a user approved in `.menhir-sync` or with `--allow-path`, only when there are any, so other manifests are unchanged. `BUNDLE_POLICY_VERSION` is 2. New omission reason `not_selected`.
- `src/menhir/snapshot/extraction_writer.py`, `src/menhir/snapshot/extract_worker.py`: extraction refuses a snapshot whose content holds a secret name or contents (`snapshot.extract.secret_risk`) unless the manifest approved that path. Extraction is not yet wired into the server's receive path; this makes the check part of its contract.
- `src/menhir/infrastructure/project_scanner_core.py`: `SCANNER_SCHEMA_VERSION` is 15. The new name and directory rules also leave those files out of local ingest, so they are removed from the local structure graph on the next scan.
- `src/menhir/cli/sync.py`: new `menhir sync --approve FILE` prints the approval line for a file's current contents, for the user to add to `.menhir-sync`; it writes and sends nothing. The preview lists files kept on the machine and paths sent although a rule matched, and a refusal suggests `--approve` with the path as typed from the current directory; `--approve` also takes a path from the repository root, records git's spelling of it, refuses a file git does not track or a sync leaves out (over the per-file limit, under a skipped directory), refuses a name an approval line cannot hold, and says when a file would still be kept local, with an anchored, escaped pattern line to add. Suggested commands are quoted for the user's shell.
- `src/menhir/mcp/tools/ingest/observation_staging.py`: the upload's sealed check also reports `observation.secret` with the credential message, instead of `observation.invalid`.
- `docs/post-install.md`, `scanner/README.md`: describe the scope, `.menhir-sync`, approvals, the checks and the redaction.
- `tests/test_candidate_service.py`, `tests/test_promote_memory.py`, `tests/test_retire_judge.py`, `tests/test_signature_literal_elision.py`: their fake tokens are built at runtime, so syncing Menhir itself needs no approvals.
- `tests/snapshot/test_secret_filter_814.py` and updated snapshot tests: the scope, the list, the name, directory and content rules, redaction, and the server checks.

## 2026-12-23 - Feature: suggest people who may be two

- `review_inbox` gains a "People who may be two" section. It lists a person whose relations to the user conflict: two relations one person cannot hold (brother and uncle), or a family relation and a work relation that share no episode. Compatible roles are not listed: two partner roles, a role and its generic form, or a role and its step form. Suggestions are computed on read; nothing is written and nothing is split. The per-section read budget is lowered to 13s (seven sequential reads stay inside the 120s call budget).
- New MCP tool `review_split` (operator tier, curate, catalog 8) answers a suggestion: `same_person` stops it being listed and `clear` removes that record. It cannot split an entity yet. The new backend ops are `list_split_suggestions` (readonly) and `decide_split_suggestion` (operator), and a pinned client's silo is forced onto both.
- Limits: detection reads the newest 2000 mentions that carry a relation word and the newest 2000 facts between the user and a person, and the section says `at least N` or `unknown` when a cap was hit. An ended fact is not evidence.

## 2026-12-23 - Fix: a "now" question no longer hides memories unrelated to it (#568, #1253)

- `src/menhir/services/replaced_value_match.py`: new. On a current-state question, recall leaves out a memory of an outdated value when a current one exists. It chose those memories by source message alone, so an old weight in a message also hid the job and the sister named in that message. A memory is now left out only when its own text states the old value, names the topic of its slot, has no other topic word than that value, its slot and the original quote use, and has no other number. A quote with more than one clause is not used.
- `src/menhir/domain/scalar_view_suppression.py`: a memory without that check stays, and the question's subject is compared with the value's subject. The subject came from the value itself before, so the check always passed.
- `src/menhir/services/recall_support_frontier.py`, `recall_pipeline_run.py`: suppression and View injection resolve the question's subject with the same function. Injection is unchanged.
- `src/menhir/infrastructure/typed_assertion_write_repository.py`: the provenance read also returns the subject's name and the quote behind the old value.
- Recall still leaves out outdated values by default. An old value now appears beside the current one more often, when the memory holds another fact or words the value differently from the original message.

## 2026-12-23 - typed assertions respect erases (ADR 0028 step 3)

- A typed assertion read from text before an erase is no longer stored after that erase starts, including when the erase has already finished. This covers the scalar and counting lanes, the pending-binding repair and the fold-flag replay script.
- A namespace with an erase running is skipped before any model call. A namespace whose write is refused keeps its reading cursor, retires no earlier readings and is read again by a later run; other namespaces and the repair passes continue.
- A reading grounded on an item that carries an erasure marker is skipped on its own; the rest of its page is stored.
- Consolidation results report `scalar_namespaces_erase_refused` and `counting_namespaces_erase_refused`, and the pending-binding repair summary reports `refused`.
- Any erase that starts or finishes in a namespace while a page is being read makes that page be read again, which spends those model calls a second time.

## 2026-12-23 - value views respect erases (ADR 0028 step 3)

- A value view is no longer rebuilt from memories that were erased while the rebuild was running.
- A view update that arrives while an erase is running in the same namespace now waits and is repeated later.
- Views written by projection extensions follow the same rule. An extension needs no change unless it records a view outside its work item's namespace; it must then pass `read_epoch`.

## 2026-12-23 - A conflict cannot be resolved into text that is still waiting to be rebuilt (ADR 0028 decision 1)

- `src/menhir/infrastructure/publish_fence.py`: After an erase, a shared memory keeps a flag until its text has been rebuilt. Until then Menhir now refuses a write that reads or writes that text. Resolving a conflict with `replace` or `discard_new` is refused (`erasure_fence`) while the kept or a removed memory is waiting; `keep_both` still works. The wait can be long, because it ends only when the rebuild has run. If the rebuild has used up its attempts, it does not end, and `keep_both` is the way to resolve the conflict.
- Approving a candidate whose subject is waiting is still refused, as before, because the subject cannot be read until the rebuild has run.

## 2026-12-22 - Harden conflict list/resolve preview, suppression warnings, and Falkor action validation (#1581 Group 1)

- `src/menhir/mcp/tools/conflict/list_conflicts.py`: Order conflict group members oldest-first when `created_at` timestamps are present and generate `PROMOTED`-safe `suggested_resolution` payloads (`S4.2.3 F02`).
- `src/menhir/mcp/tools/conflict/resolve_conflict.py`: Predict `PROMOTED` removal / empty-removal refusals and accurate `group_clear_count` in dry-run previews (`S4.2.3 F03`), log suppression write failures at `WARNING` and report `suppression_failures` (`S4.2.3 F04`), look the group up directly by `group_id` and skip the post-resolve lookup when all members resolved (`S4.2.3 F06`).
- `src/menhir/infrastructure/falkor_backend/_consolidation_cypher_resolve.py`: Validate `action` against `{"keep_both", "replace", "discard_new"}` in `resolve_conflict_group_falkor` (`S4.2.4 F01`).
- `tests/test_conflict_tools.py`, `tests/test_conflict_resolve_tx.py`: Add unit regression tests for `S4.2.3 F08` and `S4.2.4 F06`.

## 2026-12-22 - Exclude retired/erased/view/structural nodes from promote_memory and conflict-status writes (#1581 Group 2)

- `src/menhir/infrastructure/memory_queries_retention.py`: Exclude retired, erasure-marked, derived-view, and structural nodes in `promote_memory` (`S4.1.2 F01`).
- `src/menhir/infrastructure/consolidation_queries_conflict_status.py`: Exclude retired and erasure-marked members in conflict-status writes (`S4.2.2 F01`) and scope `remaining_uuids` in `remove_conflict_member` to the caller's tenant (`S4.2.2 F02`).
- Neo4j and FalkorDB conflict writes: Retired and erased members no longer block removing a false positive or ageing out a settled group; members of other namespaces and protected members still do.
- `tests/test_promote_memory.py`: Add unit regression tests for the new Cypher guards.

## 2026-12-22 - Close namespace gaps in provenance joins, artifact relationships, and Falkor todo CREATED_FROM (#1581 Group 3)

- `src/menhir/core/backend_protocol_ops.py`: Add optional `namespace` parameter to `OperationsBackend.fetch_node_receipts` (`S4.1.5 F03`).
- `src/menhir/infrastructure/memory_queries_provenance.py`: Apply `tenant_scope_cypher` to `epi`, `receipt`, and `TurnEvidence` joins in `_fetch_result_provenance_impl` (both Neo4j and native branches) (`S4.1.6 F01`).
- `src/menhir/infrastructure/base/work_artifact_base_relationships.py`, `src/menhir/infrastructure/memory_graph_adapter_work_artifacts.py`, `src/menhir/core/backend_protocol_todos.py`, `src/menhir/core/backend_runtime_admin_ops.py`, `src/menhir/mcp/tools/ops/get_artifact_relationships.py`: Thread optional `namespace` into `get_artifact_relationships` / `artifact_relationships` and scope all four relationship queries (`S4.3.2 F11`).
- `src/menhir/infrastructure/falkor_backend/todos_and_artifacts_todo_create.py`: Add `tenant_scope_cypher("ep")` predicate to the Falkor `CREATED_FROM` episode match (`S4.3.5 F14`).

## 2026-12-22 - Guard reconcile _apply_one failures, conflict_limit/contradictions truncation, and Falkor constraint errors (#1581 Group 4)

- `src/menhir/services/artifact_reconciliation_service.py`: Catch per-action exceptions around `_apply_one` so a single write failure records a skipped outcome (blocking cursor advance) instead of crashing the apply loop (`S4.3.4 F05`).
- `src/menhir/infrastructure/memory_graph_adapter_work_artifacts.py`, `src/menhir/mcp/tools/ops/audit_artifact_corpus.py`: Guard `int(conflict_limit)` against invalid/bool inputs and report `contradictions_truncated` in both the adapter payload and audit tool output (`S4.3.4 F15`).
- `src/menhir/infrastructure/base/work_artifact_base.py`, `src/menhir/infrastructure/base/work_artifact_base_register.py`, `src/menhir/infrastructure/falkor_backend/todos_and_artifacts_work.py`: Add `_is_constraint_error` hook and implement it on `FalkorWorkArtifactRepository` for Falkor `ResponseError` uniqueness violations (`S4.3.2 F06`).
- `tests/test_artifact_reconciliation_entrypoints.py`: Add unit regression tests for all three fixes.

## 2026-12-22 - Scrub candidate source/type/evidence_strength and todo source before persistence (#1581 Group 5)

- `src/menhir/infrastructure/candidate_repository.py`: Scrub `source`, `type`, `candidate_type`, `kind`, and `evidence_strength` in `normalize_candidate_inputs` and persist `normalized.source` in `add_candidate` (`S4.1.1 F02`).
- `src/menhir/infrastructure/todo_repository_create.py`, `src/menhir/infrastructure/falkor_backend/todos_and_artifacts_todo_create.py`: Scrub `source` before persisting `:Todo` nodes on both Neo4j and Falkor backends (`S4.3.5 F09`).
- `tests/test_candidate_service.py`: Add unit regression tests verifying secret scrubbing for both paths.

## 2026-12-22 - Preserve context warden fields, allow recent_limit=0 on bootstrap/context, and normalize recall_history namespace (#1372)

- `src/menhir/api/routes_support_context.py`, `src/menhir/api/routes_bootstrap.py`: Add `warden_status` and `warden_notice` to `ContextResponse` (with `response_model_exclude_none=True`) and forward them from `POST /context` (`S3.5.2 F04`); allow `recent_limit=0` on `BootstrapContextRequest` and skip `fetch_recent_memories` when zero (`S3.5.2 F10`).
- `src/menhir/mcp/tools/recall/recall_history.py`: Normalize a non-empty `namespace` before passing it to `backend.recall_history`, `namespace_note`, and `log_context`: surrounding whitespace is stripped and a whitespace-only value resolves to `default` instead of searching every namespace; an omitted or empty value stays unscoped (`S3.5.3 F05`).
- `src/menhir/services/context_builder.py`: Add `warden_status` (only when `include_warden_status` is set) and `warden_notice` to `ContextResult`, so the real backend returns the fields `POST /context` forwards (`S3.5.2 F04`). `src/menhir/core/backend_runtime_data_ops_recall.py` omits them from the `build_context` payload when unset.
- `tests/test_api_routes.py`, `tests/test_recall_history.py`: Add regression tests for all three fixes.
- `tests/test_context_builder.py`, `tests/test_backend_roundtrip.py`: Cover the warden fields on the real builder and the real `POST /api/context` path, and that MCP `build_context` text does not change.

## 2026-12-22 - Entity registry: review fixes before merge

- **Deploy precondition:** a deployment whose client policy lists tools explicitly (v1/v2 policy file) must add `get_entity_profile` and `list_entities` to it before this image is deployed, or startup refuses the policy.
- **Prompt change where `MENHIR_ENTITY_TYPES` is already on:** the Person and Organization type descriptions changed without a new contract version. With the switch off (the default) extraction is unchanged.
- Entity lookups (profile, list, kinds, facts, mentions, identity evidence, relation lookup, approval subject lookup) no longer serve a row that is tombstoned, withheld, named by an erase marker, or in a silo that is being erased. Both graph engines.
- Structured candidate approval: evidence text is written only under the erasure copy fence, so an erase during approval cannot be followed by a write of the erased text. Every evidence episode an attempt created is found again by its ingest key, so a reject erases it. A reject that cannot finish yet answers with its phase and can be repeated.
- The Explorer shows what an approve or reject did, instead of removing the row whatever the answer was. A client newer than its server reads the old boolean `reject_candidate` answer.
- Entity merge: with parallel mention edges for one episode, a surface that one edge already holds is no longer copied to the others, so unmerge restores each edge exactly.
- Identity match (off by default): a pair the evidence excluded is also vetoed by the Menhir identity gate, telemetry reports the filtered scores, and one warning names the switches it needs. `MENHIR_ENTITY_PROFILE_RECALL` rejects unknown values instead of reading them as off.
- Known limits: a reject waits for a running evidence episode to finish enriching (up to 24 h while enrichment is down); the cost of the profile tools on an entity with very many mentions is bounded by row caps but not measured in production.

## 2026-12-22 - An incomplete erase names every reason

- An erase that found nothing left to delete now still finishes as `erased_incomplete` when its own graph work could not cover something (`unknown_provenance`, `merge_audits_unscrubbed`, `twin_missing`). Before, the reasons were stored and the erase reported `nothing_to_erase`. Such an erase also lists the failed checks over the whole sidecar. Those checks alone do not turn a true no-op into an incomplete erase. A replay is different: it finishes an erase that had begun, so they can still make it incomplete.
- A failure to drop the purged observations is now reported as the reason `observation_drop_failed`. Before, it was only logged. A failed drop makes REST answer `deleted: false`.
- `delete_memory` no longer says a memory was erased when nothing was found, and it names the reason codes that have no sentence of their own. `delete_memories` rows carry `incomplete_reasons` when there are any.
- Live startup recovery logs one warning for replayed erases that are incomplete: op ids and reason codes, at most 20, plus the total. They do not block startup.
- `delete_namespace` now returns `incomplete_reasons`, a list of reason codes. `complete` is the field to check: an empty list does not prove the erase was complete.

## 2026-12-22 - Unfinished erasures are retried automatically

- Menhir now retries an erase that did not finish, first after about a minute and then less often, up to once an hour. This works in every startup mode once the server has started. With `MENHIR_SAGA_RECONCILE_STARTUP_MODE=live`, an unfinished erase whose old server cannot be proven gone still stops the start until its claim token is attested (`menhir saga attest`).
- After 8 failures the erase is set aside for review, and writes that were blocked stay blocked. See it with `menhir saga list --state NEEDS_REVIEW` and finish it with `menhir saga complete-erasure`.

## 2026-12-22 - An erase reports `bounds_incomplete` when its purge boundary omits a table

- A namespace erase whose stored purge boundary has no entry for a sidecar table that exists and has an integer key (for example a table created after the erase began, with the boundary written by an older build) now finishes as `erased_incomplete` with the reason `bounds_incomplete`. Before, the rows already in that table stayed in place and the erase could report complete. Nothing beyond a known boundary is deleted; the reason is recomputed on every replay.
- Boundaries captured from now on record an explicit 0 for a table that does not exist yet, so a table created later does not raise the reason.

## 2026-12-22 - A failed erase keeps writes blocked and is retried

- If `erase_memory` or `delete_namespace` fails before the graph delete is done, writes that derive from stored memories in that namespace now stay blocked until the erase has finished. Before, some failures (for example during the graph delete) reopened the namespace with the erase half done.
- The caller gets `Erase <id> did not finish.` with the erase id, instead of the underlying error. The message says writes stay blocked only when they are blocked, and ends with `Menhir retries it automatically.` The HTTP API answers 500 with code `erasure_unfinished`.
- A retry of a namespace erase deletes only what the erase listed when it started. If the namespace holds anything else by then, the erase is set aside for review (`menhir saga list --state NEEDS_REVIEW`) instead of deleting it. Finish it with `menhir saga complete-erasure`, adding `--include-newer` to delete the newer memories too.
- After the upgrade, the first replay of a namespace erase that an older version left unfinished (graph delete not recorded, memories still in the namespace) moves it to `NEEDS_REVIEW` and blocks that namespace's derived writes until an operator finishes it with `menhir saga complete-erasure ... --include-newer`.
- The erase journal records the type of a failure only, not its message.

## 2026-12-22 - Finishing an erase by hand says what it does

- An erase that the write fence refuses for tenancy, on its first attempt and before the fence closes, is now recorded as `FAILED` instead of staying unfinished. The same request can be sent again.
- The `menhir saga complete-erasure` dry run prints `newer_members`: memories stored after the erase that an earlier `--include-newer` run added to it. They will be deleted too.
- `menhir saga clear-review --to COMMITTED` on an erase replies with a warning: some text may remain, and writes open again.
- Messages about an unfinished erase now say that Menhir retries it automatically, that no restart is needed after attesting a killed process, and that writes may stay blocked until an operator finishes it.
- A namespace erase that could not list its members no longer says that nothing was deleted.

## 2026-12-22 - Sending a namespace erase again continues the unfinished one

- If `delete_namespace` failed, send the same request again. Menhir now continues the unfinished erase instead of refusing. If that erase had already deleted the graph data, memories stored in the namespace since are erased too.
- When it cannot continue, `delete_namespace` returns an error with a `reason` (`erase_in_progress`, `other_erase_unfinished` or `erase_needs_operator`), the erase id and what to do (REST: 409, `code: "erase_refused"`). If the continued erase had already started, it may have deleted some of the data.
- An erase that cannot start (`prepare_failed`) is now the same error. `reset_namespace` and the phase-3 reset then purge no turn evidence.
- While a namespace erase is unfinished, deleting a single memory of that namespace is refused with `namespace_erase_unfinished`. Try again after the namespace erase has finished.
- A failed erase of a single memory no longer makes a later erase of its namespace stop and ask for an operator.

## 2026-12-22 - Let long FalkorDB statements finish

- On FalkorDB, a statement that ran longer than 5 seconds, such as deleting a very large namespace, failed with a timeout even though the database was still working on it. That limit was a default of the redis library, not a Menhir setting, and it is gone. Limits that Menhir sets itself still stop a slow read. FalkorDB ignores them for writes, so a write that never finishes now waits instead of failing after 5 seconds, and other statements can wait behind it.

## 2026-12-22 - Make large namespace erases on FalkorDB much faster

- On FalkorDB, the delete of a namespace erase and the counts that run before it took about 1.3 seconds together for 5,000 episodes, instead of 13, in our measurement. For 10,000 episodes they took about 4 seconds. What is counted and erased has not changed.

## 2026-12-22 - Time limits on FalkorDB writes now take effect

- Menhir gives entity merges, unmerges and most View updates a 30-second limit. FalkorDB ignored it, so a slow one could hold up every other write. A write that passes its limit is now stopped and undone, and the operation reports an error. Undoing a very large write can itself take several seconds.
- The 30 seconds include time spent waiting for another write to finish. A merge, unmerge or View update that waits longer than that behind a very large erase can fail when the erase ends, instead of running then. It changes nothing and can be run again.
- A merge, unmerge or metric update stopped this way is closed as failed and releases its locks, so it does not block later work.
- Writes that set no limit, including erases, decay, session deletes and refreshes of a fact View's evidence, still run until they finish. The startup backfill of default values no longer sets a limit, so a large graph can always finish starting.

## 2026-12-22 - A slow graph query no longer stalls other requests

- Some graph queries ran on the server's main loop, so every other request waited until they finished. Recall's check for facts that a current value replaces, queueing or retrying an episode, recording a failed enrichment, the check before a FalkorDB publish, the scalar evidence check and verifier setup at startup now run on a worker thread.

## 2026-12-22 - `ingest-apply --stage projections` waits out a namespace erase

- If a namespace in the run is being erased, `menhir ingest-apply --stage projections --apply` now stops before creating the rebuild work for that batch and prints `Refused: an erase is in progress ...`. Run the same command again once the erase has finished: it continues without duplicating work, or, if the erase removed a subject of the run, asks for a new dry run.

## 2026-12-22 - Counting model calls no longer stalls other requests

- Each chat or embedding call made while an episode is enriched writes its usage to the graph before and after the call. Those writes ran on the server's main loop, so a slow graph made every other request wait. They now run on a worker thread. LLM budgets are still checked before each call is sent, and a call cancelled by shutdown still records its usage.
- A usage row for the local telemetry database is still queued, so a busy or locked database does not delay a model call. During a paid replay migration, a call that times out after its answer arrived keeps the answer, so a resume does not pay for it again.

## 2026-12-22 - Remove dead code around recall (#1286)

- `src/menhir/services/recall_pipeline_run.py`: Label stale anchors through `label_stale_anchors` instead of an inline copy; `stale_anchor_info` is unchanged.
- `src/menhir/services/recall_service.py`, `recall_pipeline_run.py`, `recall_support_adjacency.py`: Remove the `context_node_ids` parameter, which no production caller set.
- `src/menhir/infrastructure/memory_queries_provenance.py`, `memory_graph_adapter_memory_queries.py`: Remove the `context_uuids` parameter of `fetch_adjacency_pairs`; the query returns the same rows for candidate-only calls.
- `src/menhir/services/cross_encoder_rerank.py`, `src/menhir/domain/retrieval_tuning.py`, `src/menhir/domain/recall.py`: Correct plan references and a comment.
- `.agent/audit/units/S3.2.3.json`, `S5.3.3.json`: Update invariants to match.

## 2026-12-22 - Keep recall write-backs inside the recall's namespace (#1369)

- `src/menhir/infrastructure/memory_queries_retention.py`, `src/menhir/infrastructure/consolidation_queries_maintenance.py` and `src/menhir/infrastructure/falkor_backend/_consolidation_cypher_decay.py`: A recall scoped to a namespace no longer changes `last_accessed`, `weight` or `last_traversed` outside it, even when handed a foreign uuid (`S3.2.3 F06`). Edges follow the namespace part of the adjacency read's rule, so the writer accepts legacy unstamped edges inside one silo. A recall with no namespace behaves as before.
- `src/menhir/services/recall_support_adjacency.py`, `src/menhir/services/recall_support.py`, `src/menhir/services/recall_support_rehydration.py`, `src/menhir/services/lifecycle_decay.py`, `src/menhir/services/scheduler_protocols.py`, `src/menhir/infrastructure/consolidation_queries_decay.py`, `src/menhir/infrastructure/falkor_backend/_consolidation_cypher_decay.py`, `src/menhir/infrastructure/falkor_backend/consolidation.py`, `src/menhir/infrastructure/memory_graph_adapter_consolidation.py` and `src/menhir/infrastructure/graph_repository_contracts.py`: The background rehydration a scoped recall schedules no longer flips, rewrites or queues anything for a node outside its namespace (`S3.2.3 F06`).
- `src/menhir/services/recall_support_frontier.py`: A frontier step that fails leaves the ranking explanation empty, not half filled (`S3.2.1 F08`).
- `src/menhir/domain/retrieval_trace_models.py`: Record that a published trace is a detached copy whose inner containers stay ordinary lists and dicts (`S3.2.1 F07`).
- `tests/infrastructure/test_recall_write_scope.py` and `tests/test_s3_c10_frontier.py`: Add write-scope and failed-frontier tests.

## 2026-12-22 - A reset and an erase no longer continue each other (ADR 0028 decision 5)

- `src/menhir/services/erasure_coordinator.py`, `src/menhir/core/backend_runtime_data_ops_delete.py`, `src/menhir/core/backend_runtime_data_ops_admin.py` and `src/menhir/api/routes_handlers.py`: A namespace operation now stores whether it is an erase or a reset, so one that is finished later stays what it was. `reset_namespace` and `POST /api/phase3/reset` store a reset. `delete_namespace` always stores an erase. The route now calls `reset_namespace`, which trims the name before it counts, so a name with spaces around it no longer slips past the 200-node limit.
- `src/menhir/services/erasure_resend.py`: While one is unfinished, a request of the other kind is now refused with `other_erase_unfinished` and deletes nothing: a reset over an unfinished erase, and an erase over an unfinished reset. Before, it continued the unfinished one. The message says so. A row from before this change counts as an erase.
- `tests/test_erasure_reset_mode.py`: Add tests for each case.

## 2026-12-22 - REST memory delete reports the erasure outcome's reason (#1583)

- `src/menhir/api/routes_mutations.py`: `DELETE /api/memory/{uuid}` now calls `backend.erase_memory(uuid)` and replies `{"uuid", "deleted", "reason"}`, with `deleted` true only for a reason in `DELETION_SUCCEEDED_REASONS` and an unfinished namespace erase still refused through `raise_if_refused`. When the outcome has `incomplete_reasons`, the reply carries them too.
- `docs/your-data.md`: Note in the `delete_memory` bullet that the REST reply carries `deleted`, the erasure saga's `reason` and any `incomplete_reasons`.
- `tests/test_api_routes.py`: Update `test_delete_memory` in `TestDeleteAndFlag` to the new reply body and add cases for each erasure reason, an unknown reason, `incomplete_reasons`, and the refused `namespace_erase_unfinished` reply.
- `tests/test_cf165_product_e2e.py`: Correct a docstring that named the old `delete_memory` call path.

## 2026-12-22 - Refuse bad namespaces and bad occurred_at at POST /api/memory, and trim 422 reply entries (#1583)

- `src/menhir/api/routes_ingest.py`: Resolve the namespace once in `ingest_memory`, refuse a namespace that cannot become a graphiti group_id with a 400 before `queue_episode` (the same resolved value is forwarded to the queue), and refuse a non-blank `occurred_at` that is not ISO-8601 with a 400 while still forwarding the original string unchanged. This also refuses writes that used to be stored: with a dotted or padded namespace, assistant-role and `store_only` writes succeeded, while an ordinary write was accepted and failed later in enrichment. All of them now follow the rule the MCP tools already apply. The `/api/turn-evidence` route is untouched so capture hooks sending raw folder names keep working.
- `src/menhir/services/ingest_models.py`: Extract a strict `parse_occurred_at(value: str) -> datetime` doing the `fromisoformat` plus UTC-if-naive step; `_parse_occurred_at` keeps its existing behaviour (None for empty, warning plus None for a bad value) by calling it.
- `src/menhir/api/server_support.py`: 422 reply entries now carry only `type`, `loc`, and `msg`.
- `tests/test_api_routes.py`: Add ingest tests for bad namespaces in the body and in the `x-menhir-namespace` header, padded namespaces with a "Did you mean" suggestion, good/`default`/absent namespaces forwarded unchanged, unparseable `occurred_at` refused, ISO-8601 and blank `occurred_at` accepted, and a dotted capture namespace still accepted on `/api/turn-evidence`.
- `tests/test_validation_error_reply.py`: New tests covering the trimmed 422 reply entries.

## 2026-12-22 - One failed rebuild no longer stops a consolidation page (#1580)

- `src/menhir/services/counting_consolidation_rebuild.py`: an error while rebuilding one subject's Views is now logged and the page goes on, like a rebuild that reports itself incomplete. Before, the error stopped the page before its cursor advanced, so every later pass read the same turns and paid for the same model calls again (`S2.2.5 F09`). The subject's new rows keep `projection_pending` for the repair pass.
- `src/menhir/services/counting_consolidation_run.py`: each scheduled counting pass now first retries the rebuilds still owed on any namespace's counting watermark, without model calls. Before, a subject that only lost rows stayed owed until its namespace had new turns, so in a quiet namespace its View kept the old count. The retry is best effort: a pass that stops at an earlier step does not reach it, a run with explicit namespaces skips it, and erasing captured evidence deletes the namespace's watermark together with its owed list.
- Scalar lane: when turns are re-read under a new perceiver version, it uses the same page rebuild, so an error there no longer stops the whole pass. A retired subject that did not rebuild still holds the cursor. On an ordinary page a rebuild error still stops the pass before the cursor moves, as before.
- `POST /api/phase3/run`: a subject whose Views did not rebuild now gives `ok: false`, with the number in `counting_rebuilds_failed` or `scalar_rebuilds_failed` and in the lane's `failed_lanes` entry. Rebuilds after a counting setting change are included. The scalar lane's repairs after a deletion or a merge do not change the count. A counted rebuild that reports itself incomplete is now logged as a warning.
- `list_counting_owed_namespaces` (Neo4j and FalkorDB): lists the namespaces with owed rebuilds, least recently claimed first.

## 2026-12-22 - Keep durations stated in abbreviated units (#1580)

- `src/menhir/services/typed_scalar_rules_source.py`: `sec`, `secs`, `min`, `mins`, `hr` and `hrs` now convert to seconds. A fact such as "my commute is 25 mins" was dropped as `duration_unit_unresolved` when the model returned the unit as written (`S2.1.1 F02`). The source check already accepted these spellings; both steps now share one table.

## 2026-12-22 - Fix S3 C5 scoring bounds and empty recall traces

- `src/menhir/services/scoring_service.py`: Reject non-finite similarity for rows with no independent source; independently supported rows are kept with neutral similarity. Trace the actual reranked floor decision (#1285): only candidates with a rerank logit bypass the finite-score floor, and dropped tails have no rank or breakdown. A `NaN` `min_similarity` falls back to the default, `+inf` is rejected and `-inf` stays an explicit override. Remove the unused recency default.
- `src/menhir/services/recall_pipeline_run.py`: Drop search rows with a non-finite score (logging how many) before source maps and facet fusion are built, give pending and file-linked copies of them similarity 0.0, and keep opt-in timings and rank diagnostics when recall exits with no candidates.
- `src/menhir/domain/retrieval_trace_models.py`, `src/menhir/core/backend_shared.py` and `src/menhir/services/ranking_explain.py`: Detach completed trace snapshots from scoring state, serialize contributing sources as a sorted list, and report only the weights that acted in ranking.
- `tests/test_retrieval_trace.py`, `tests/test_edge_cases.py` and `tests/test_recall_ranking_strategies.py`: Add and update scoring and trace regression tests.

## 2026-12-22 - Harden user-tier admission gate normalization, turn_id requirement, and tests (#1581 S4.1.4)

- `src/menhir/domain/truth/admission_gate.py`: Deny user-tier claims when `turn_id` is missing or blank (`F02`), normalize `role` and `declarant` with `.strip().lower()` (`F03`), return canonical normalized `effective_source` on grant (`F07`), remove dead `_normalize_text` alias (`F05`), and update docstring to cover `turn_id`, `agent_quoted` denial, and legacy `source_kind=None` handling (`F01`/`F04`).
- `tests/domain/test_admission_gate.py`: Add unit regression tests for missing/blank `turn_id`, case/whitespace normalization of `role`/`declarant`/`requested_source`, and one-sided `session_id`/`namespace` tolerance (`F06`).
- `.agent/audit/units/S4.1.4.json`: Sync invariants `I1` and `I5` with the updated admission gate contract.

## 2026-12-22 - S4 section-audit P3 batch: todo_location, truth vocabulary, candidates, artifacts, promote_memory, and add_todo (#1581)

- **S4.3.6** (`src/menhir/domain/todo_location.py`, `src/menhir/infrastructure/todo_repository_create.py`, `src/menhir/infrastructure/falkor_backend/todos_and_artifacts_todo_create.py`, `src/menhir/mcp/tools/ops/add_todo.py`, `src/menhir/mcp/tools/ops/get_todo.py`, `scripts/backfill_todo_locations.py`, `tests/test_todo_location.py`, `tests/test_todo.py`, `.agent/audit/units/S4.3.6.json`): Gate POSIX and UNC absolute paths, align `workspace_marker` matching to path-segment boundaries, keep the file reference for zero or reversed line numbers (line fields cleared, marked `invalid_line_range`, kept by both todo writers and reported by `add_todo` and `get_todo`), treat a two-segment `projects/<org>/<name>` as a project root only when unambiguous (trailing slash, known project or matching `structure_project`, and no line or symbol suffix), bump the location schema version to 2, pass the workspace marker in the location backfill script, and update `code_ref_file_predicate` docstring.
- **S4.1.3** (`src/menhir/domain/truth/attestation.py`, `src/menhir/domain/truth/kinds.py`, `tests/domain/test_truth.py`, `tests/domain/test_evidence_kind_registry.py`): Validate `TruthAttestation` confidence/enums and clamp/sanitize factory inputs, lowercase `diversity_family`, freeze module-level kind projections with `MappingProxyType`, and expand validation tests.
- **S4.1.1** (`src/menhir/services/candidate_service.py`, `src/menhir/infrastructure/candidate_repository.py`, `src/menhir/infrastructure/falkor_backend/lifecycle_and_repairs.py`, `tests/test_candidate_service.py`, `tests/test_candidate_repository.py`): Move `ensure_scrubbed` inside best-effort `try` in `_name_embedding`, include candidate `uuid` in embed-failure warning logs, strip whitespace-only namespaces before forwarding, return `memory_type` from `fetch_candidate` on both the Neo4j and Falkor backends, and align test fake signatures.
- **S4.3.7** (`src/menhir/domain/artifacts.py`, `src/menhir/infrastructure/base/artifact_create.py`, `src/menhir/infrastructure/artifact_repository.py`, `src/menhir/infrastructure/falkor_backend/todos_and_artifacts_artifacts.py`, `tests/test_artifacts_domain.py`, `tests/test_artifact_repository.py`): Restrict promotable evidence to known `PROMOTABLE_EVIDENCE` kinds (normalized), validate `ArtifactStatus`, clamp `directness`/`source_confidence` to `[0.0, 1.0]` (an invalid supplied `directness` is 0.0), apply the same promotable-kind rule in both database promote guards, scrub `artifact_type`/`source`, compute `is_structural` from scrubbed normalized kind, and reuse `scope_for_status`.
- **S4.1.2 / S4.3.5** (`src/menhir/mcp/tools/ingest/promote_memory.py`, `src/menhir/mcp/tools/ops/add_todo.py`, `tests/test_promote_memory.py`): Strip and reject blank `node_uuid` in `promote_memory` (and clarify idempotent `PROMOTED` docstring), and echo scrubbed content instead of raw text in `add_todo`.

## 2026-12-22 - S4 section-audit P3 batch 2: belief, recall provenance, artifact reconciliation, and conflicts (#1581)

- **S4.1.7** (`src/menhir/domain/belief.py`, `tests/domain/test_belief.py`): Reject NaN/Inf/negative `BeliefEvidence.strength` and non-finite `prior` (`F02`), preserve R3 buckets in `build_recall_packet` (`F03`), keep empty `signal_weights` distinct from defaults and copy caller dicts (`F04`/`F07`), classify `SUPERSEDED` heads at `>= 0.55` as `DO_NOT_ASSERT` (`F05`), and add boundary tests (`F08`).
- **S4.1.6** (`src/menhir/domain/recall_provenance.py`, `tests/test_recall_provenance.py`): Handle scalar string and non-iterable `sources`/`turn_evidence_ids` without char-splitting or crashing (`F02`), strip and drop blank `turn_evidence_ids` (`F05`), and expand placeholder/edge-case tests (`F04`).
- **S4.3.3 & S4.3.4** (`src/menhir/domain/artifact_reconciliation_metadata.py`, `src/menhir/domain/artifact_reconciliation_routing.py`, `src/menhir/mcp/tools/ops/relocate_artifact_source.py`, `tests/test_artifact_reconciliation_entrypoints.py`): Reject list-valued scalar frontmatter fields (`F01`), detect empty `---\n---` frontmatter blocks (`F02`), sort `CORPUS_ROUTES` longest-directory-first (`F08`), and reject identical `old_path`/`new_path` in `relocate_artifact_source` (`F21`).
- **S4.2.1 & S4.2.3** (`src/menhir/services/lifecycle_conflicts.py`, `src/menhir/mcp/tools/conflict/list_conflicts.py`, `tests/test_conflict_tools.py`): Count single-member conflict groups as cleared only when `resolve_conflict_group` updated rows (`S4.2.1 F02`), log suppression write failures at `WARNING` (`S4.2.1 F04`), and report each conflict group's status derived from its members (including `mixed` when members disagree) instead of the query filter (`S4.2.3 F01`).

## 2026-12-22 - Harden scoring recency/min_similarity guards and trace pairing (#1369)

- `src/menhir/services/scoring_service.py`: Clamp `last_accessed_days_ago` to `>= 0.0` before `math.exp` to prevent overflow (`S3.2.1 F01`), pair `(candidate, scored)` before sorting so duplicate UUIDs preserve distinct metadata in `ScoringTrace` (`S3.2.1 F02`), and fall back to `MIN_SIMILARITY_THRESHOLD` when `min_similarity` is `NaN` (`S3.2.1 F03`).
- `tests/test_scoring_service.py`: Add unit regression tests for NaN `min_similarity`, negative `last_accessed_days_ago`, `conflict_signal`, duplicate UUIDs in `ScoringTrace`, and `ranking_explain.build_ranking_rows` (`S3.2.1 F10`).

## 2026-12-22 - Refuse the system interpreter behind a symlinked venv python, and fail closed on a URI password containing `/`, `?` or `#` (#1583)

- `src/menhir/core/runtime_preflight_env.py`: Compare the parent directories of the active and expected interpreters (resolving only those) instead of resolving the interpreter itself, so the system interpreter behind a symlinked `.venv/bin/python` is refused while both venv symlink names and a venv reached through a symlinked project directory are still accepted.
- `src/menhir/config/settings_helpers.py`: In `redact_uri_credentials`, when the authority carries no `@` but the URI contains one anywhere and its port is unreadable or empty, return `UNPARSEABLE_URI`; a `/`, `?` or `#` in the password truncates the authority before the `@`, so the credential was previously returned verbatim. URIs with an `@` outside the authority and a readable port, and a bad port with no `@` at all, still pass through byte-for-byte.
- `tests/test_main_checks.py`: Add symlink regression tests for the venv interpreter check: the symlink target is rejected, both `.venv/bin/python` and `.venv/bin/python3` are accepted, and a venv reached through a symlinked project directory is accepted.
- `tests/config/test_cf35_uri_credential_redaction.py`: Add regression tests that a `/`, `?` or `#` in the password yields `UNPARSEABLE_URI` with no part of the password in the output, and that `@` in a path or query, an npm scope path, an IPv6 authority with an `@` in the path, and a bad port with no `@` still pass through byte-for-byte.

## 2026-12-21 - Close remaining S3.5.10 context-builder audit items (#1374)

- `src/menhir/services/context_builder.py`: Render `unknown` instead of `= None` for non-history scalar verdicts with `value=None`, including lower bounds with uncertain counts, include non-empty units and scope in heading metadata, and tag `retired=True` source memories with `[retired]` when packed.
- `src/menhir/api/routes_support_context.py` and `src/menhir/api/routes_bootstrap.py`: Expose additive `estimation_mode` and `memory_ids` fields on `ContextResponse` from `POST /api/context`.
- `tests/test_context_builder_history_verdict.py`: Add regression tests for `value=None`/`scope`/retired source rendering and `POST /api/context` `estimation_mode`/`memory_ids` fields.

## 2026-12-21 - Return HTTP 503 from /tool-events/dirty when adapter lacks stale_anchored_memories (#1485)

- `src/menhir/api/routes_tool_events.py`: Check that both `list_dirty_files` and `stale_anchored_memories` are callable on `graph_adapter` before invoking either, returning HTTP 503 (`tool-event diagnostics unavailable`) instead of raising `AttributeError`.
- `tests/test_hook_center_tool_events.py`: Add regression test verifying HTTP 503 when an adapter implements only `list_dirty_files`.

## 2026-12-21 - Relations in the entity profile and profile recall (entity registry E4)

- The entity profile gains an additive `relations` list (cap 50, `relations` in `truncated` past it). A relation comes from a fact's RELATES_TO name, classified by whole name only and gated by the endpoint kinds (family, partner, friend, coworker, manager_of, works_at, lives_in, member_of, owns; code edges such as `MOVED_TO_PACKAGE` or `OWNS_TOKEN_COUNT_POLICY` stay unclassified), from a first-person fact text to the self entity, or from a mention role. Each relation says which side holds the role, whether it points at the user, whether it is current (past facts give `until`), and up to 10 supporting episodes. A mention and a fact that agree merge as `mention+fact`; disagreeing ones are both kept. New bounded read op `fetch_entity_kinds` on Neo4j and FalkorDB.
- Mention surfaces carry a role (`r`) from the noun phrase as well: "my brother", "my brother Sam", "Sam, my brother", "Sam (my brother)", "Sam - my brother", or a node summary reading "<name> is the user's brother". Possessives ("my brother's friend Tom"), prose that only mentions a relation, and third-party owners ("Sam's wife") give no role.
- New flag `MENHIR_ENTITY_PROFILE_RECALL` (default off; needs `MENHIR_ENTITY_TYPES`). On, recall, `recall_memories` and `build_context` add compact profiles (`entity_profiles`; one `[Profile]` line each in build_context, inside the token budget) for the first 3 typed entities in the ranked results. Each is a single bounded read (20 facts, 100 mention rows) under one 1.5 s budget and at most 4 in flight per process; a failure or a full limit skips the entity and never fails recall. Off, output is unchanged. In build_context the profile lines come after the memories and the source memories and use only leftover budget, so a profile never displaces source text. The user's own entity is skipped and never takes one of the 3 slots. A profile waits up to 0.5 s for one of the 4 slots before it is skipped. Unclassified relations read as subject, verb, object in the right direction.
- FalkorDB: the profile fact read now checks each distinct endpoint for retirement once instead of once per fact row. With 10,000 mentions and 300 facts the read went from about 1.3 s to within the recall budget.

## 2026-12-21 - Quarantined erasures keep their fence and can be finished by an operator

- If a quarantined erasure still holds its write fence, the cleanup sweep no longer releases it. Writes that derive from stored memories in that namespace stay blocked until the erase is finished.
- `menhir saga complete-erasure OP_ID --by NAME [--apply] [--include-newer]` finishes a quarantined erasure. For a namespace erase that recorded that its graph delete finished, it does not delete from the graph again: it removes sidecar text for the recorded subjects only, and sidecar rows written for the namespace after the erase's recorded boundary are left alone, except that after a graph reset, replay-capture observations stored later can fall under the old boundary and be removed. When the graph delete of a namespace erase was not recorded (an erase made by an older version, or one that stopped before its delete was recorded), finishing it deletes everything now in the namespace, including memories stored since; that needs `--include-newer`, and the dry run prints `unrecorded_members`, `newer_members` (memories stored after the erase that an earlier `--include-newer` run added to it) and `graph_step_finished`. It refuses when namespace membership cannot be read, and `--include-newer` does not override that. It also refuses when the op has no recorded subjects (inventory missing) and refuses `PREPARED` rows, which the automatic retry or live replay finishes.
- If an erasure's stored graph-step record is damaged, startup replay quarantines the erasure instead of deleting the namespace again. `complete-erasure` can finish it. Unless the purge had already finished, that repeats the graph delete, and a namespace erase needs `--include-newer`. The result is always reported as incomplete.
- If an erasure was interrupted after its purge, finishing it runs the final checks again (WAL checkpoint and the search for text no erase can reach) before it is reported as complete.
- If the replay closes the row but the coordinator reports an incomplete erase, the command prints `ok` false with `row_closed` true, `complete` false and the reasons, and exits 1: the row is closed but some text may remain.
- A failed or interrupted `--apply` moves the row back to `NEEDS_REVIEW`. If the graph step did not finish, a fence that was closed stays closed until the erase is finished. If the process was killed hard, `menhir saga show OP_ID` tells you whether the row is `PREPARED`; if it is, attest the claim token once the process has exited. Menhir then retries it automatically; no restart is needed.
- `clear-review` accepts only `COMMITTED` for an erasure (`FAILED` and `REVERSED` are refused), and `COMMITTED` is refused unless the row has a valid graph-step record; the refusal points to `complete-erasure`. Closing an erase this way replies with a warning that some text may remain.
- Before going back to an older version, finish every `PREPARED` and `NEEDS_REVIEW` erase, because older versions ignore the graph-step record and can delete the namespace again. Stop servers running older versions first: they ignore the record and open fences that are still held.
- A quarantine message no longer counts as leftover text, so it cannot quarantine later erases.
- The unreadable-inventory quarantine now records only the exception type name.

## 2026-12-21 - FalkorDBLite publishes as one atomic command (#1483, #1347)

- A fenced publish on FalkorDBLite now runs as one composed native command, which FalkorDB applies completely or not at all. Before, it was about ten separate statements, so a failure or veto after the first write left Graphiti's entities, merged summaries and expired facts behind. Neo4j keeps its own transaction.
- `falkor_atomic.FalkorCommandPlan` is the reusable part: guards that veto a command before any write, writes with required counts that roll the command back when they fail, summed result columns, and explicit step and byte limits. The publish is its only caller for now.
- The claim checks run inside the command, so a vetoed publish writes nothing and reports its reason. A missing twin at commit time rolls everything back as `link_target_missing`.
- Entity kinds are mirrored inside the command with the same rule as before: kind labels are matched in their stored case, and an entity with no kind label keeps the kind it already has.
- A publish over 256 entity nodes, 512 entity edges or 32 MiB of command text is refused before anything is sent, and parked for review rather than retried.
- When a dispatch is interrupted (a cancel or a lost connection), a write barrier settles whether it committed before the error is returned. A barrier that fails reports the outcome as unknown, which is parked for review rather than retried.
- The publish waits for the index build Graphiti starts when its driver is created: on falkordblite 0.11.0 a composed command that overlapped that build could crash the embedded server.
- Twins are no longer cleaned up after a failed Falkor publish, because a failed command leaves none. The startup sweep still removes twins that older versions left.

## 2026-12-21 - FalkorDBLite turn-evidence purge holds its namespace

- erasing a namespace on FalkorDB now blocks concurrent writes to it while its captured turns are removed.

## 2026-12-21 - Accept two unfixed Perl CVEs in the release image until 2027-01-20

- The release image build accepts CVE-2026-151128 and CVE-2026-151129 on `perl-base` 5.40.1-6+deb13u1, through 2027-01-20 (#1586). The vulnerable module, `Module::Load`, is not in the Python base image, and Debian has no fix. The release evidence lists each accepted finding with its reason.
- Any other critical finding still fails the build. The error now names the CVE and package.

## 2026-12-21 - Scrub HTTPException details/headers and fail closed on redacted dict-key collisions (#1464, #1484)

- `src/menhir/api/scrub_route.py`: Catch `StarletteHTTPException` in `ScrubbingAPIRoute`, scrub `exc.detail` and validate/scrub `exc.headers` for HTTP protocol safety (rejecting credential-bearing header names, case-insensitive collisions, CR/LF/NUL, or non-latin-1 values), and raise `HTTPException(500, WITHHELD_MESSAGE)` on `PayloadScrubFailed` so Menhir's production exception handler preserves standard error envelopes, request IDs, and sanitized logging.
- `src/menhir/domain/payload_scrub.py`: Fail closed (`PayloadScrubFailed`) when redacting dictionary string keys produces a key collision, preventing silent entry loss.
- `tests/test_api_response_scrub.py` and `tests/test_payload_scrub.py`: Add regression tests for `HTTPException` detail/header scrubbing, HTTP header protocol validation, Menhir's production `register_exception_handlers` error envelope/request ID/sanitized logging, and redacted dict-key collision withholding.

## 2026-12-21 - Harden scalar authority intent check and enrich occurrence timing in scalar drill-down (#1375)

- `src/menhir/domain/scalar_view_authority.py`: Guard `query.intent` formatting in `decide_view_authority` so `None` or non-`QueryIntent` values return `ADVISORY` instead of raising `AttributeError` (`S3.6.1 F10`).
- `src/menhir/services/occurrence_event_time.py`, `src/menhir/services/recall_policies.py`, `src/menhir/services/scalar_view_items.py`, `src/menhir/api/routes_recall.py`: Extract shared `contributor_occurrence_timing` helper and derive `event_at` / `source_sentence` (and `event_basis` / `mentioned_at` on the contributors endpoint) from realistic repository rows (`turn_text` + `time_basis`) before stripping `turn_text` (`S3.6.3 F05`).
- `tests/test_scalar_view_authority.py`: Add regression tests covering non-`QueryIntent` / `None` intents and realistic repository rows for both `fetch_scalar_view_items` and `GET /api/scalar-authority/{view_uuid}/contributors`.

## 2026-12-21 - Guard scheduler startup inside runtime init cleanup and isolate verifier repo errors (#1452)

- `src/menhir/core/runtime_init.py`: Start `_start_scheduler(built)` inside the guarded `try`/`except BaseException` cleanup block before caching `_state.built` and `_state.session`, so a scheduler start failure cleans up built resources and allows the next `_get_services()` call to retry init.
- `src/menhir/core/runtime_scheduler.py`: Wrap `backend.verifiers()` in `try`/`except Exception` so an unavailable verifier repository disables only verifier sync instead of failing scheduler startup, and extend the `try`/`except BaseException` cleanup guard through `status_snapshot()`, startup tasks, and scheduler registration so a post-start failure stops the scheduler cleanly.
- `tests/test_degraded_startup.py`: Add regression tests verifying cleanup + retry after `_start_scheduler` failure, isolated verifier-sync disablement when `backend.verifiers()` raises, and scheduler shutdown when `status_snapshot()` fails after `scheduler.start()`.

## 2026-12-21 - Fix secret scan pagination skipping tied keys at page boundaries (#1465)

- `src/menhir/infrastructure/secret_scan_queries.py`: Replace single-key `scan_key > $after` pagination with a composite `(scan_key, source_kind, element_id)` cursor rendered through `CypherDialect.element_id`, preserving legacy bare-key `after` compatibility.
- `src/menhir/infrastructure/neo4j_backend/timeline_replay.py` and `src/menhir/infrastructure/falkor_backend/reads_provenance.py`: Pass `NEO4J` / `FALKOR` dialects explicitly to `secret_scan_page`.
- `src/menhir/services/secret_scan.py`: Advance `scan_namespace` pagination using the returned composite `cursor` field.
- `tests/test_secret_scan.py` and `tests/infrastructure/test_secret_scan_parity.py`: Add regression tests covering within-query and cross-query tied keys straddling page boundaries, cursor codec validation, and Neo4j/FalkorDB dialect rendering.

## 2026-12-21 - Expose tool-event project fallback & target project, atomically guard unscoped dirty marking, and log hook missed marks (#1490, #1491, #1489)

- `src/menhir/api/routes_support_tool_events.py` and `src/menhir/api/routes_tool_events.py`: Expose `project_fallback_used` and `matched_project` on `ToolEventResponse` and treat blank `project` strings as missing before deriving from `project_root`.
- `src/menhir/infrastructure/graph_backend.py`, `src/menhir/infrastructure/neo4j_backend/projections.py`, `src/menhir/infrastructure/falkor_backend/coverage_structure.py`, `src/menhir/infrastructure/falkor_backend/queries.py`, and `src/menhir/infrastructure/tool_event_repository.py`: Guard unscoped (`project=None`) dirty marking atomically in one Cypher statement on both Neo4j and FalkorDB so matching files are only marked when they resolve to a single project, and return `matched_project` alongside `project_fallback_used`. FalkorDB also evaluates unknown-project eligibility in the same native command as the ambiguity guard and dirty write.
- `scripts/hooks/menhir_file_event.py`: Inspect the `/api/tool-events` JSON response and log `tool_event_missed_mark` to `MENHIR_TURN_HOOK_LOG` (handling filename-only log paths) when an accepted event matches no indexed file, while staying quiet on marked events and keeping fail-open exit 0 behavior.
- `docs/hook-center-tool-events.md`: Update Hook Center documentation for single-project unscoped matching, `matched_project` response reporting, and hook missed-mark logging.
- `tests/test_hook_center_tool_events.py` and `tests/infrastructure/test_falkor_operation_matrix_parity.py`: Add unit and online Neo4j/FalkorDB parity regression tests for response fallback/target disclosure, atomic unscoped single-project guarding, and hook missed-mark logging (including filename-only log paths).

## 2026-12-21 - Close remaining S3.4 warden, scope, and assertion-pipeline audit items (#1371)

- `src/menhir/domain/warden.py`: Format `ContradictionWarden` non-CURRENT flag reason from `ctx.intent.value` so `QueryIntent.CONFLICT` reports `"contradiction under conflict intent"` instead of `"historical"`.
- `src/menhir/domain/oracles.py`: Alias `SCOPE_KEYS` to canonical `SCOPE_DIMENSIONS` from `menhir.domain.scope`.
- `src/menhir/services/recall_support_rehydration.py` and `src/menhir/services/recall_pipeline_run.py`: Add `_resolve_file_context_with_project` and propagate the inferred project from `file_context` resolution into `query_project` for the warden frontier, shadow facet, and oracle shadow passes when `file_context_project` is omitted (`S3.4.2 F04`).
- `tests/domain/test_warden.py`, `tests/test_assertion_pipeline.py`, and `tests/test_recall_service.py`: Add regression tests covering `CONFLICT` intent reason, `ATTENUATE+FLAG` label preservation, `REFUSE+ATTENUATE`, `FLAG` tie order, `SCOPE_KEYS == SCOPE_DIMENSIONS`, `wardens=[]` preserving safety defaults, duplicate candidate deduplication, unknown executor IDs, and inferred `query_project` propagation to `_apply_frontier`.

## 2026-12-20 - candidate approval state machine, repository layer (entity registry E3c-1a)

- New `candidate_approval_repository`: `read_candidate_approval` (uuid + tenant, no scope filter, so a `done` candidate still reads), `claim_candidate_approval` (`pending|failed` -> `binding`, one statement that stores a token, the subject, the fence epoch, the tier and the start time) and `fail_candidate_approval` (`binding` -> `failed`, token-checked). On Neo4j each statement takes the candidate lock and re-checks under it; FalkorDB relies on single-statement atomicity. All three are routed through `GraphBackend`, both backends and the adapter.
- The fenced candidate write now locks the candidate first and matches only `binding` + the stored token + the stored subject + the stored epoch; it no longer sets `approval_subject_uuid` (the claim owns it). A stale actor's write matches nothing.
- Neo4j `reject_candidate` re-checks under the lock that a structured candidate is still `pending`/`failed`, so a reject queued behind a claim cannot delete a `binding` candidate.
- Nothing calls the new functions yet: the service, runtime op, MCP tools and capabilities come in the next unit.

## 2026-12-20 - candidate approval scheduler job, capability and MCP text (entity registry E3c-2c)

- New scheduler job `advance_candidate_approvals` (every 60 s, registered only when the scheduler has a `candidate_service`): lists up to 20 structured candidates in `ingesting`, or `binding` with a claim older than 5 min, and resumes each through `CandidateService.approve` (stored tier wins; `pending`/`failed` candidates are never listed). Per-row errors are isolated; the job returns `listed/advanced/in_progress/failed/errors`.
- `structured_candidate_approval` capability is now `true`.
- `review_candidate` names the `approval_in_progress` phase (ingesting, binding, rejecting) and explains `unsupported` / `ingest_unavailable`.

## 2026-12-20 - Feature: approve structured candidates whose subject is an entity_uuid (E3c-1b)

- `review_candidate` now approves a structured candidate that names its subject by `entity_uuid`: the typed rows are written to that entity under the erasure copy fence, then the entity's scalar state is rebuilt. Approval is a saga on the candidate node (`pending`/`failed` -> `binding` -> `done`), so a crashed approval is resumed by approving again and an approved candidate answers `already_approved`.
- Operator-tier approvals record the rows at evidence tier `user`; every other caller records `agent`. A resumed approval keeps the tier it was claimed with.
- `review_candidate` refuses with `approval_in_progress` (another caller holds the claim, or a reject targets a claimed or approved candidate) and `approval_failed` (fenced or subject unavailable; the candidate can be approved again or rejected). `list_candidates` shows `structured=yes` and the approval state for structured rows.
- Capabilities report `structured_candidate_approval_entity: true`. Mention-form candidates still refuse approval (`mention_form_not_available`).
- Fix: a structured approval with no caller namespace now claims, fences, writes and projects in the candidate's own namespace (read from the candidate node) instead of `default`; a subject in another namespace is `subject_unavailable`.

## 2026-12-20 - mention-form candidate approval, repository layer (entity registry E3c-2a)

- `candidate_approval_repository` gains the mention-form statements: `claim_candidate_ingest` (`pending|failed` -> `ingesting`), `set_candidate_episode`, `bind_candidate_subject` (`ingesting` -> `binding`, same subject guards and fence epoch read as the E3c-1 claim), `begin_candidate_reject` / `abort_candidate_reject` (`rejecting`), `list_stuck_candidate_approvals` (bounded, scheduler-wide) and `fetch_mention_candidates` (entities mentioned by the evidence episode or its twin, with the relation-said visibility filters). Neo4j takes the candidate lock and re-checks; FalkorDB keeps the checks in `WHERE`. All routed through `GraphBackend`, both backends and the adapter.
- `fail_candidate_approval` also fails an `ingesting` claim (same token guard); `reject_candidate` also deletes a `rejecting` structured candidate; `approval_episode_uuid` is returned with the approval fields and inventoried.
- `write_approved_candidate` accepts `extra_source_uuids`, added to the erasure copy fence's sources (default unchanged).
- New pure `domain/mention_subject.match_mention_subject` and `domain/candidate_write.evidence_text_for` (which `build_candidate_write` now calls).
- Nothing calls the new functions yet: the service, scheduler job, MCP and capabilities come in the next units.

## 2026-12-20 - mention-form candidate approval, service flow (entity registry E3c-2b)

- `approve_structured_candidate` now approves mention-form (`mention` + `kind`) structured candidates: ingest availability check, `pending|failed` -> `ingesting`, one idempotent evidence episode (`candidate-approval:<uuid>:<attempts>`; the same key replays after a crash), advance on the episode's processing state (terminal failure, erased/marked or missing -> `episode_failed`; 24 h without READY -> `episode_timeout`), subject resolution with `match_mention_subject` (`subject_not_found` / `subject_ambiguous`), bind, then the unchanged E3c-1 write with the evidence episode and its twin as extra erasure-fence sources. `approval_in_progress` carries a `phase`. Ingest unavailable -> `unsupported` / `ingest_unavailable`, state unchanged.
- `CandidateService` takes an optional `ingest_service` (wired in `core/bootstrap.py` and `api/server_support.py`; the explorer app leaves it None) and builds an `ErasureCoordinator` lazily.
- `reject` of a mention-form candidate that owns an evidence episode erases the episode first (`rejecting`), then deletes the candidate; an erase failure returns `failed` / `reject_erase_failed:<reason>` and restores `failed`; a crashed reject resumes.
- The episode processing read (`fetch_episode_processing`) also returns `retry_parked_reason`, `retry_parked_for`, `failed_at` and `erased_or_marked`.
- Not yet: the scheduler job, capabilities flag and MCP text (next unit).

## 2026-12-20 - Structured-candidate approval correctness fixes

- Rejecting a structured candidate now claims it with a token, erases every evidence episode before deleting it, and re-claims a `rejecting` claim older than 5 minutes; `reject_candidate` returns a status dict instead of a bool.
- The scheduler only resumes stuck approvals (never claims `pending`/`failed`), approval evidence `:TurnEvidence` carries `origin='candidate_approval'` and is skipped by the scalar/counting lanes, and oversize evidence, full mention pages and old episodes are refused or timed out with clear reasons.
- An approved structured candidate stays `scope='CANDIDATE'` with `approval_state='done'` and is hidden from lists, the inbox and counts; promote, reject and sweeps refuse it. Claim statements take an allowed-from state set (the scheduler claims nothing), and erasing a structured candidate now also erases its evidence episodes and `cand:` TurnEvidence.

## 2026-12-20 - Erasure checks before graph deletion (#1359)

- Added Neo4j and FalkorDBLite regression checks for bootstrap pins, recent memories and session neighbors while an erasure marker exists and the original node still has its content.

## 2026-12-20 - Approved candidates are recallable on FalkorDBLite (#1225)

- Approving a candidate on FalkorDBLite now stores its name embedding as a vector. Before, the plain list broke vector search over entity names for the whole silo, and for recall with no namespace, so recall fell back to the other search methods.
- On FalkorDBLite, a blank or whitespace-only namespace passed to candidate promotion now means no namespace filter, matching Neo4j and the other candidate operations. Before, a blank string matched only the default silo and whitespace matched nothing.

## 2026-12-20 - Fix FalkorDBLite fact vector writes after rederivation (#1466)

- Fact rewrites and embedding retries now store a native FalkorDBLite vector instead of a list, which can break fact similarity search across the queried silo.
- A failed embedding still clears the old vector and queues a retry. Neo4j writes and existing graph data are unchanged.

## 2026-12-20 - Preserve native entity name embeddings during FalkorDBLite unmerge

- Restore a snapshotted name embedding as a vector in the same write that restores the entity, so merge and unmerge do not turn vector matches into keyword-only recall. Existing graph data is not rewritten.

## 2026-12-20 - Score person mentions against known people (entity registry 3.3b)

- New flag `MENHIR_IDENTITY_MATCH` (off | on, default off; needs `MENHIR_ENTITY_TYPES` and `MENHIR_ENTITY_MENTION_SURFACES` on). A deterministic score (name exact/alias/near spelling, stated relation agreement or conflict, summary overlap) bands each person-vs-person candidate high, medium or low before Graphiti's exact-name, fuzzy and LLM steps. Low pairs are excluded, so the mention becomes its own entity; medium links and is flagged. The flag only ever excludes candidates, so it never causes a merge the flag-off code would not make.
- The band, reason codes and one proposed-merge uuid ride in the MENTIONS surface JSON (`b`, `c`, `p`) inside the publish transaction; every exclusion leaves a `p`. Merge, unmerge and erasure carry them with no new property. A review-inbox reader for proposals comes in E5.
- New bounded read ops on Neo4j and FalkorDB: `fetch_identity_evidence` (newest 200 mention edges; at most 40 reads per episode, 2 s timeout, falling back to medium) and `fetch_mention_bands` (newest 500 edges, one existence read for proposals).
- The entity profile gains an additive `identity` section (band counts, flagged names, live proposed merges) and a per-fact `attribution`. Its name read now takes the newest 500 mention edges and groups by the parsed name; `names_sampled` marks a capped read while the mention total stays exact. Name counts now count distinct episodes.

## 2026-12-20 - FalkorDBLite source embedding repair (#1361)

- Repair and re-embedding now apply the same visibility checks as snapshot embedding coverage and Neo4j. Candidate, gone and erase-marked episodes stay out of the embedding population. Retired episodes remain eligible for historical searches.
- After reaching the failure limit, FalkorDBLite waits seven days before retrying, matching Neo4j.

## 2026-12-20 - Stale TODO closure counts (#1227)

- Fixed `close_stale_todos` on Neo4j and FalkorDBLite so a TODO with multiple open reminders counts as one closure. All its open reminders still complete.
- Neo4j now rechecks the requested namespace when closing stale TODOs so a matching UUID in another silo stays open.

## 2026-12-20 - Scoped TODO links (#1379, #1294)

- Scoped `get_todo` reads on Neo4j and FalkorDBLite now filter inbound memory names and UUIDs, including links to shared TODOs. Memories without a namespace or group ID are hidden from scoped reads.
- FalkorDBLite now accepts the same new memory links as Neo4j (`mentions` and `addresses`). Existing `blocks`, `informs` and `related` links remain readable within scope.

## 2026-12-20 - Verifier recall after a Menhir restart (#1226)

- Added a two-silo regression test on Neo4j and FalkorDBLite. It checks that changing one register flags only its own belief and that recall retains the observation and review metadata after reopening the graph.

## 2026-12-19 - fenced single-statement write of an approved candidate (entity registry E3b)

- Approving a structured candidate is now ONE fenced Cypher statement: it matches the candidate by `approval_token` in the `binding` state, matches the subject as an ordinary entity, creates the single evidence `:TurnEvidence`, writes every row's `:TypedAssertionHead`/`:TypedAssertion` with `CURRENT`/`HAS_VERSION`/`FOUNDS`/`HAS_ASSERTION` edges, and flips the candidate to `PERSISTENT`/`done`. One statement is atomic on both engines, so the rows appear exactly when the candidate flips.
- The write runs under the erasure copy fence: a wrong token, a non-`binding` state, a merged-away subject, an `ErasureMarker` on the candidate, the subject or the evidence turn, or an `erasure_epoch` that moved since the epoch was read all write nothing (`not_written` or `fenced` with the failed check's reason). The writer is registered as `G_COPY` in the erasure registry.
- Nothing calls it yet: approve, the candidate service, the MCP tools and the `pending`/`ingesting`/`binding` state machine come in the next unit.

## 2026-12-19 - get_entity_profile on MCP and REST (entity registry E2d part 1)

- New read-only tool `get_entity_profile(subject, namespace, changes)` and `POST /api/entities/profile`: what is currently known about one entity, computed on each call, at the same access level as `recall_timeline` (core profile, catalog 6). Namespace resolution and client pins work as for `recall_timeline`.
- A date known only from when something was said is no longer shown as a change date: a value's `since` and an ended value's `ended_at` are set only for an explicit date; otherwise the date is in `since_said_at` / `ended_said_at`.
- Policies pinned to tool catalog 5 do not receive the new tool until re-pinned.

## 2026-12-19 - Share the default FalkorDBLite path (#1203)

- FalkorDBLite setup and runtime now share state directory precedence and dotenv expansion. If the default depends on a relative directory, set `MENHIR_FALKOR_PATH` to the absolute path of the existing database. No files are moved.
- Hooks expand `~` in `ENV_FILE`, reject relative overrides and can load an installed configuration from the state directory without reading an unrelated project's dotenv file.
- Falkor setup rejects blank shell overrides for the backend and database path. To persist a shell-only database path, pass it explicitly with `--falkor-path`.

## 2026-12-19 - list_entities on MCP and REST (entity registry E2d part 2)

- New read-only tool `list_entities(namespace, kind, limit, cursor)` and `POST /api/entities/list`: the ordinary entities in one namespace, optionally of one kind, so a client can find who and what Menhir knows about and then call `get_entity_profile`. Core profile at tool catalog 6, same access level as `get_entity_profile`.
- Same eligibility as `get_entity_profile` (ordinary entities only, not retired/candidate/gone, namespace-scoped), in case-insensitive name order with an opaque `next_cursor` keyset page; `mention_count` counts distinct visible episodes and `last_seen` is the latest such episode's `valid_at`.
- Namespace resolution and client pins work as for `get_entity_profile`; a bad limit, kind or cursor is a client error.

## 2026-12-19 - Bind a typed-scalar subject that is a relation said (entity registry E2d part 3)

- When an episode calls an entity "my brother", the relation is recorded on the mention surface (`"r"` on the canonical surface JSON), so a later typed claim whose subject is "my brother" can bind to that entity. Deterministic; no LLM and no new graph property.
- New read op `find_entities_by_relation_said` (Neo4j and FalkorDB) returns the entities an episode in a namespace called by a relation, under the same eligibility predicate as `fetch_profile_entity`.
- Typed-scalar subject binding gains a last-resort relation step: after local and same-namespace matching fail, a subject that parses as a relation said binds to the one matching entity, or abstains. Gated by `MENHIR_SUBJECT_RELATION_BINDING` (off | on, default off); it only matters when `MENHIR_ENTITY_MENTION_SURFACES` is on, which is what stores the relation on the surface.

## 2026-12-19 - structured candidate payloads (entity registry E3a)

- A candidate can now carry an optional structured payload: who it is about (`entity_uuid`, or a `mention` + `kind` with an optional `relation`) and 1-20 typed rows to write on approval, each grounded in a quote. MCP `add_candidate` takes a `structured` object; the payload is validated at the edge and stored immutably as `candidate_structured` with `approval_state='pending'`.
- Approving a structured candidate is not available yet: the plain approve path refuses it (`status: "unsupported"`; MCP `review_candidate` returns an `unsupported` refusal), and `promote_candidate` matches only `candidate_structured IS NULL`. Reject is allowed while a structured candidate is pending/failed and refused otherwise.
- `create_candidate` no longer refreshes candidate fields on an ON MATCH against a non-CANDIDATE node: the ON MATCH assignments are guarded on `scope = 'CANDIDATE'`, so re-adding a signal cannot mutate an already-approved PERSISTENT entity. A re-add whose payload differs from the stored one reports `structured_conflict: true`.
- The server capability report (`/api/ready`, `/api/stats`) gains `structured_candidates: true` and `structured_candidate_approval: false`.

## 2026-12-18 - Fix: run the existing recall scalar reads off the event loop (S3 C17)

- Read the existing as-of fold and expiry verdict through worker threads so recall does not block the server loop on those synchronous reads.
- Preserve the same scope, time bounds, authoritative selection and fallback; this does not finish the C17 authority-policy work.

- Keep counted lower bounds advisory even when special count wording is off.

## 2026-12-18 - Scope context TODOs to their verified owner

Scoped `build_context` requests select matching open TODOs only from their effective namespace.
Unscoped context and standalone TODO searches keep their existing behavior.

## 2026-12-18 - Withhold unavailable startup memories (S3 R4)

- Bootstrap pin contents, counts and receipt versions use the same current eligibility rules. Pins and recent startup memories omit withheld or not-yet-effective rows before ranking. An erased same-silo queue episode also withholds its resolved copy.
- Scoped MCP startup context no longer reuses a search hit when its UUID readback yields no row. Unscoped lookup and bootstrap snapshot semantics are unchanged.

## 2026-12-17 - Changelog fragments replace top-of-file edits

- Each change now adds its own `changelog.d/YYYY-MM-DD-<slug>.md` (or `.agent/changelog.d/` for agent docs) instead of editing the top of `CHANGELOG.md`, so queued PRs no longer conflict.
- `python scripts/changelog_fold.py` validates the fragments and folds them verbatim, newest first, into the changelog; `--check` validates only.
- `scripts/release.py` refuses to tag while `changelog.d/` still holds unfolded fragments.

## 2026-12-17 - Prepare counting target selection for default-silo cutover

- Add a counting-only planner that emits at most one job per silo: it folds the two default spellings before applying the job limit and keeps dirty work first. Omitted and empty overrides stay distinct.
- The planner is not connected to the running scheduler. Before cutover, feed it discovery without a raw-spelling limit that can hide named work. Existing selection queries, leases, cursors, and other lanes are unchanged.

## 2026-12-17 - Skip saving unverified Recall Lab runs

- Live Recall Lab results still appear, but the lab does not save a history row without independently verified scope. The Explorer shows when a run was not saved. Previously saved runs and Extraction Lab history are unchanged.

## 2026-12-17 - S3 C10: make recall frontier coverage and fallback reliable

- Recall reports failed or partial frontier checks without dropping the fallback due to a telemetry error or attributing missing Entity provenance to scalar-lane results.
- Valid explicit cutoffs select the historical oracle lens when enabled. The existing world/knowledge bounds and visibility checks are unchanged. Beliefs that were withdrawn (by now for world-time questions, by the cutoff for knowledge-time questions) come back labeled historical, never as plain facts.
- Reject invalid oracle rank weights and ignore malformed provenance rows without partially attaching their metadata.

## 2026-12-17 - Fix: preserve qualifiers when recall scores are damped (S3 C12)

- Warden attenuation no longer drops a visible qualifier. Rows that can be shown are ordered by their damped score with stable ties; refusals remain refused.
- Assertion evaluation preserves the first candidate per ID, rejects extra IDs, and skips oracle dispatch for explicitly erased candidates.
- An unresolved or pending conflict counts whenever its group ID is present and not blank, numeric IDs included.

## 2026-12-17 - Fix: bootstrap receipt identity and input validation (S3 C13)

- Bootstrap receipts keep reader, workspace selection, and effective namespace in separate slots. Invalid workspace keys return a client error on REST and MCP, and MCP startup-pin reads reject limits outside 1–50.
- REST bootstrap checks receipts against the same server pin or namespace header used to read context. Unpinned clients setting the namespace only in the POST body should send the matching X-Menhir-Namespace header on both calls.

## 2026-12-17 - Fix: keep recall history results and diagnostics accurate

- REST recall history preserves retired labels.
- The MCP recall_history endpoint refuses a malformed limit as an invalid argument when called
  directly; MCP clients already get a validation error from the tool's typed `limit` first.
- MCP only checks for an empty namespace after history search completes, not when embeddings are unavailable.

## 2026-12-17 - Fix: timeline direction, cursor validation and history paging (S3 C15)

- Timeline tests now model the real 50-entry page cap. Time bounds and cursor timestamps are validated before graph paging, including Neo4j zone suffixes and Falkor UTC normalization.
- Instant and anchored pages honor their requested direction, and fixed-direction modes report conflicting overrides. A one-entry instant page prefers a row at or before the requested instant when one exists.
- Subject timelines respect scalar-history and counting settings and no longer read a redundant first history page to obtain the total.

## 2026-12-17 - Stop scalar drill-down pagination on short pages

A scalar View count can change between counting contributors and reading the page. An empty or short page no longer advertises a continuation based on a stale count. A nonempty page also establishes a lower bound when the earlier count was too small. The count is still advisory; this does not promise a snapshot across reads. Context recommends the drill-down tool only if it is available, without changing tool profiles or namespace policy.

## 2026-12-17 - Fix: report keyword-only recall and bound entity search (S3 C2)

- Recall now marks keyword-only fallback results when semantic entity search is unavailable. Lexical hits use the existing keyword scoring rules, including on Falkor vector-dimension errors, so they are no longer cut by the similarity floor: during an embedding outage recall can return more keyword matches than before, including loose matches for off-topic queries.
- An embedder error that is not a provider outage is logged as an error, and recall still returns keyword-only hits instead of no entity results.
- Entity search bounds and deduplicates returned rows without changing scope verification. An incomplete cosine count is still reported as unavailable when its cap cannot be established.
- Direct retrieval embeddings share the cache, breaker, and replay handling of Graphiti-managed embeddings.

## 2026-12-17 - Bound context packing and public token budgets (S3 C22)

REST and MCP use a 100–10,000-token public range, while internal hooks can still pass a smaller remaining allowance. Context packing now accounts for TODOs and fallback notices, normalizes internal blank lines, and preserves distinct recall warnings during deduplication. The MCP temporal lookup and receipt footer no longer block the event loop.

Repeated copies of the same memory still merge into one row when they differ only in details that context never shows, such as when each copy was first seen.

## 2026-12-17 - Fix: ground facet matches and preserve nonmatching scores (S3 C3)

- Scope labels alone no longer qualify candidates for the optional facet lane. Caller file context now uses the existing normalized anchor spelling.
- Apply fused scores to actual facet matches only. Keep original scores and score kinds for other candidates, and preserve search and facet provenance when pending evidence also contributes.
- Validate rank-fusion inputs, bound facet graph reads, reuse common active/shadow prefetch work, and report when the optional reader is unavailable.

## 2026-12-17 - Fix: bound recall source memories and pending episode handling (S3 C4)

- Compact recall now limits returned source episodes without overriding the configured source-memory policy, reports only actual cuts, keeps session-window neighbors additive to that cap, and keeps direct hits when optional neighbor expansion is unavailable.
- Pending waits honor a smaller requested limit but never return more than 3 pending fallback rows, so ranked results keep the remaining slots; they also stay within the bounded backend budget, continue after a vanished episode, and batch-refresh remaining processing snapshots.
- Observation dedup keeps a duplicate winner and corresponding subject context. Disabling scalar state hides stored state Views from ranked recall.

## 2026-12-17 - Fix: harden recall adjacency and independent follow-up updates (S3 C7)

- Skip invalid adjacency rows, non-positive weights and self-loops without losing valid rows. Unidentified edges can still rank but are not reinforced.
- Isolate failures in access tracking, edge reinforcement and rehydration scheduling so one failed follow-up does not suppress the others.
- Graph ownership and time fences for adjacency, and any change to explicit context inputs, remain separate from these defensive changes.
- Log failed follow-up writes with their stack trace, exception class chain and any Neo4j status code, but never the exception messages, and count skipped adjacency rows by reason.

## 2026-12-17 - Fix: harden recall oracle intent and artifact roles (S3 C9)

- Label former evidence in verify-currentness recall without boosting it or relaxing current-truth guards. Intent roles marked penalize or ignore get no ranking lift.
- Keep the scalar expiry verdict ("current value unknown") current and unflagged, preserve existing View metadata, and classify recall intent once per oracle query snapshot.
- Normalize optional oracle metadata and recognize repository-relative plan/test anchors and whole-word benchmark anchors without losing linked WorkArtifact roles.

## 2026-12-17 - Fence recalled episodes and pending status reads

- Apply scope and erasure guards to recalled source episodes, neighboring turns, and pending episodes, including status refreshes. Honor in-process client pins for memory history.

## 2026-12-17 - Fix: fence adjacency and frontier provenance (S3 R3)

- Require recorded ownership for scoped adjacency reads (a legacy link with no stamp of its own still counts between two same-silo memories), exclude withheld or retired endpoints, and count each eligible physical edge once under the recall's captured time cutoff.
- Verify joined episode, receipt, turn, and artifact-evidence contributors before they can influence frontier recall. A missing or withheld projection does not confer direct observation.
- No reinforcement write scope, facet admission, or namespace storage change.

## 2026-12-17 - Stamp new graph links with verified write scope

- Correlation writers persist scope for newly created links only when the ingest operation and both linked rows agree. Existing edges and unscoped discovery are not promoted into scoped adjacency.
- Explicitly scoped conflict-resolution bridges use the same new-edge rule. Unscoped decay and unstamped historical links are unchanged.

## 2026-12-17 - Fix: verify timeline visibility before returning records (S3 R5)

- Neo4j and Falkor timelines check episode, receipt and subject erasure before returning pages and anchors. Fact hydration rechecks episode and receipt visibility.
- Scoped subject threads require a verified same-silo link. Namespace-wide timelines still show otherwise eligible events; global subject browsing retains its existing scope behavior.
- Only eligible same-silo receipts can admit or mark an episode as retired. Multiple eligible receipts still produce one episode; the recorded-time cursor and fact-time fields are unchanged.

## 2026-12-17 - S3 R6: Guard scalar authority and provenance reads

- Apply same-owner and erasure checks to scalar foundations and drill-down; omit an assertion that names a source unless that source's ownership can be verified.
- Use the same effective-time cutoff for drill-down totals and rows. Keep verified ended history without treating receipt time as effective time.
- Keep directly inspected Views distinct from Views eligible to lead recall; carry stored ownership into the internal authority metadata. Retiring one of a View's sources does not stop the View from leading recall.
- Keep suppression and contributor receipts read-only; withhold erased, quarantined, or pending evidence without changing scalar writers.
- Choose suppression anchors after effective-time and supersession filtering. Conflicting equal-time values or a selected anchor without verified source or erasure clearance leave suppression off for that slot.
- Count only verified contributors in synthetic expiry and as-of verdicts. When the bounded check cannot verify an exact total, return it as unavailable without a continuation cursor.

## 2026-12-17 - S3 R7: Guard newer scalar evidence

- Bound same-slot and related-slot freshness checks by the captured effective-time cutoff. Keep verdicts with unknown or future effective times advisory.
- Before using a related assertion, verify its scoped membership and named source and withhold pending, quarantined, erased, or erasing evidence. Unknown operations and disabled counting occurrences do not change authority.
- Reuse one bounded related-evidence read across a subject's leads and compare occurrence families the same way as the count fold. Recognize TV as a whole noun without broadening other two-letter matches. Same-slot freshness requires a verified named source before using a newer observation to demote or qualify a verdict.
- Log a failed related-evidence read by exception class only, without its message.

## 2026-12-17 - Test: pin scalar projection hashes across default-silo spellings

- Check folded and installed-state hashes against fixed digests for both stored default spellings and a named scope. Keep an absent View distinct from a null namespace in the target identity.

## 2026-12-17 - Pin historical TurnEvidence identity bytes in offline CI

- Check namespace-scoped derived and caller-supplied TurnEvidence keys, operation IDs and scope bindings for both backends with synthetic fixtures. No writer, identity or lock behavior changed.

## 2026-12-17 - Prepare historical TurnEvidence namespace seed candidates

- Add an unwired namespace seed builder for verified historical inputs. It does not select replay matches or change storage.

## 2026-12-17 - Stabilize the Windows recall-query ownership check

- Give the test's telemetry queue barrier the same budget as the adjacent off-loop tests and report pending writes on timeout. Ownership assertions and runtime timeouts are unchanged.
## 2026-12-17 - Test: rehearse independent SQLite sidecar restores

- Added offline coverage for restoring committed WAL data and excluding uncommitted changes in the synthetic telemetry/pending-action database and the separate paid-run journal.
- Checks verify two fresh restores per file without schema initialization or replay, and reject incomplete or damaged fixture evidence. This is not a coordinated migration backup.
## 2026-12-17 - Check consolidation discovery scope without running workers

- Verify Neo4j and Falkor TurnEvidence discovery and scoped read bindings in offline CI. Document the separate cursor, erasure-fence and counting lease contracts without changing scheduling or storage.
## 2026-12-17 - Prepare a read-only scalar View identity preflight

- Added an internal, uncalled check that reports zero, one, multiple or unverified current scalar-state Views across server-provided exact historical keys. It returns no View identities or payloads and never chooses a winner or changes a writer.


## 2026-12-17 - Fix: keep timeline follow-up reads in their memory silo

- Global timeline pages remain global, but episode facts and typed-history pages now use each result's verified silo. Both default spellings work; unknown scope isn't treated as default.
- Typed-history counts and pages use the same silo rules for the View and its assertions. Evidence lookups retain matching legacy spellings without taking facts from another silo.
- Timeline cursors, View identities, authority selection and writers are unchanged. This is a read-only step toward the default-silo migration.

## 2026-12-17 - Rehearse a Neo4j Community offline graph restore

- A fixture-only check uses the pinned Community base to dump a stopped synthetic graph, confirm restart and overwrite refusal, and verify rollback into a fresh store. Runtime recovery controls are unchanged.
## 2026-12-17 - Trace episode stamp parameters on both graph engines

- Exercise the existing Neo4j and embedded FalkorDBLite node stamps with a default alias, explicit internal empty, named namespace and omitted scope. Verify selected IDs, persisted stamps and unchanged partition keys without changing the writer.

## 2026-12-17 - Fix: verify bounded search results before recall (S3 R1)

- An empty search scope yields no hits. Entity search checks returned IDs against their namespace, deletion and activation state before exposing names, while retaining their existing rank and scores. Cosine counting treats an incomplete saturated probe as unavailable.
- File-linked discovery respects explicit namespace scope. Protected candidate hydration and facet reads share marker and namespace-fence checks. Candidate facets use world validity, not text dates or creation time.
- Typed assertion embedding search applies the same activity, scope, and erasure gates in the indexed, scan, and mixed-dimension paths.
- Future-dated facts are kept at search and labelled `future` downstream by the recall warden; only an unparseable `valid_at` is dropped.

## 2026-12-17 - Document client namespace compatibility

- Record how the released Python client, CLI hooks, representative MCP and REST clients, and integrations send missing, null and empty namespace values. Add offline wire checks without changing the request contract.
## 2026-12-17 - Test: check descriptions of registered MCP tools

- Verify tool descriptions from the actual registration list, with snapshot receive on and off. Unregistered test doubles no longer affect the check.
## 2026-12-17 - Guard selected namespace bindings in offline CI

- Check episode stamping and View repository Python assignments against the canonical namespace helpers. Record exact legacy bindings without changing runtime behavior or storage.

## 2026-12-16 - Fix: hook recall no longer reinforces memory access (S3 audit C16)

- Both direct and backend-routed CLI hook context recall skip access updates; ordinary agent recall still updates access.
- Scalar-history recall follows both settings: turning off scalar-state hides existing history Views as well. Both settings remain on by default; history can still be turned off on its own.
- The recall facade rejects nonpositive result and candidate limits, drains cancelled lane tasks, prevents new rehydration tasks during shutdown, and surfaces adapter wiring errors instead of reporting them as search outages. Backend search failures still return a degraded result.
## 2026-12-16 - Fix: recall sorts stored timestamps by instant (S3 audit F2)

- Source-memory and history output use chronological order even when timestamp strings use different offsets, fractional seconds, or a Neo4j zone suffix. The episode-search mixed-dimension fallback and temporal-fact recency cap use the same parsed order without changing relevance or rewriting timestamps.
- Unparseable timestamps sort with missing timestamps. This does not change as-of cutoff interpretation.
## 2026-12-17 - Bound oracle execution and validate retrieval evidence (S3 C8)

- Built-in local scorers run inline; extension workers share a 16-slot per-loop limit, keep their slot until exit, and return missing evidence if the caller's deadline expires. Batch oracles share the per-recall concurrency bound.
- Oracle evidence is validated before ranking. Failed or inapplicable evidence no longer dilutes valid evidence or counts as a contradiction. Only applicable calibrated relevance enters the rerank channel; valid historic uplift observes the family cap and excludes facts not yet valid or known.
- Extension oracles receive detached nested metadata without changing public container types. Explicit conflicts and mandatory admission checks still apply.
## 2026-12-17 - Fix: verify pending recall ownership before and after waiting

- An explicit pending recall accepts both stored default spellings and a verified legacy graph group, but no longer counts an unstamped, unpartitioned row toward its limit.
- Pending fallback and READY candidates recheck ownership after reading processing status. Global and session behavior, ordering, writers and stored data are unchanged.

## 2026-12-17 - Fix: preserve verified default scope in ranked recall (S3 F1 compatible reads)

- Ranked entity recall searches both persisted default partitions. Hydration uses the namespace stamp first, then the legacy graph group. Scoped ranked recall and its scope checks skip unverified rows without dropping independent verified results.
- Internal pending, history, timeline and scalar drill-down reads use the same explicit default aliases without changing omission, guards, paging keys, or scalar authority winner preference.
- This is the read compatibility slice only. Existing writer, lock, cursor, and public endpoint contracts are unchanged. Additive lane ownership, View identity reconciliation, assignment provenance checks, and data migration remain separate rollout gates.
## 2026-12-17 - Check namespace parameter-map custody in offline CI

- Extend the stamping and View repository checks to known query parameter maps, canonical scope-map expansions and View namespace keywords. Keep existing bindings and runtime behavior unchanged.

## 2026-12-17 - Guard episode embedding namespace bindings in offline CI

- Check the episode embedding query maps and Falkor handoffs, keeping the caller's backfill scope and re-embed fence list separate. The owner has no exemptions. Runtime behavior and storage are unchanged.
## 2026-12-17 - Test: characterize SQLite Recall Lab lineage before migration

- Synthetic fixtures distinguish the existing startup and INSERT rewrites from a query-only projection using test-supplied lineage. No runtime rules, schema, or stored data changed.
## 2026-12-17 - Prepare default-silo transport compatibility

- Separate an inactive client pin from the configured namespace inside the pin resolver. Existing pin strings, REST/MCP request behavior, authorization, and storage mappings are unchanged.
- Record and test how omitted, null, empty, and literal default namespace requests reach scoped reads and Python clients before any namespace contract changes.

## 2026-12-16 - Fix: section audit sees callers that belong to another unit

- `section_audit report` listed every caller owned by any audit unit as "caller removed", which marked about 1,200 checks stale for no reason. `impact` and the report also missed new callers of that kind. Both now leave out only a unit's own files, as the recorded snapshot does.

## 2026-12-16 - Fix: cross-encoder rerank degrades instead of failing recall (S3 audit C6)

- When rerank scores no candidate with a finite logit (or `rerank_top_n <= 0`), recall falls back to the oracle-only ranking instead of capping results with a false "reranked" note. NaN or infinite scores are treated as unscored in both rerank orderings.
- Text building and score casting now sit inside rerank's degradation boundary, so odd metadata or a short score list degrades to the RRF floor. Queries longer than 512 tokens are truncated (`longest_first`) instead of failing the rerank.
- The scoring slot is taken on the event loop before a worker thread is used, and server startup preloads the model in a worker thread, not on the loop.
- The reported rerank device is the provider ONNX Runtime actually activated; an explicit `cuda` request that ends up on CPU is reported as rerank unavailable (cuda never falls back, nothing is cached) and recall keeps the RRF floor.
- A blank `MENHIR_RECALL_RERANK_MODEL_DIR` is treated as unset everywhere. Invalid `recall_rerank_device` or `recall_rerank_threads` values fail at settings load, before any download.
- A transient boot-time model download failure is retried from recall (60 s backoff per attempt, 3 attempts in all); a digest mismatch is not retried. The ready log names the resolved device.
- In the `oracle_combined` ordering, `final_score` no longer rises down the list, so context dedup keeps the higher-ranked duplicate.
- The CLI hook gives rerank a 4 s budget, so a cold CPU rerank keeps unreranked context instead of losing all of it. The worker thread still runs to completion before the hook exits.
- `candidate_text` no longer repeats the text when name and content are the same.
- `recall_ranking_strategy` is now registered in `feature_flags.py` (the registry test treats `_strategy` as a mode suffix). Not changed: the six path/number knobs (model_dir, cache_dir, device, top_n, max_results, threads) stay out by the registry's design, which lists booleans and modes only.

## 2026-12-17 - Verify startup pin scope across graph backends

- Cover both stored default spellings, named and omitted scope, workspace selection, pin limits and the full-set receipt version on Neo4j and FalkorDB. The startup read contract is unchanged.

## 2026-12-17 - Use one temporal cutoff throughout recall (S3 F3)

- Recall snapshots one UTC clock. An explicit date includes its entire UTC calendar day; an explicit timestamp keeps its offset. Impossible dates in an explicit `as_of`/cutoff parameter return a validation error instead of defaulting to now; a date-shaped token in natural-language query text that does not parse (for example "2026-02-30") is ignored and the query recalls with no cutoff.
- Historical belief uses knowledge time separately from world validity, so a later correction does not erase what Menhir knew earlier. Invalid temporal rows cannot become current or push valid supporting rows out of the fact budget.
- The opt-in, client-visible `future` warden label and fact role identify future-dated facts, on ordinary recall as well as with an explicit future cutoff; they are returned and labeled, never refused or dropped, and never presented as current authority. A fact that starts after an explicit earlier cutoff is still excluded.
- World-ended memories (`invalid_at` in the past) on ordinary recall are returned flagged `historical` instead of refused, and their fact rows stay in `temporal_facts` (`ended` / `expired_world`). An explicit world-time cutoff still excludes them.

## 2026-12-17 - Rehearse restoring a frozen embedded graph

- Verify an isolated FalkorDBLite backup, restart and rollback against synthetic mixed-scope data and pending ingest state. No runtime behavior or production recovery controls changed.

## 2026-12-16 - Fix: shutdown no longer deletes a committed replay observation

- With `MENHIR_GRAPHITI_REPLAY_CAPTURE` on, a worker cancelled while its READY write was finishing deleted the staged observation even though the write committed, so that episode could not be replayed. The thread that writes READY now settles the row itself and deletes it only when the write was refused. After any other error the row is kept.
- This was the intermittent `test_worker_replay_backend_parity` CI failure. `test_billing_breakers` no longer depends on a 5 s real-time limit, which a loaded Windows runner exceeded.

## 2026-12-17 - Test: verify synthetic Stage 3 namespace preimages

- Compare frozen cohort counts, raw spellings, ordinals and hashes without deriving production ownership or executing a migration.

## 2026-12-16 - Fix: S3 C21 feedback input validation

- Recall ratings refuse invalid scores and explicitly blank receipt IDs before writing. Padded tokens are normalized without falling back to implicit rating.
- Usefulness windows reject invalid durations and compare offset-aware receipt timestamps.
- Focused tests cover both input boundaries and preserve valid rating behavior.
- The receipt store requires the issuing session for ratings; shared client IDs and unbound receipts no longer authorize ratings. Transport verification remains separate.
- Stateless Streamable HTTP does not advertise or accept recall ratings, and its recall responses omit rating receipts without changing query logging.
- Rating waits for the telemetry drain off the request loop. Receipt failures log a sanitized warning, and callers without rating access no longer get unusable rating hints.
- Remote-backed stdio still keeps its opted-in query telemetry local; remote feedback support and broader rating allowlists are deferred. Implicit ratings still use the issuing session's latest successful unrated receipt.
- Opt-in query telemetry now records the actual recall history/timeline results, context similarity and effective limit, packed build-context memory IDs, and server-bound identity on REST recall. Explorer feature reports read SQLite off the request event loop.

## 2026-12-16 - Fix: episode `source` labels no longer make a recalled memory look anchored (S3 audit S3.3.7 F01-F08)

- Recall's evidence kinds come from `episode_source_evidence_kind`: only `user` and `manual` (the labels the write-path user-tier check gates) count as anchors. Any other caller label (`git`, `test`, `project-scan`, `log`, harness names) maps to `agent_inference`; blank labels and Graphiti placeholder types (`message`, `text`, `json`) map to no kind. The check runs at read time, so rows already in the graph are covered.
- `:Evidence` node kinds are trimmed and lower-cased before use.
- `has_external_anchor` and `is_synthetic_only` live in the evidence-kind registry, are exact complements, normalise their elements and raise `TypeError` on a bare string. `self_reinforcement` delegates to them, so `["graphiti", "agent_inference"]` is now synthetic-only.
- `EvidenceOracle` has two tiers (anchored, not anchored); the 0.7 middle tier is gone.
- `resolve_touch` treats blank and non-string outcomes as pending and ignores case and padding. `within_meta_depth_budget` rejects non-int, bool and negative values.
- The `self_reinforcement` docstring now says guards 1, 2, 3 and 5 are not enforced in production yet, and the stale `EvidenceAnchorWarden` references are reworded.

## 2026-12-16 - Fix: an `agent_quoted` turn's evidence projection is no longer stamped `source='user'` (PR 1385)

- `create_evidence_projection` computes one boolean from the turn's `source_kind` (trimmed, lower-cased, `-` as `_`) before the `MERGE`, and on create stamps `source='agent_quoted'` with `source_confidence_for("agent_quoted")` for such a turn. Every other turn keeps `source='user'` and the user tier. The label is decided inside the statement, so a caller cannot pick it, and the `ADMITTED_ON` link is unchanged.
- The new projections preserve `agent_quoted`, and recall checks existing projections and their Graphiti twins against the original turn.

## 2026-12-17 - Separate WorkArtifact storage stamp from logical scope

- WorkArtifact creation uses the shared namespace stamp helper on Neo4j and Falkor. Today's stored value, return value, artifact and source identities, and locator handling are unchanged. No partition key was added.
- Before switching the default stamp, verify scoped and unscoped list, lookup, snapshot, question and declaration reads, retaining their existing policies. Check lifecycle status transitions separately: the mutation uses exact scoped matching in both reads and writes, plus a compare-and-set on the observed status, type and namespace. The current recheck coalesces NULL and empty; distinguish unknown ownership from verified default before an empty stamp becomes canonical. Do not substitute the wider shared-artifact read rule.

## 2026-12-16 - Fix: Beacon evidence keyed by project id, bound-only, honest about git (S3 audit C19)

- Evidence reads (overview, documents, files) are keyed by `structure_project_id`, so two checkouts or forks with one display name never mix. The by-name guard matches the exact root and reports `ambiguous` instead of taking `LIMIT 1`, and reads every same-named row: the old `LIMIT 50` could hide the real match or a duplicate.
- Evidence and the repository lookup are served only for a bound identity; superseded or conflicted identities are refused (or left out of the lookup) instead of causing "ambiguous repository". The repository lookup now requires the identity, so a project without one is not listed and cannot make a real repository look ambiguous.
- `capture_evidence` and the entity counts leave out `document-ingest` nodes. The provider fence also covers `name` and `root_path`, and an active-writer refusal names each writer and its age. Writers are not expired or reaped.
- `read_git_state` runs git through `git_binding`'s hardened invocation. A git failure or timeout raises `GitStateError` and refuses, and only a real unborn HEAD reads as empty.
- `normalize_repository` handles `git@host:/org/repo`. Both evidence versions derive `primary_language` the same way, and an empty `indexed_repository` is refused.
- `BaseTool.execute` puts buffered `[background-error]` warnings under a `background_errors` key when the result is a JSON object, so it still parses. `dump_evidence` leaves `__all__`, and `docs/agent-usage.md` cites scanner schema 14.
- Not covered: `get_beacon_evidence` still returns 403 to namespace-pinned clients over the backend client (F03).

## 2026-12-16 - Fix: Beacon subprocess, publication, generation and CLI (S3 audit C20)

- The Beacon child environment uses an explicit `LC_*` allowlist, so variables such as `LC_API_KEY` no longer reach the child. Every `OSError` from the child is wrapped, output is capped before decoding, invalid UTF-8 is refused instead of replaced, and URL credentials are redacted from errors. Failure diagnostics are capped before decoding too: an oversized stderr (or fallback stdout) is withheld whole, so no partial credential can survive a truncation.
- `generate_beacon` raises only `BeaconGenerationError`. It refuses an empty or malformed `expected_sha256` before running anything, and resolves `--beacon-python` to an absolute path once.
- Followups from the PR review: scan errors are wrapped, an explicit empty digest is refused, and a relative `PATH` entry is converted to an absolute path.
- Publication cleanup covers every step, not just `FileNotFoundError`. A failed stage write no longer leaves temp files, and a failed evidence write no longer leaves `.beacon-evidence-*.json` files. New manifests are published as `0o644`, and a refresh keeps the existing file's mode.
- `menhir beacon` no longer resolves `--repo` symlinks, so the publish root guard applies. It also configures logging, refuses an empty `--repo`, and reports reader and driver errors on one line.
- New tests cover a refresh with a changed payload and the CLI's `--refresh`/`--expected-sha256` paths.
## 2026-12-16 - Fix: recall query text stays out of logs and can always be erased (S3 audit C1)

- Recall logs and the opt-in recall audit trail show `sha256:<12 hex> len=<n>` instead of the query. Search, oracle and recall-lane failures that could echo the query log the exception type and stack, not its message.
- `recall_query_log` redacts credentials before storing, and every row names its namespace (`default` when none was given). `recall_history` queries were logged with no namespace even when one was passed. Session erasure now reaches the query text too.
- On upgrade, old rows without a namespace become `default`; old `recall_history` ones lose their query text, because their namespace was never recorded. Old recall-audit rows lose their raw query slice.
- A `recall_history` refused by the embedding provider scrubs the query it returns. A search lane that is cancelled no longer leaves its sibling running. Recall receipts are written off the event loop.
- Legacy padded or blank namespaces in `recall_query_log` are canonicalized on upgrade, so an exact-match erase reaches them.

## 2026-12-15 - Episode twin pins and flag_memory guards

- A flagged ingest now flags the Graphiti twin too, and `flag_memory`/`unflag_memory` act on both twins of an episode.
- Startup pins are scoped by namespace (queue twins have no `group_id`) and a pair is listed and counted once.
- `flag_memory` refuses evidence projections, derived Views, erased memories and legacy structural nodes
  atomically with the write, so a racing retire or erase cannot leave a pin.
- The route-namespace guard test now reads the real `routes_*.py` modules.

## 2026-12-15 - Fix: enum strings, Neo4j timestamps and namespace trimming in recall (S3 audit F1, F2)

- `NodeScope`, `FreshnessState` and `ProcessingState` are now `StrEnum`, so `str()` gives the stored value (`SESSION`, not `NodeScope.SESSION`). Scope and freshness checks that fell back to an enum default were comparing against the wrong text.
- The observation ordering and scalar-history recency reads parse timestamps with `parse_iso8601`, which accepts Neo4j's `[UTC]` suffix.
- `recall_context_memories` uses the trimmed namespace for every content read, matching its receipt key.
- `ScopeOracle` takes its dimensions from `SCOPE_DIMENSIONS` instead of its own list.

## 2026-12-15 - Fix: erase fences and tenant scope on bootstrap, recent and neighbour reads (S3 audit R2, R4)

- Session-neighbour reads, bootstrap pins and the recent-memories lane skip erased episodes.
- The relevant-pending read returns only Menhir's own queue episodes, not evidence-projection nodes.
- The recent-memories lane uses the shared tenant predicate, so rows that carry only `group_id` and both default-silo spellings match.
- Not covered: the `ErasureMarker` half of the fence on bootstrap pins, the recent lane and FalkorDB neighbours, which needs a live-tested query shape.

## 2026-12-15 - Fix: scalar View reads match both default-silo spellings (S3 audit R5-R7)

- Scalar View list, slot, history and drill-down reads use the shared tenant predicate, so default-silo Views stored as `default` are found when the caller passes an empty namespace, and the reverse. When a slot has a current View under both spellings, the slot read returns the caller's.
- `related_attributes` ignores case and padding, so a slot is no longer treated as its own newer rival.
- MCP `recall_timeline` now returns `invalid_at`, `expired_at` and `time_basis` on facts and `episode_uuid` on history entries.
- Not changed: View keys still include the spelling, so a slot written under both keeps two current Views until the spellings are unified, and `retire_counters_superseded_by_scalar` still matches one spelling.

## 2026-12-15 - Fix: empty temporal stamps and malformed fact counts (S3 audit F3, R1)

- `domain/temporal.py` now treats an empty-string stamp as absent in `is_current_belief`, `temporal_role` and `format_temporal_provenance`, as `was_known_at` already did. An empty `expired_at` used to make a current fact read as historical.
- `derive_edge_temporal_projection` returns `{}` for counts that are not numbers instead of raising, so recall falls back to the node's own timestamps.
- Updated the four S3.3.3 invariants that described the old behaviour.

## 2026-12-15 - Section audits: S3 invariant wording fixes

- Corrected 15 S3 invariants across 11 units whose text did not match the code (text only). The `muse-ember-1.1` claim check found 14 of them, and each was re-read against the code on `main`.
- The fifteenth, S3.6.1 I7, was unverified in that check: the suppression planner copies the query's subject from the provenance row, so its subject gate refuses only a row with no subject.

## 2026-12-15 - Section audits P5: merge of `main` and registry refresh

- Merged `main` and moved the invariant line citations it shifted to their current lines (S1-S7).
- Rewrote 70 invariants across 27 units whose code changed on `main` (text only).
- Assigned the 18 source files new on `main` to their units, with 11 new invariants. The unassigned baseline is 216 of 973 source files.
- Re-checked the 189 changed or new invariants with `muse-ember-1.1` (8 deliberately false claims were all caught). It marked 20 false: 19 were real and are corrected, and it was wrong on S7.2.5 I6, which is unchanged. The 7 it could not decide were checked by hand, which corrected one more (S1.2.2 I13).
- The polyglot size-cap part of possible issue #1299 no longer applies: file selection and the scan reader now enforce the 2 MB limit (S5.1.2 I11).
- Noted, not filed (comment drift only): the `list_episode_processing` docstring (`infrastructure/episode_maintenance.py:214`) says an empty namespace does not filter, but it selects the default silo.

## 2026-12-15 - Section audits P5: claim check of the S4-S7 invariants

- Checked all 717 S4-S7 invariants the same way as S1/S2: Meta's `muse-ember-1.1` judged each claim with the files it names, their first-party imports and `git grep` hits for its identifiers (12 deliberately false claims were all caught), and every claim it marked false was re-read against the code.
- 73 were marked false: 71 were real and are corrected (text only) across 48 units (S4 18, S5 9, S6 23, S7 21), mostly an `only`, `every`, `always` or `never` the code does not hold, or a wrong name or line. The model was wrong on 2 (S5.3.4 I3, S7.2.6 I6), which are unchanged.
- Not checked: 52 claims stayed `CANNOT_TELL` (S4 7, S5 15, S6 20, S7 10).
- S3 was checked too but not edited, because its audit is in progress: 14 of its 15 false verdicts are real errors, reported separately.
- Possible issue #1353: `_walk_no_inner_defs` (`project_scanner_symbols.py:163-173`) walks a def that sits directly in the body it is given, so calls inside a nested function are attributed to the outer symbol (S5.1.1 I7). S4.3.6 I6 now names the Falkor TODO link whitelist that differs from the domain one, already tracked as #1294.

## 2026-12-15 - Section audits P5: claim check of the S1/S2 backfill invariants

- Checked the 438 invariants added by the S1/S2 backfill against the code. A script checked every cited path, line range and named symbol; Meta's `muse-ember-1.1` then judged each claim against the source file (12 deliberately false claims were all caught), and every claim it marked false was re-read against the code.
- Corrected 70 invariants across 29 units (text only): 10 wrong or ambiguous names and citations (S2.2.9 error class names, `writes.py` shorthand, `CombinedExtractionReceipt` line range, `scalar_namespaces_failed`, `harmful_automatic_mutation_allowed_cypher`, `LINK_OUTCOME_` names) and 60 overstated or wrong statements, mostly an `only`, `always` or `never` the code does not hold.
- Not checked: 81 claims that depend on code the checker could not see stayed `CANNOT_TELL`, and 13 claims got no verdict.
- Possible issue #1340: a report-only session LLM budget refusal does not debit the session window, although the code comment says it does (S1.2.1 I57).

## 2026-12-15 - Section audits P5: file-level invariants backfill (S2.3)

- Added file-level invariants to the six S2.3 units, so `uncovered.py S2.3` now reports 0 unnamed (was 24): S2.3.1 +5 (I6-I10, 2 files), S2.3.2 +16 (I6-I21, 11 files), S2.3.3 +3 (I5-I7, 2 files), S2.3.4 +3 (I6-I8, 1 file), S2.3.5 +11 (I7-I17, 6 files), S2.3.6 +3 (I6-I8, 2 files). This is the last backfill pass.
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S2.3.{1,2,3,4,5,6}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Possible issue #1339: `services/metric_write_coordinator_saga.py:220-226` reads `float(before.get("value", nan))`, so a before-state whose `value` key is present but None raises TypeError before PREPARE, while `state_fingerprint` (`metric_write_coordinator_common.py:92`) treats a falsy value as 0.0. Unchanged on `origin/main`.
- Noted, not filed (the column is NOT NULL, so stored rows always have the key): `services/metric_write_coordinator_reconcile.py:350-358` `replay_prepared_row` catches only TypeError and ValueError for `json.loads(row["request_json"])`, so a row with no `request_json` key raises KeyError, unlike `classify_prepared_row` (66-69) which also catches KeyError. Unchanged on `origin/main`.
- Noted, not filed (error wording only): `infrastructure/metric_receipts.py:145-148` reports every `sqlite3.IntegrityError` as "receipt already exists", so a NOT NULL violation is mislabelled. Unchanged on `origin/main`.
- Noted, not filed (comment drift only): `services/metric_write_coordinator_common.py:83` says a None state "fingerprints as ABSENT", but it returns a hash and the `ABSENT` constant (72) has no user besides the facade import.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S2.2 part 2: S2.2.6-S2.2.10)

- Added file-level invariants to the five S2.2 units (part 2) that owned unnamed files, so `uncovered.py` run per unit id (S2.2.6 to S2.2.10) now reports 0 unnamed (was 50): S2.2.6 +18 (I7-I24, 12 files), S2.2.7 +10 (I6-I15, 3 files), S2.2.8 +9 (I6-I14, 3 files), S2.2.9 +33 (I7-I39, 20 files), S2.2.10 +19 (I6-I24, 12 files).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S2.2.{6,7,8,9,10}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree. Unwired code carries a "no production caller" fact confirmed by grep over `src/menhir` (`projection_coverage_service.py`, `realization_coverage_service.py`, `scalar_projection_materializer.py`, `scalar_projection_reconciliation.py`).
- Possible issue #1335: `infrastructure/falkor_backend/projection_lifecycle_core.py:57-59` and `projection_lifecycle_reconcile.py:258-260` compute `retained` without excluding a quarantined generation, unlike the Neo4j `_dirty_targets_tx` (`projection_lifecycle_repository_writes.py:254-259`); on Falkor a quarantined held generation cannot be superseded by a new write.
- Already fixed on `main` by #1302 (issue #1284), still present on this branch: `infrastructure/falkor_backend/projection_lifecycle_pending.py:49,83` passes every pending row through `_work_token_from_row`, so one corrupt row raises instead of being quarantined and skipped as the Neo4j scoped read does (`projection_lifecycle_repository_reads.py:423-428`).
- Noted, not filed (dead code): `domain/projection_coverage_types.py:35,56` define `EligibilityRole.RETRACTED` and `AuditFailureClassification.MULTIPLY_ACCOUNTED`, which nothing in `src/menhir` produces.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S2.2 part 1: S2.2.1-S2.2.5)

- Added file-level invariants to the five S2.2 units (part 1) that owned unnamed files, so `uncovered.py` run per unit id (S2.2.1 to S2.2.5) now reports 0 unnamed (was 30): S2.2.1 +16 (I7-I22, 7 files), S2.2.2 +6 (I7-I12, 2 files), S2.2.3 +12 (I7-I18, 6 files), S2.2.4 +9 (I6-I14, 4 files), S2.2.5 +19 (I8-I26, 11 files).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S2.2.{1,2,3,4,5}.json` were appended to; existing invariants and every other field are untouched. S2.2.6 to S2.2.10 are not touched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Noted, not filed (style only): `domain/scalar_history.py:35` imports the private `_dedup_occurrences_per_turn` from `scalar_state_fold`, a cross-module private import.
- Noted, not filed (style only): `services/lane_outcomes.py:63,77` the `failed is not None` branch can never be false for the current `_LANES`, so it is dead for now.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S2.1)

- Added file-level invariants to the six S2.1 units that owned unnamed files, so `uncovered.py S2.1` now reports 0 unnamed (was 12): S2.1.1 +11 (I7-I17, 4 files), S2.1.2 +8 (I7-I14, 3 files), S2.1.3 +5 (I7-I11, 2 files), S2.1.4 +3 (I7-I9, 1 file), S2.1.5 +4 (I7-I10, 1 file), S2.1.6 +1 (I7, 1 file).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S2.1.{1,2,3,4,5,6}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Noted, not filed (comment drift only): `services/typed_scalar_rules_semantics.py:24-33` carries a header comment about binding and persistence (C.4.3) that describes behaviour implemented in `typed_scalar_rules_binding.py`, so it reads as stale in this module.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S1.3)

- Added file-level invariants to the five S1.3 units that owned unnamed files, so `uncovered.py S1.3` now reports 0 unnamed (was 38): S1.3.1 +7 (I7-I13, 6 files), S1.3.2 +12 (I6-I17, 10 files), S1.3.3 +14 (I6-I19, 13 files), S1.3.4 +10 (I6-I15, 6 files), S1.3.5 +7 (I8-I14, 3 files).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S1.3.{1,2,3,4,5}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Possible issue #1324: `mcp/tools/ingest/retire_memory.py:73` calls `backend.retire_memory(node_uuid, reason=reason)` without `retired_by`, so `memory_retired_by` is always empty for MCP retires.
- Possible issue #1324: `services/subject_export.py:223-228` removes the whole output directory with rmtree when `_export` fails, even if the caller's directory existed beforehand.
- Possible issue #1324: `infrastructure/memory_queries_erasure.py:571-572` returns the empty result silently when the fence-lock match finds no row (namespace changed between preflight and lock).
- Possible issue #1324: `services/erasure_backfill.py:45` says "these five" but `CONTENT_BEARING_OPERATIONS` (54-61) lists six entries.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S1.2)

- Added file-level invariants to the seven S1.2 units that owned unnamed files, so `uncovered.py S1.2` now reports 0 unnamed (was 49): S1.2.1 +48 (I10-I57, 22 files), S1.2.2 +19 (I5-I23, 8 files), S1.2.3 +7 (I6-I12, 4 files), S1.2.4 +20 (I4-I23, 9 files), S1.2.5 +3 (I6-I8, 1 file), S1.2.6 +12 (I6-I17, 4 files), S1.2.7 +3 (I5-I7, 1 file).
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S1.2.{1,2,3,4,5,6,7}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line ranges whose first and last lines were checked in the current tree.

## 2026-12-15 - Section audits P5: file-level invariants backfill (S1.1)

- Added file-level invariants to the five S1.1 units that owned unnamed files, so `uncovered.py S1.1` now reports 0 unnamed (was 34): S1.1.1 +17 (I7-I23, 11 files), S1.1.2 +7 (I9-I15, 4 files), S1.1.3 +8 (I5-I12, 7 files), S1.1.4 +5 (I6-I10, 3 files), S1.1.6 +15 (I6-I20, 9 files). S1.1.5 was already fully covered.
- No ownership, baseline or test change: only `invariants` arrays in `.agent/audit/units/S1.1.{1,2,3,4,6}.json` were appended to; existing invariants and every other field are untouched. Each new invariant starts with its repo path and cites line numbers read in the current tree.
- Possible issue #1322: `domain/payload_scrub.py:42` calls `resolve_policy()` outside the try, so an invalid `MENHIR_SECRET_POLICY` raises a bare ValueError that `api/scrub_route.py:28-31` and `core/backend_scrub.py:36-37` do not convert to the withheld response.
- Possible issue #1322: `snapshot/extract_worker.py:162,169-173` lets a non-dict or key-missing child reply escape as AttributeError/KeyError without removing the root; `snapshot/extraction_writer.py:121-133,185-189` could remove a root created between the exists check and mkdir.
- Possible issue #1322: `snapshot/canonical_view.py:165-169,267-269` can leave an empty generation-0 view node after a failed publish or a mark_degraded on an absent view; `snapshot/snapshot_structure.py:79-167,236-243` does not de-duplicate node rows and silently drops edges with a missing endpoint.
- Existing S1.1.6 I4 ("promotion verifies before the flip") is overstated for the reused-root path (`snapshot/promotion.py:133-137` vs `150-153`); not edited, recorded under #1322. The `snapshot/__init__.py` docstring ("nothing here reaches the graph") is stale.

## 2026-12-14 - Section audits P5: S7.3 ownership mapping

- Section-audit registry: new units S7.3.1 (telemetry store core, connection seam, off-loop writer, lineage schema, recorders, `recall_store.py` composition and package facade), S7.3.2 (event, failure, episode-task, lab-run and LLM-usage records, the read-only tool-usage query and `task_ids.py`), S7.3.3 (lifecycle audit, merge audit, retention pruning, client and session registry), S7.3.4 (erasure inventory, purge and denylist; S1.3.3 and S1.3.4 keep watching these files), S7.3.5 (`config/feature_flags.py`) and S7.3.6 (`MemorySettings` and its env, core and validation modules, `settings_helpers.py`, `result_settings.py`, `env_file.py`, `infrastructure/paths.py`). The baseline drops from 250 to 216 files.
- Backfill into committed units (same commit): `recall_store_receipts.py` and `recall_store_query_log.py` are now owned by S3.5.9 (receipts were only watched; I6 now points at the owned file and new invariants I8 and I9 cite it), `recall_store_folds.py` by S2.3.5 (was only watched; new I6), and `recall_store_archive.py` by S1.3.1, the owner of `services/lifecycle_decay.py` (new I6); S1.3.4 no longer watches the archive file.
- Deviations from the spec: S7.3.2 is kept at seven files with `tests/test_mcp_telemetry.py` and `tests/test_cf165_persistence_boundary.py` as store-level evidence because most of these mixins are reached only through `McpTelemetryStore`, not by direct import; `oauth_as_db_path` and `repo_root_for_project` are recorded in S7.3.6 I9 rather than split into a unit. The drafting was done inline, not through delegate, because each cited line had to be confirmed against the file anyway.
- Left in the baseline: `config/__init__.py`, `config/feature_scope.py` (unwired, only re-exported), `config/graph_backend_config.py`, `telemetry/recall_store_diagnostics.py` (mixed), `core/backend_protocol_telemetry.py`, `infrastructure/graph_telemetry.py`, `services/scheduler_tasks_telemetry.py`, `mcp/telemetry/__init__.py` and `mcp/telemetry/tracker.py`.
- Known gaps are recorded under possible-issue #1316, not fixed: `feature_flags.py:104-105` describes the loopback profile as default or operator while `settings_model_core.py:19` also accepts `lean`; `settings_model_env.py:94-107` parses the LLM-call budgets with `minimum=1` while `settings_model_validation.py:47-50` allows 0; `settings_model_env.py:282-287` parses telemetry retention days with a bare `int()`; `recall_store_folds.py:45-70` `fold_failures_by_operation` has no production caller and, unlike its siblings, does not drop erased rows; `store.py:112-115` repeats the WAL pragma; `lifecycle_store_stats.py:35-47` leaves `session_registry` and `client_registry` out of the retention tiers without saying so.
- Test change is unit-ID additions only to the live ID sets in `tests/section_audit/test_registry.py` and `test_evidence.py`.

## 2026-12-14 - Section audits P4 step 1: report-only CI check

- New `python -m scripts.section_audit ci-report --event-name N [--event-path P] [--summary F]`: resolves
  base/head from the event payload (pull_request base/head SHAs, never the merge commit; merge_group
  base_sha/head_sha; push before/after; no comparison otherwise), runs `validate` at the head ref, the
  coverage count lines and `impact` base..head, and prints one markdown section (also appended to
  `--summary`). Always exits 0; Git, payload and tool errors become notices; a missing base commit
  (shallow clone) prints a `fetch-depth: 0` notice.
- New `section-audit` job in `.github/workflows/tests.yml` and the identical Forgejo copy: read-only
  permissions, no secrets, full-depth checkout, nobody `needs` it. Gating (P4 step 2) and labels
  (step 4) await maintainer agreement.

## 2026-12-14 - Section map: dissolve S8.1, add S3.6 scalar authority and S6.4 unattended execution

- `work-sections.md`: S8.1 "opt-in & unwired" dissolved; each slice moved to the section it serves (verifier
  sync S2.3, facets S3.1, assertion pipeline S3.4, Beacon S3.5, belief S4.1, L4 artifacts S4.3, snapshot sync
  S1.1, git staleness S5.3). Opt-in status is now an A01 finding, not a section.
- New S3.6 Scalar Authority & Suppression (split from S3.5) and S6.4 Unattended Execution & Recovery (scheduler,
  jobs, leases, sagas; split from S6.3).
- Registry: S8.1.1 -> S2.3.1 and S3.5.1 -> S3.6.1, old IDs retired in `history.json` with successors; records
  and findings stay as history and the successors start `never_reviewed`.

## 2026-12-14 - Section audits: cross-cutting X audit codes (erasure fence, namespace isolation, effective time)

- Audit codes may now be `A\d{2}` or `X\d{2}` (`AUDIT_CODE_RE` in `scripts/section_audit/registry.py`, shared with
  `evidence.py`); diagnostics name both forms. X codes follow the A-code rules: every unit assigns or excludes
  them with a reason.
- `.agent/audit/taxonomy.json` adds X01 Erasure fence, X02 Namespace isolation and X03 Effective time; the three
  pilot units (S8.1.1, S1.3.5, S3.5.1) assign them. Filed records are untouched; their taxonomy digest no longer
  matches, so their cells read stale and the X cells read `never_reviewed`.
- Tests cover assign-or-exclude, malformed codes, pre-X records and snapshot rows.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-14 - Section audits P3: pilot reviews, first evidence records, widened units

- Filed the three pilot reviews (S8.1.1 verifier sync, S1.3.5 derived reconstruction, S3.5.1 scalar view
  authority) with immutable records under `.agent/audit/records/`; all offline, blocked verdicts where a live
  engine or model was needed.
- Confirmed findings filed as #1251-#1254 (scalar authority: future-dated suppression, comparison intent,
  self-compared subject gate; rederive read without an erasure fence). S1.3.5/F01 duplicates #1165.
- Widened the three units' watches, tests and invariants per the pilots' registry feedback (dispatch sites,
  consumer chains, the reads feeding decisions, live tests); the pilot records now read `stale` by design.
- `.agent/audit/README.md`: record workflow (snapshot UUID as finding prefix, `--evidence` for files read) and
  "Writing a unit" lessons.

## 2026-12-13 - Section audits P2 remediation: verdict-gated coverage, drift reports

- `scripts/section_audit/evidence.py`: a cell may be `current` only with a completed verdict (`pass`/`fail`) — `not_run`/`blocked` are `unknown` and all-`not_run` records are rejected at filing. Evidence completeness and the unit digest are verified against the registry at `reviewed_commit`, freshness compares working-tree bytes on local runs, and unreachable/shallow reviewed commits are `unknown` (ancestry deliberately not required; blob equality is the proof).
- `scripts/section_audit/evidence.py`: self-invalidating evidence paths (changelogs, review files, other records, generated reports) are rejected in snapshots and records; nested unknown keys and malformed field types produce diagnostics instead of tracebacks; finding origin/resolution and supersede-sharing rules are cross-checked; free-text fields are scanned for credential-like patterns.
- `scripts/section_audit/report.py`: reports render coverage with a `Registry diagnostics` section (still exit 1) when only registry drift exists, group findings by unit and audit, include unit tests in impact relevance, derive registration points from `entry_points`, take `last_verified_commit` from governing records only, and share one import graph per inventory.
- `tests/section_audit/test_evidence.py`, `tests/section_audit/test_report.py`: verdict gating (template-only and blocked-supersedes-pass counterexamples), evidence completeness, unstaged-edit, shallow-clone, method/taxonomy/unit-digest and test-file staleness, historical deletion, two-audit partial rerun, self-invalidation, record hygiene, drifted-registry reports, grouped findings, fresh-inventory determinism, and impact test/entry-point coverage.
- `.agent/audit/README.md`: lineage policy (why ancestry is not required under squash merges), partial-as-unit-rollup, and drifted-registry report behaviour recorded.

## 2026-12-13 - Section audits P2: evidence records, coverage reports and impact

- `scripts/section_audit/evidence.py` (new): strict evidence-record schema and validation under `.agent/audit/records/`, human-completed `snapshot` templates (never certifying), Git blob and canonical-JSON digest fingerprints, and derived per-unit/per-audit coverage (`current`/`stale`/`unknown`/`never_reviewed`/`justified_na`) with superseding-link, partial-rerun and stale-plus-open finding handling. Records are appended, never edited.
- `scripts/section_audit/report.py` (new): deterministic coverage reports (Markdown/JSON, no timestamp; issue state labelled last observed) and `impact --base/--head` comparison (renames, affected units, ownership changes, new static callers, registration-point flags; dynamic-caller limits stated, never claimed complete).
- `scripts/section_audit/__main__.py`: `snapshot`, `report` and `impact` commands wired into the existing 0/1/2 exit-code CLI.
- `scripts/section_audit/inventory.py`: tracked blob OIDs recorded alongside modes for evidence fingerprints; `try_resolve_ref` helper for historical-commit freshness checks.
- `tests/section_audit/test_evidence.py`, `tests/section_audit/test_report.py` (new): synthetic three-commit proofs (watched change stales only affected cells, pure rename visibility, partial re-review, competing records, stale-plus-open findings, archived lookup by UUID, historical deletion, new callers, byte-identical reports) plus a marker-gated live-tree evidence check.
- `.agent/audit/README.md`, `.agent/scripts-index.md`: P2 contract, commands and status recorded; P3/P4/P5 remain unimplemented.

## 2026-12-13 - Section audits: rebase onto god-file main, gate live registry checks

- Rebased `feat/section-audits-p0-p1` onto the god-file-merged `main` (`64bbb3b8`); `.agent/audit/baseline.json` regenerated at that base (884 unassigned + 3 owned = 887 tracked source files) and unit watches refreshed to the concrete split modules (`memory_queries_rederive.py`, `recall_pipeline_run.py`, `runtime_scheduler.py`, scheduler-task splits).
- `.agent/audit/units/S1.3.5.json`: invariants I3-I5 corrected against `derived_rederive.py` — deletion applies to facts (entities are cleared to empty text), and provider failures (leave pending) are split from embedder failures (keep the rewrite, queue `embedding_missing`).
- `scripts/section_audit/inventory.py`: regular-file-only denominator (symlinks/gitlinks excluded), gitignore-aware untracked candidates, and missing-`git` now exits 2 via `GitEvidenceError` instead of a traceback.
- `scripts/section_audit/__main__.py`: CLI output written as bytes so JSON stays LF-only on Windows.
- `scripts/section_audit/registry.py`: tracked-but-deleted-in-worktree files get an explicit diagnostic for owns/watches/tests/entry points; symlink mode is reported regardless of denominator membership.
- `pytest.ini`, `.github/workflows/tests.yml`, `.forgejo/workflows/tests.yml`: live-tree registry checks moved behind the `section_audit_live` marker and deselected in CI until a P4 gate decision, so P1 remains non-blocking.
- `tests/section_audit/`: cacheinfo-based symlink tests (no longer skipped on Windows), gitignore and missing-git tests, subprocess byte-determinism, pinned-`--ref` CLI, deleted-file, and space/non-ASCII path coverage.
- `.agent/audit/README.md`, `.agent/scripts-index.md`, `.agent/plans/README.md`, `.agent/handoffs/HANDOFF-2026-12-11-section-audits-p0-p1.md`: post-godfile/GitHub state and marker gating recorded.

## 2026-12-15 - Episode lifecycle queries and state writes (S1 audit lane 2, partial)

- Lifecycle reads and resets skip erased and erase-marked episodes: `fetch_episode_processing`,
  `list_episode_processing`, `fetch_relevant_pending_episodes` (now on the shared tenancy predicate),
  stale/orphan/exhausted sweeps, the zero-extraction and force resets, `mark_episode_ready/failed/pending`.
- `mark_episode_pending` checks the claim instant whenever one is supplied, not only for a transient
  requeue, so a worker whose claim was taken over cannot requeue the new claim.
- Admin ops `fetch_episode_processing`, `force_reset_failed_episode`, `force_release_episode_lease` and
  `enqueue_pending_episode` enforce the caller's namespace (a pinned client's pin wins) inside the
  backend; a foreign uuid answers like a missing one. `namespace=None` is the explicit unscoped call.
- Force reset clears every retry, backoff and park field through one `RETRY_STATE_RESET_SET`.
- The verbatim-skip projection lookup no longer uses `CALL (n) {}` (Neo4j 5.23+ only) or map projection.
- Post-publish steps no longer fail a published episode on a hung model call: the timeout sits on the
  LLM calls only (edge repair, identity judge, rehydration merge), never on a call that runs graph
  writes. A lost claim (`FenceLost`) still reaches the worker, which must not compensate.
- The FalkorDB zero-extraction reset skips erased episodes and clears the full retry state.
## 2026-12-15 - Namespace erase covers rederive repairs, legacy rows and the rederive state machine

- Namespace erase and `count_namespace` select rows by the normalized tenant silo (`coalesce(namespace, group_id)`, blank = `default`), so legacy NULL and `default` rows are erased and a NULL-namespace sibling no longer keeps or wrongly deletes a shared assertion head. `DerivedRederiveRepair` queue nodes are erased with their namespace.
- Rebuild erase refuses a legacy twin without publish_seq or a twin in another namespace, and counts a shared entity once.
- Rederive loads only usable, unblocked sources before the bound (200, `sources_truncated` flag) and passes source times to the LLM; an entity with no supported source gets an empty summary instead of failing.
- A re-flagged terminal repair returns to `pending` with counters cleared; exhausted attempts from any failure path count as `failed`; malformed rows are marked obsolete; a missing re-embed operation stops the pass without spending an attempt.
- Erasure telemetry connections are closed after use.

## 2026-12-15 - Turn-evidence writes respect erasure; admission and intake validation

- `write_turn_evidence` (Neo4j and FalkorDB) writes nothing while an erase is in flight on the silo
  fence, or when the turn already stored under that key carries an `ErasureMarker`; it no longer
  re-stamps `evidence_generation` on a re-record. Once an erase has finished and deleted the turn,
  a retry with the same `turn_key` still recreates it: the turn_key tombstone is not built yet.
  A refused write is reported, not hidden: `POST /api/turn-evidence` answers 503 with `Retry-After`,
  and the capture CLI prints "not recorded" and counts the capture as failed.
- `evaluate_user_tier_claim` grants the user tier only to a turn whose role and declarant are both
  `user`. `POST /api/turn-evidence` normalises `declarant` (`User` becomes `user`, blank is absent)
  and rejects unknown values with 400; the capture hooks drop a non-string prompt instead of stringifying it.
- Idempotency keys are normalised in one place (strip, blank is absent, 256 characters) for REST,
  MCP and intake; the request digest uses the normalised bootstrap scope and user statement.
  `user_statement` has the same size bound as an episode. An episode READY with null touch counts
  is reported INGESTED with zero counts instead of FAILED. A retry that spans this upgrade and sent
  a non-canonical key, bootstrap scope or user statement may be treated as a new or conflicting
  request.
- `create_temporal` validates `target_date` on both engines, applies the bootstrap-scope pin rule
  and encodes its instants on FalkorDB (also `complete_temporal`); a blank `valid_at` is refused.
- The conflict list orders members by UTC instant, not by rendered string.
## 2026-12-15 - Publish fence binds to the node's namespace (S1 audit lane 1)

- Publish, copy and requeue lock the fence of the namespace stored on the queue node, never the
  claim's namespace and never a `'default'` fallback. A blank claim key, a mismatched key or a
  missing node fails closed (`claim_namespace_blank`, `namespace_mismatch`, `queue_node_missing`,
  `key_node_missing`, `key_mismatch`). `requeue_fenced` now takes the fence lock and refuses while
  an erase is in flight or the episode is marked erased.
- The worker recognises fence exceptions through `__cause__`, `__context__` and exception groups.
  Fence reasons are classified in `infrastructure/fence_reasons.py`: permanent reasons park the
  episode for review, transient ones requeue, unknown ones stay retryable under the attempt cap.
- FalkorDBLite publish writes the publish_seq bump and the twin link in one final statement, so a
  mid-publish failure leaves no commit marker. Graphiti's own entity writes are still not rolled back.
## 2026-12-15 - Snapshot promotion, extraction worker and writer hardening

- `promote_snapshot` reads the view generation before building, so a promotion that landed during
  the build is refused as superseded. It runs `verify_before_flip` on reused COMPLETE roots and
  `verify_after_flip` on an already-current retry. Cancellation and `KeyboardInterrupt` propagate
  unchanged instead of becoming `PromotionError`; a post-flip interrupt still compensates first.
- `materialize` refuses a plan over `max_file_count`, creates its root with an atomic `mkdir` so a
  racer's root is never deleted, and refuses an entry path that resolves to the root.
- `run_extraction` refuses a pre-existing root before spawning the child and maps malformed
  replies to `ERR_WORKER_UNREADABLE`.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-15 - Enrichment steps and retry policy fixes (S1 audit lane 8)

- Failure classification: a typed deadline/budget error with no message is graded, not defaulted to
  retryable; a per-job budget refusal outranks a chained transient 402; `billing_hard_limit_reached`
  and `credit_balance_*` are billing and never retried. A publication intent that does not finalize
  now fails the episode (`PublicationQuarantined`, parked for review) instead of stamping it READY.
- Retry poller: `TRANSIENT_RETRY_CAP` now binds completed-link and context-window rows; the failed
  retry backoff is capped at 3600 s; one raising candidate no longer aborts the pass (`errors` count
  added to the result).
- Enrichment steps: ISO-string `reference_time` is honoured; diff text is redacted before truncation
  and the budget is judged on the redacted body; edge repair writes the prefix-stripped fallback when
  no model is configured, tolerates unnamed edges, stores stripped facts and rejects DEL, C1, U+2028/9;
  link finalization passes the twin's MENTIONS uuids; every step normalizes the namespace through
  `claimed_namespace`. Graph writes and fence checks in the steps, and document-ingest path checks,
  run off the event loop; the detached ingest write task is retained.
## 2026-12-14 - Rederive repair honours the erasure fence and its namespace

- `load_derived_rederive_item` takes the repair's namespace, returns `fence_key`, `epoch` and `fenced`, and never returns the content of a sealed, erased or tombstoned cited episode, an episode from another namespace, or any content while an erase is in flight. A fenced item keeps its pending repair: the job defers it without an LLM call, a delete or a spent attempt (`fenced` count).
- `apply_derived_rederive` (rewrite, delete, entity summary, re-embed) runs under `execute_copy_fenced` and is scoped to the repair namespace; an erase since the read refuses the write. The registry entry is G-copy.
- `list_embed_pending_derived_rederive` returns the repair namespace (#1254).

## 2026-12-14 - Evidence linkage stays inside one silo and respects erasure

- `link_episode_admission` only draws `:ADMITTED_ON` between an episode and a turn in the same silo,
  with or without a caller namespace; `''`, no namespace and `default` are one silo, and a blank
  caller namespace means `default`. A refused link returns False, so `POST /api/episode-admission`
  and ingest intake create no projection after it. Evidence projections are stamped with the turn's
  canonical silo (`default`, never `''`).
- The link, the projection, `fetch_by_uuid`, `load_preceding_context` and `load_user_evidence`
  (Neo4j and FalkorDB) return or write nothing for a turn or episode with an `ErasureMarker`, or in
  a silo with an erase in flight. Verbatim-skip checks the turn and projection markers too.
- `load_preceding_context` no longer returns nothing for a blank or padded namespace.
- Ingest intake recovers a pending evidence projection the way the REST route does.
- FalkorDB's null-namespace cursor key no longer maps to `__nul__null`, a legal namespace. Watermarks
  stored under the old key on existing FalkorDB data are orphaned once: null-namespace turns replay.
## 2026-12-14 - Preserve erasure recovery state and namespace scope

- Native release now records the marker epoch in the same write that clears the namespace fence.
- Memory deletion and merge-audit cleanup record affected IDs in the graph until the SQLite inventory commits.
  Replay reads these IDs after a crash without deleting the derived nodes a second time.
- Erasure replay acquires a missing seal, retains recorded closure members and deletes a namespace in bulk.
- The backend client, runtime and coordinator preserve explicit default scope through replay.
- Erasure fences and scalar cleanup include assertion targets. Markers record each namespace's own epochs.
- Sealing includes direct turns and twin roots. Rebuild and evidence lookups preserve explicit default scope.
- Native seals revalidate targets under lock and write primary metadata with their markers.
- Subject suppression covers pending and permanent keys in batches. Erasure checkpoints each cascade result.
- Tests cover replay, target scope, suppression and gate detection in the text-writer lint.

- `erasure_coordinator.py` keeps the subject inventory pending when the residual check finds content.
- `test_erasure_coordinator.py` checks the persisted inventory after an interrupted SQLite purge.
- `erasure_compensation.py` clears pending twin work only after the coordinator confirms success.
- `test_erasure_compensation.py` covers rejected outcomes, retry success and the unlinked twin sweep.
## 2026-12-15 - Credential scrub on read paths, remaining writers and error text

- Recall results are scrubbed in every text field (authority layer, review reason, stale-anchor and
  provenance fields, note, query, search error, trace), off the event loop. When the scan fails the
  existing note is dropped with the rest. `recall_history`, `recall_timeline`, the remote
  `BackendClient` and Explorer kwargs-only `TemplateResponse(name, context=...)` are scrubbed too.
- Also scrubbed before storage: pending episode names, artifact ids, anchors and evidence, work
  artifact titles and code refs, todo `code_ref` (both engines), structure descriptions, docstrings
  and signatures (unquoted tokens included; `refuse` is honoured), the document ingest excerpt and
  Explorer lab runs.
- Errors and logs carry the exception class, not its text: `ingest_document`, the hook, LLM retry
  logs, the identity-gate veto log and snapshot promotion. A driver error in the idempotency lookup
  returns a FAILED result. `menhir secrets scan` reports a busy or failing store and exits 2.
- Erasure re-derivation no longer sends the existing fact text to the model, so deleted source
  content cannot survive the rewrite.

## 2026-12-15 - Credential scrub and scan fixes

- Multi-line PEM private keys are redacted whole (header, body and footer; an unterminated block to
  the end of the text). Before, only the header line was replaced and the key body leaked.
- `ScrubbedText` records the policy it was minted under. Text minted under `off` is re-scanned when a
  `redact` or `refuse` policy sees it, instead of being passed through as already scrubbed.
- `redact` replaces all hits in one pass, so a short hit cannot match inside an earlier placeholder.
  `scrub_payload` also scrubs string dict keys.
- Credential scans run in a worker thread in `ScrubbingBackend` and `ScrubbingAPIRoute`, and the
  detector serialises its process-global settings swap with a lock.
- `menhir secrets scan` (both engines) no longer skips `:TurnEvidence` (it has no `uuid`), also scans
  `:WorkArtifact` bodies, skips erased and marker-erased nodes, and a `None` namespace scans the
  default silo rather than every namespace.
## 2026-12-15 - Canonical view CAS, root lease transitions and extraction lease files

- `publish_root` and `restore_previous` take the view's write lock (`cas_probe`) before the
  generation is compared, so two publishers that read generation G can no longer both commit; the
  loser waits and is refused as superseded. `publish_root` with a non-zero expected generation
  matches the view instead of merging it, so a refusal no longer leaves an empty `:CanonicalView`.
- `renew_root`, `complete_root` and `retire_root` lock the root before their `WHERE`. `renew_root`
  now refuses an expired lease (it used to resurrect one the sweeper could already retire).
- `sweep_view_roots` skips purged roots (new `purged_at`) and the view's own current/previous roots,
  so neither fills the limit and starves the rest, and `purged_roots` counts only roots that held
  nodes. Existing roots without `purged_at` are marked on their next purge.
- Extraction lease files are written whole to a temp file and linked or renamed into place, a torn
  highest file occupies its generation as an expired lease instead of wedging `acquire`, only the
  highest file is read, and superseded generations are pruned on acquire.
## 2026-12-15 - Extraction policy sanitation and self-binding fixes (S1 W37-W42)

- Combined-extraction payloads: a non-list `extracted_entities` or `edges` is a `CombinedExtractionShapeError` instead of an empty READY extraction; edge fields are stripped; reserved marker checks on edge endpoints match anywhere in the name, like entities; titled-list synthesis never mints pronoun, role or marker names; `unresolved_author_suppressed` needs at least one suppressed edge.
- The adjacent repair context is loaded only when a repair pass runs (no READ_CONTEXT turn ids on a happy path), and the author-endpoint correction retry carries the repair-context instruction.
- `fact_markers` counts a negation only for an apostrophe contraction (`can't`), not a bare `t` (`T-shirt`, `AT&T`).
- Inferred-marker quarantine selects nodes by identity and also drops edges carrying marker text; `bind_inferred_self` rollback restores `attributes` even when it was `None`.
- `is_inferred_self_attributes` accepts only `self_tier == 'inferred'`; `eligible_self_evidence` rejects an unknown evidence kind; an inferred endpoint is refused when `turn_evidence_role` is assistant/tool/system; `_existing_canonical_node` requires the active identity and a canonical-self marker (or the canonical uuid) on the stored node; `_add_episode_owned` checks the resolution hooks for inferred enforce as well.

## 2026-12-15 - Edge-invalidation guard stays inside the episode namespace

- The guard's stored-source lookup is scoped to the edge's own namespace and cached by (namespace, uuid), so a uuid held by another namespace can no longer make an agent cause look human. A stored cause with no `r.source` is treated as unstamped, not as the calling episode's source.
- Kept-edge conflict records written inside the publish transaction now use the FalkorDB statement on FalkorDB (the extra reads the dialect from its own transaction), are bounded by a timeout, record a fail-closed keep as `kept_by = 'error'`, carry `namespace`, and append `cause_episode_uuids` as a list. A record is matched on (kept edge, cause edge, group), so rows written under the old uuid derivation are updated, not duplicated. Without a publish fence the record is written without fact text, and a failed write is logged with the ids and counted (`kept_conflict_write_failed`).
- `_records` accepts empty and list driver results; `_is_falkor_driver` reads `GraphProvider.FALKORDB`; a hook context without `episode` no longer raises.
## 2026-12-15 - Snapshot bundles stay inside the repository and inside the limits

- `menhir sync` no longer follows a symlink or Windows junction at a tracked path (or in a parent
  directory) out of the repository; such paths are omitted, and `write_bundle` re-checks containment.
- The archive planner enforces `SnapshotLimits.max_expansion_ratio` (now 100, the value it already
  used), refuses entries claiming bytes from zero compressed bytes, and checks the raw entry name so
  a backslash is refused on Windows too.
- The file-count limit counts only files that would be bundled, so a late `.env` refusal is not hidden.
- `prod.env`-style names are refused as secret risks. Manifest parsing refuses malformed omissions
  and bool/float/negative counts instead of crashing or coercing. A failed `git status` stops the sync.
- Upload client: broken replies, empty MCP content and bad chunk plans become upload errors and abort
  the reservation. Keyless loopback now hides the snapshot staging tools; staging endpoints run their
  file work off the event loop.
- Snapshot staging receiver: uploads record their namespace and a pinned caller reaches only its own;
  every chunk must match the declared plan exactly (zero chunk size and plans over 4096 chunks are
  refused); record changes are serialised per upload so a sweep, abort and chunk cannot overwrite
  each other; idle uploads cannot be revived, EXPIRED/FAILED stay final, zero-byte uploads seal at
  begin, and a non-upload directory under the staging root no longer crashes begin or sweep.

## 2026-12-14 - Client sync functional-test fixes

- Endpoint entities are keyed per file, `endpoint:{file}:{route}` (the snapshot path already did this),
  so a route defined in several files is one node per file instead of one node whose content names
  whichever file wrote last. `name` stays the route (`GET /`). Local ingest and client sync now agree.
  Old `endpoint:{route}` nodes are removed by the existing complete-scan endpoint prune; a truncated
  scan leaves them until the next complete one. The `endpoints` read orders by name then path.
- Structure reads that sort by line (`context`, `symbols` per file, directory and whole project, on
  Neo4j and Falkor) now break ties by name, then structure path, so two symbols on one line come back
  in the same order after every re-ingest.
- Publishing a checkout under a new name (`menhir sync <path> --name B`, or `ingest_project` with a
  new name) when its identity already owns a structure project under name A is refused before any
  write, instead of failing on the unique `(structure_project_id, structure_path)` constraint. The
  guard is part of the publication statement on both backends. Local ingest raises
  `StructureNameConflict`; observation apply returns `observation.name_conflict` (not `internal`) and
  does not retry. Renaming an indexed checkout is not supported.
- A local `ingest_project` of a folder that is already indexed, under a new name and without an
  identity action, is now refused before the scan. Before, it reported "Scanned <new name> ... Graph
  write running in background" and the background write then failed on the name check, so nothing was
  written and only the server log said so. The MCP tool now returns an error with code
  `name_conflict` and the same message as the publication check; over HTTP the backend answers 409
  and the client re-raises it. A same-name re-ingest and `identity_action="new"` are unaffected. The
  background check stays as the backstop for a race.
- `query_structure(query_type="projects")` shows each project's last write, e.g.
  `[last write: by=alice auth=verified source=observation:<id>]`, when one is recorded.

## 2026-12-14 - FalkorDB projection queue and certification parity (#1284)

- `projection_queue_reads.py` shares scoped pending scans and receipt validation across both backends. Malformed generations are quarantined while workers continue to valid work.
- `projection_lifecycle_pending.py` and `falkor.py` apply one commit deadline to fence acquisition, reads and the final atomic command. A slow Python callback must return before the deadline can be checked again.
- Added offline and embedded FalkorDB tests for corrupt work, stale receipts, review holds and timeouts.

## 2026-12-14 - Preserve default namespace in isolated search lanes (#1281)

- `graphiti_client_search.py` keeps explicit default searches scoped during fallback and rank tracing.
- `test_cf175_concurrent_lanes.py` checks default, named and unrestricted searches in both paths.

## 2026-12-13 - Observation tools move to agent tier; held-bytes quotas; write attribution (P4)

- The five observation tools (`begin_project_observation`, `put_project_observation_chunk`,
  `get_project_observation_status`, `abort_project_observation`, `apply_project_observation`) are
  now agent tier (OAuth scope `menhir:write`). The snapshot staging tools, `host_repository` and
  `unhost_repository` stay operator tier; `list_hosted_repositories` stays readonly. The receive-mode
  gate still applies.
- Staging quotas count held bytes: a RECEIVING upload counts its declared size, any other staged
  upload counts the bytes still on disk (zero once dropped). New `max_staged_bytes_per_principal`
  (default 512 MiB, never above `disk_budget_bytes`; an explicit larger value is refused at
  construction) and the instance `disk_budget_bytes` are both enforced at begin and re-checked after
  the reservation is written, so concurrent begins cannot both be admitted. The refusal code is
  `snapshot.upload.staged_bytes_for_principal`. Sealed-but-unapplied uploads no longer escape the
  caps.
- Concurrent begins can no longer both be admitted over a cap: the orphan sweep leaves a
  recordless upload directory alone until it has been idle for 60 seconds (it may be a reservation
  still being written), and a quota check that cannot read an existing record refuses the begin
  (retriable `snapshot.upload.disk_budget`) instead of counting it as zero.
- Every structure publication records who wrote it on the project identity, in the same statement
  as the publication check (`last_write_by`, `last_write_source`, `last_write_auth`,
  `last_write_at`). A refused write leaves the previous attribution untouched.
  `query_structure(query_type="projects")` rows carry a `last_write` object (null if never
  attributed). Source is `observation:<upload_id>` for remote applies, the session id for local
  ingest, and `system:watcher` / `system:rescan` for background writes.
- Under the shared static key the principal is the self-declared `x-menhir-user-id`, so the
  per-principal cap is fairness, not isolation, and attribution reports `auth: self_declared`.
  Registered client tokens and OAuth report `verified`; background writes report `system`.
- `menhir sync --send-observation` and the standalone `menhir-scanner --send-observation` now accept
  an agent key: `MENHIR_AGENT_KEY`, then (CLI only) `MENHIR_API_KEY`, then `MENHIR_OPERATOR_KEY`.
  Plain `menhir sync` (source-archive upload) still requires `MENHIR_OPERATOR_KEY`.
- `menhir-scanner --send-observation` now prints the same success line as `menhir sync`:
  `Applied observation: <outcome> (project <id>, scan generation <n>)`.
- `pip install -e scanner` now stops with a message to use `pip install ./scanner` (the build
  vendors menhir modules into the wheel, so an editable install could not import them).

## 2026-12-13 - Apply client observations to remote projects (P3b)

- `begin_project_observation` now requires `host_label`, `root_path` and `scan_started_at`
  (positive integer, Unix nanoseconds) and takes optional `name`, defaulting to the last
  component of `root_path`. The envelope is validated before anything is reserved
  (`snapshot/observation_envelope.py`); invalid fields are refused with
  `observation.host_label`, `observation.root_path`, `observation.name` or
  `observation.scan_started_at`.
- New operator-tier tool `apply_project_observation`, taking `upload_id`: it applies a
  validated, sealed observation to the structure graph without reading the client
  checkout (`services/observation_apply.py` settles the remote identity from the envelope
  and the observation's repository, then writes the supplied scan). It is idempotent per
  upload — repeating the call returns the stored outcome without applying again. Refusals
  carry `observation.unhosted`, `observation.stale_order`, `observation.name_owned`,
  `observation.stale_scan`, `observation.frozen`, `observation.invalid`,
  `observation.not_validated` or `observation.apply_in_progress`.
- `menhir sync --send-observation PROJECT_KEY` now sends that envelope, accepts `--name`
  and `--host-label` (default: sanitized hostname), and applies the observation after
  validation. It no longer leaves the graph unchanged: a validated send publishes the
  project structure. It still never falls back to a source archive.
- Ordering is never-backwards: an applied observation records its `scan_started_at` as
  the identity's `last_observation_at`, and a later apply whose start is not after the
  stored value is refused (`StaleObservation`, surfaced as `observation.stale_order`).
  Local ingest passes no observation time and is unaffected.
- The standalone scanner (`python -m menhir_scanner PATH --send-observation KEY`) sends the same
  envelope, accepts `--name` and `--host-label`, and applies after validation, like `menhir sync`.
- FalkorDB: the name-ownership check in the publication guard collects owner ids before matching
  rival identities. The previous form failed with "No record was given to locate a value with
  alias owner" when no project entity matched the name yet.
- An apply whose scan generation is superseded by a concurrent write is retried, up to three
  attempts in all; the result reports `attempts`.
- The remote-project lookup fails closed: when the graph cannot answer it, local ingest and
  the symbol rescan refuse, and the watcher reports every project as
  `remote_check_unavailable` and scans none.
- Remote projects — identity host `remote:<host_label>` — are skipped by the structure
  watcher (status `remote`), the background symbol rescan and Beacon evidence capture,
  and are refused by local ingest; they are updated only by observation upload
  (`services/remote_projects.py`).
- Tests: `tests/test_observation_apply.py`, `tests/test_remote_project_guards.py`,
  `tests/infrastructure/test_p3b_observation_order.py` and
  `tests/mcp/test_observation_apply_tool.py`.
- Staging fixes: the staging sweep now actually protects an in-flight apply (a terminal
  record whose apply is `applying`, started under an hour ago, keeps its record and bytes
  past `terminal_retention_s`); and `apply_project_observation` decodes the staged
  observation on a worker thread instead of blocking the event loop.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Hosted repositories, remote binding hosts and one identity per structure name

- Operators can register a repository the server hosts: `host_repository(remote_url)` and
  `unhost_repository(remote_url)` (operator tier) and `list_hosted_repositories`. The registry is
  the Part 1 repository subset in the graph on both backends: `(:Repository {hosted})` with a
  `(:RepositoryAlias {kind:'remote', key})` keyed by `remote_key`, uniquely constrained. Hosting is
  idempotent; unhosting leaves existing projects alone.
- Identity bindings can now live on a remote host: `remote_host(label)` returns `remote:<label>`
  (label `[a-z0-9][a-z0-9.-]{0,63}`), which can never equal a server hostname. The host is threaded
  through `bind_project_identity`, `lookup_project_root_binding`, `active_project_id_for_root` and
  the backends' `write_project_structure`; every existing caller keeps the server host.
- `settle_remote_checkout` binds a client checkout without reading the filesystem or running git:
  only a hosted repository, a new `(host, root)` is minted, a binding naming another repository is
  refused and never rebound. Nothing calls it yet; applying observations is the next phase.
- Behaviour change for every structure write, local included: a structure name belongs to one
  active identity. A write is refused with `StructureNameOwned` when another project id whose
  binding is still `bound` already owns the name; a superseded owner (after `identity_action=new`)
  may be replaced.
- Concurrency fix: on Neo4j two different identities publishing the same unclaimed structure name
  at once could both commit a project entity (each locked only its own identity). A name-bearing
  write now first takes an exclusive `(:StructureNameLock {name})` (unique constraint
  `structure_name_lock_unique`, created by the schema bootstrap), then the identity guard, so the
  loser is refused with `StructureNameOwned`. Lock order is name, then identity.
- Tests: `test_p3a_remote_identity.py` (offline) and `test_p3a_remote_identity_online.py` (CI
  online job), `test_hosted_repository_registry*.py`; tool inventory lists gained the three tools.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - A linked Git worktree can be ingested as its own project

- `ingest_project` (and the structure watcher) now accept a live linked worktree as a project of its
  own. The first ingest returns `needs_decision`, like any new directory; an operator
  `identity_action=new` gives it its own identity bound to that directory. Nothing adopts or touches
  the primary checkout's project, and a worktree whose folder name matches an already-recorded
  project still needs a distinct `name`.
- Submodules, stale or unresolvable worktrees and directories missing on the host are still refused.
  A write whose directory changed kind since the scan started is refused.
- `normalize_repository` moved to `domain/repository_identity.py` as `remote_key` (same behaviour;
  the old name remains an alias).

## 2026-12-13 - One file-selection ruleset for local ingest and client scans

- `ProjectScanner.scan` now selects files exactly as the client observation scan does, so
  `ingest_project` and `menhir sync --observation` index the same files and report the same
  `omitted_files`. Inside a Git work tree that does not ignore the directory (linked worktrees
  included) the candidates are tracked files plus untracked files Git does not ignore
  (`git ls-files`); elsewhere the walk applies the root's own `.gitignore`. Both modes omit
  secret-named files (`.env`, keys), symlinks and junctions, reserved, `:` and case-colliding
  names, and files over 2 MB, and count them. Git mode needs the git executable; without it
  the scan uses the walk with the root `.gitignore`. Other git failures (timeout, non-zero
  exit, unreadable index, unmerged entries) refuse the scan. Behaviour change for local ingest: secret-named and oversize files and
  in-root file symlinks are no longer indexed, untracked files in a repository now are, and a
  parent repository's ignore rules apply to a subdirectory scanned on its own.
- `scan_observation` is the shared scan plus client-only refusals (transfer limits, missing
  parser). `snapshot/observation_scan._Selector`, the tracked-files helper and the "no tracked
  files" refusal are gone. A `go.mod` is read through the scan reader and only when selected.
  Scanner schema version 14 invalidates stored fingerprints so projects re-scan.
- `tests/test_scan_selection_parity.py` asserts both paths produce equal results; it replaces
  `test_local_scanning_is_untouched_by_this_work`.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

