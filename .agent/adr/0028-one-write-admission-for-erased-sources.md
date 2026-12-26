# ADR 0028 — One Write Admission for Text From Erasable Sources

- **Status:** ACCEPTED (2026-12-21); implementation open. The owner approved the design, the behavior
  changes and the rollout below for 0.4.
- **Date:** 2026-12-21
- **Deciders:** ctharvey
- **Related:** extends [ADR 0018](0018-erasure-fences-every-writer.md) and amends its
  decision 5 (release of orphaned erases); amends
  [ADR 0019](0019-shared-facts-re-derived-after-erase.md) (decision 6) and
  [ADR 0020](0020-erasure-keeps-no-copy.md) (what an erase leaves behind);
  [ADR 0006](0006-recoverable-sagas-for-cross-store-mutations.md),
  [ADR 0011](0011-deterministic-versioned-replayable-ingestion.md),
  [ADR 0027](0027-falkordblite-opt-in-embedded-graph-backend.md); issues
  [#1345](https://github.com/Archolith/menhir/issues/1345),
  [#927](https://github.com/Archolith/menhir/issues/927),
  [#893](https://github.com/Archolith/menhir/issues/893),
  [#896](https://github.com/Archolith/menhir/issues/896),
  [#901](https://github.com/Archolith/menhir/issues/901),
  [#884](https://github.com/Archolith/menhir/issues/884),
  [#895](https://github.com/Archolith/menhir/issues/895)

## Context

ADR 0018 decided that every writer of memory text checks the erasure fence in its own transaction.
Three gaps remain. They were found by reading the code at `06218335`; the races were not reproduced.

- **Some writers are not on the fence.** `erasure_fence_registry.COPIERS` lists 10 `UNFENCED`
  entries: 8 in the product and 2 operator scripts. A typed-assertion write checks only for an
  `ErasureMarker` on its source. A namespace erase writes no per-member markers, so an assertion
  perceived before the erase can commit after it (#927).
  (Closed for typed assertions in step 3, 2026-12-23: `record_assertion` runs under
  `execute_copy_fenced` with the epoch read before its source. The subject is not checked for a
  marker: the self entity is recreated under its old uuid, whose marker is permanent.)
  (Also step 3, 2026-12-23: an erase now rebuilds scalar Views after it opens its fence. View
  writers now check the fence epoch and the list of open erases in the statement that writes.)
- **An erase forgets the retry keys it deleted.** `write_turn_evidence` merges on `turn_key`. After
  an erase, no node or marker carries that key, so a late client retry stores the text again
  (#1345). `add_memory` has the same shape: the erase removes `ingest_key` from the tombstone, so
  an idempotent retry finds no earlier episode.
- **The orphan sweep opens the fence of an unfinished erase.** `release_orphaned_erasing_ops` spares
  only `PREPARED` rows, so it releases an erase waiting in `NEEDS_REVIEW` (#893).

The shared primitive already exists. `execute_copy_fenced` locks the namespace fence, then checks the
epoch, running erases and source markers before it runs the write. The remaining writers do not use
it, and it knows only node ids, not retry keys.

## Decision drivers

- Erased text must not return through a running writer, a retry or a repair job.
- The check and the write must be atomic with respect to an erase, on both graph engines.
- A new writer must not be able to skip the check unnoticed.
- The record of an erase must hold no memory text (ADR 0020).

## Decision

**Invariant:** after an erase completes, no write may store text from an erased source if that write
carries the epoch it read with its sources, an erased source id, or a retry key the erase recorded.
Every graph writer of such text must carry the epoch, and the key when the client sent one.

The invariant does not cover:

- a client that sends the text again with no key or a new one, which is a new memory;
- a first write that reaches the graph only after a namespace erase finished, because it has no
  earlier epoch and no recorded key;
- data removed by a reset (decision 5);
- items erased before this ships, or erased by an older binary.

1. **One admission.** Every graph writer of text from an erasable source states its namespace, the
   epoch it read with its sources, and its source ids and retry keys. It is admitted only if the
   epoch is unchanged, no erase is running there, and no source or key is recorded as erased.
   `execute_copy_fenced` becomes this admission. The publish fence keeps its own transaction hooks
   but uses the same predicates.
   - For a derived writer the epoch is a required argument, so it can no longer be skipped with
     `read_epoch=None`. Only a first write of new text may state that it has none.
   - A shared item that an erase flagged `rederive_pending` has no marker. The admission also
     refuses a flagged item as a source or target, except for the re-derive job. The refusal is
     `source_rederive_pending`, and it can last long: the flag stays until the re-derive job has
     rebuilt the text. The flag check covers `:Entity` nodes. The relationship-fact
     writer runs under the claim fence and skips a flagged fact in its own statement.
   - A writer names the items whose text it reads or writes apart from the anchors it only links to.
     A text item is refused by a marker or by the flag; an anchor only by a marker. An approval's
     subject is an anchor although its name is copied into the assertion: the name is read after the
     claim's epoch, a flagged or erased subject is hidden from that read, and an erase keeps entity
     names. Any other text of an anchor must not be copied.
   - `write_turn_evidence` and `create_pending_episode` are on the admission, including the first
     write of new episode text. The key check and the create happen in one admitted write. The
     lookup before it is only a shortcut.
   - On Neo4j the admission locks, checks and writes in one transaction. On FalkorDB it holds the
     process's fence lock, which is sufficient because one process owns the file (ADR 0027). A
     FalkorDB write has no rollback, so each writer there must be one statement or one native
     command, and never a sequence that can stop halfway. A FalkorDB sequence under one fence hold
     is allowed only when every statement leaves nodes the namespace erase still reaches: each node
     carries the writer's namespace or is reachable from one that does.
   - The last product writers are on the admission: todos, with their reminder, `CREATED_FROM`
     edge and location writes in one admission; dated reminders (`TEMPORAL` memories); candidates,
     with a retry key built from the normalized namespace, source and cluster id
     (`candidate_stored_key`); L4 artifacts; and `WorkArtifact` create, register, attach source,
     declare from frontmatter and add open questions. The `WorkArtifact` writers name an artifact
     and read its stored namespace first to choose the fence key.
   - A citation is named as an anchor, which is refused only by an `ErasureMarker`. A namespace
     erase writes no per-member markers, so a citation of something removed by a namespace erase
     is not recognised; only a memory erase's marker refuses it.
2. **An erase records retry keys before it deletes.** Each erased turn's `turn_key` and each erased
   episode's `ingest_key` becomes one `ErasedRetryKey` graph node. So does each erased
   candidate's key, built from its namespace, source and cluster id.
   - **Properties:** `record_key`, `key_type` (`turn`, `ingest` or `candidate`), `namespace_key` and `op_id`.
     `record_key` is `sha256(key_type + "\0" + stored key)` in hex (`domain/erased_keys.py`). The
     namespace is not hashed again, because every stored key already contains it (turn keys the raw
     spelling, ingest and candidate keys the normalized one). Hashing also keeps a raw `turn_key` stored by an old
     release out of the record, so there is no separate `key_digest`. `namespace_key` is information
     only and is never looked up. A second erase of the same key keeps the first `op_id`.
   - **Storage:** the record lives in the graph because the check must share the write's
     transaction. It has indexes on `record_key` and `op_id`, required by the phase-one schema
     on both engines, so an existing install gets them at its next start. It needs no unique
     constraint: records are merged under the fence lock.
     It has no `group_id`, `namespace` or `uuid`, the namespace erase and reset must never match its
     label, and subject exports and replay snapshots leave the label out.
   - **Order:** seal, record keys, delete, release. The keys are read from the graph while the fence
     is held: for a memory erase from its targets and the closure the seal found, for a namespace
     erase from every member that exists after the seal. If recording fails, nothing is deleted.
     A scoped memory erase refuses, before writing any record, a target outside the caller's
     namespace. A reset records nothing; a stored mode that cannot be read records.
   - **Known gap:** the first attempt of a namespace erase is not held to a member list, so a
     turn or episode written between the recording and the delete is deleted without a record.
     The write admission refuses those writers while an erase runs, and now covers turns,
     episodes, dated reminders, todos, candidates, L4 artifacts and `WorkArtifact` writes.
     Todos and reminders carry no retry key, so the same text sent after an erase is stored as
     new. A candidate absorbed by a merge loses its own key: the merge deletes the absorbed node
     without carrying its candidate key forward, so a later erase cannot record it. After an
     erase, startup reconciliation can register documents still on disk again, because the files
     remain and registration is a first write of new text.
   - **Replay:** recording runs again before the deletes, including when the seal is skipped because
     its markers already exist. Keys of nodes that are already gone were recorded before the first
     delete. A namespace erase records in batches, and a crash between batches is replayed the same
     way. A replay held to a member list checks it in the transaction of each batch, for the keyed
     nodes of that batch, rather than once before all batches, and never records the key of a node
     that is not listed. Otherwise a newer memory could survive while its own retry key is refused
     permanently.
3. **Erased-key records do not expire.** They hold digests, never text.
4. **A refused retry is a permanent error.** `POST /api/turn-evidence` answers 410 with the code
   `erased` for an erased turn or key, and 503 with `Retry-After` and the code `erase_in_progress`
   while an erase runs. `add_memory` reports the same two outcomes over REST (`POST /api/memory`)
   and MCP (`add_memory` and `add_memory_and_track`, as refusals with the same codes). Clients must
   not retry a 410. A `TEMPORAL` memory with `valid_at` gets the same two outcomes.
   - **MCP and reconciliation:** `add_memory` on its dated path, `add_todo` and `add_candidate`
     return a tool refusal with the code `erase_in_progress` (try again later) or `erased`, with
     wording for what each write cited. Artifact reconciliation reports the refusal as a skipped
     action and retries it on the next run.
   - **Re-ingest:** `ingest_document` and `ingest_project` key their episode on a hash of the
     content. Running the ingest again is a new decision and not a retry, so after an erase they
     store the text under a derived key (`<key>:r1` to `<key>:r20`). The derivation is fixed, so a
     repeated run replays the episode already stored. During an erase they are refused with
     `erase_in_progress`. The admission itself has no bypass: an erased key stays refused.
   - **Limitation:** a turn stored before 2026-08-20 can carry a key without the namespace in it. A
     retry computes today's scoped key, which does not match that record, so the retry is accepted.
   - **Limitation:** a turn key hashes the namespace as the caller wrote it. The identical call is
     refused, but a retry that spells the same namespace differently (`default` instead of none, or
     with spaces around it) computes another key and is accepted.
5. **Reset is not erase.** The reset paths (`reset_namespace` and the phase 3 reset route) run
   through the backend's `delete_namespace` today. They will use an internal mode that records no
   retry keys, so the same data can be loaded again. The mode is not an argument of
   `delete_namespace`, because backend dispatch forwards a caller's arguments: `delete_namespace`
   always records, and only the reset operations reach the mode. A reset keeps the fence and epoch
   checks and does not remove records left by an earlier erase. The user documentation will say
   that a reset is not a privacy erase.
   The mode is stored in the operation's journal row when it is prepared, and a replay, retry or
   operator finish reads it from there. A request of one mode never continues an unfinished
   operation of the other: it is refused and deletes nothing. A row with no stored mode is an erase.
6. **Nothing but the erase itself or an operator opens the fence of an unfinished erase.** The
   orphan sweep releases an erase whose journal row is in a terminal state, or that has no journal
   row past the grace period. It never releases `PREPARED` or `NEEDS_REVIEW`.
   - The erase still releases its own fence after its graph step, before it purges the sidecar. This
     does not change. The fence protects graph text; the sidecar has its own denylist (ADR 0020). So
     an erase quarantined for sidecar residue does not hold the fence.
   - **A failed graph step keeps the fence closed.** Today the code opens the fence when the graph
     step fails and leaves the row `PREPARED`. A writer that starts afterwards can read a derived
     fact the erase had not yet flagged and copy its text under the new epoch. The owner decided on
     2026-12-21 that the fence stays closed instead, and Menhir retries the erase automatically. If
     the retries keep failing, writes there stay refused with a retryable error until an operator
     finishes the erase with a command.
   - **The retry is bounded and visible.** A scheduled job in the server retries with a growing
     delay. After a fixed number of failures it moves the row to `NEEDS_REVIEW`, which keeps the
     fence closed, and logs a warning that names the operation. The operator commands list it.
   - **A retry must not delete newer memories.** A closed fence does not prove that there are none:
     an operator script may write without checking it, an older version may have opened it, and
     an older version's `TEMPORAL`, candidate and todo writers did not check it. So a namespace
     erase records its members, and lists them again after the seal and before the first delete. An automatic retry without a graph-step record,
     including replay at startup, deletes only if every node it would delete is in that list. Each
     delete checks this in its own transaction. If a node is not listed or cannot be identified,
     that delete changes nothing, the retry stops, and only the operator command may finish the
     erase. This does not depend on which writers are on the fence. Today's list holds only nodes
     with a `uuid`; it must also cover turns and every other node type the erase deletes.
   - **Only the current attempt may act.** Elapsed time or an expired lease does not prove that an
     attempt has ended, and a statement already sent to the database can outlive the process that
     sent it. So each attempt has its own id and stores it on the fence before it deletes, even when
     a replay skips the seal. Every graph delete of the erase, and the fence release, locks the
     fence and checks that id in its own transaction; a check without the lock could pass just
     before a retry takes over. The completion record is written only if the attempt still owns the
     journal row. An attempt that lost its place changes nothing: it cannot delete, record
     completion or open the fence of the attempt that replaced it.
   - **A finished graph step is recorded.** Before the fence opens, the journal row stores that the
     graph step finished, what it could not cover, and the purge boundary below. If that write
     fails, the fence stays closed. A later replay of a namespace erase then never deletes from the
     graph again. Without that record, a replay would delete the whole namespace again, including
     memories stored after the erase. A replay without the record first lists the current members,
     so that their sidecar text is purged too. A replay of a recorded memory erase never closes an
     open fence, and repeats its deletes by id only while a fence still lists the erase.
   - **The sidecar purge has a durable boundary.** Several sidecar tables are purged by namespace
     name: lab runs, the recall query log, MCP events, merge snapshots and retained observations.
     Every purge by that name, including the first, covers only rows up to the boundary: the
     highest row id in each table, and for retained observations the epoch of the seal. The check
     for leftover text uses the same boundary, so newer rows cannot keep an erase from finishing.
     No clock is used. The boundary is captured after pending sidecar writes are flushed, stored
     with the graph-step record before the fence opens, and never changed. Purges by memory id
     have no boundary. A process that read erased text before the erase and logs it by namespace
     name only after the boundary leaves a row that no purge reaches. Today such a row is missed
     only if it is written after the purge.
   - **An operator cannot close an erase whose graph step is not recorded.** Today `clear-review`
     can move a quarantined erase to `COMMITTED` by hand (`cli/saga_ops.py`). That does not complete
     the purge, and the sweep then opens the fence, possibly over text that was never deleted.
     Step 1 refuses this without a graph-step record and adds a command that finishes the erase
     first. It also fixes #896, where the error text stored for one quarantine counted as residue
     of the next.
7. **The lint closes the list.** ADR 0018 says the `UNFENCED` list only shrinks. It now ends:
   `UNFENCED` is not allowed for a product writer. Operator scripts may keep it only with an
   owner-accepted reason. An `EXEMPT` entry must say why its text cannot come from an erased source
   or a retry. Two operator scripts keep it: `repair_embedding_dimensions`, which only
   recomputes the vector of a fact that is still there, and `replay_fold_flags`, which refuses
   the production graph.
8. **A stored request that cannot be read is never replayed.** No graph or sidecar work runs from it;
   the row moves to `NEEDS_REVIEW` and the fence stays closed. An erase with no recorded subjects is
   never closed as done either: replay moves it to `NEEDS_REVIEW` with `subject inventory is
   missing`.
9. **An operator finishes such a row by naming its memory or namespace.** The name is checked against
   the row's own columns and recorded subjects; a name that does not match changes nothing. For
   missing recorded subjects, a matching name may restore them only from the row's own column: a
   memory erase's `target_uuid`, or the namespace in a namespace erase's `target_key`. The stored
   request is never used to pick what is restored.
10. **A memory erase finished by name reports `stored_request_damaged`.** An erase finished over
    missing recorded subjects also reports it, with `ok` false, `row_closed` true and `complete`
    false.
11. **Gaps seen by the first attempt are stored before the step that would lose them.**
    `twin_missing`, `unknown_provenance` and `unfenced_inflight` are stored first, so a later attempt
    still reports them. A late-found entity held by another operation (`entity_held_by_other_operation`, #883) is stored as a `HELD_ENTITY` subject in the transaction that locks the others, so a replay still reports it.
12. **An attempt that removed or hid derived data answers `erased`**, never `nothing_to_erase`.

Three related fixes complete the behavior but are not part of the admission:

- An erase blanks the text of every dependent View version and keeps the node (#901). Current Views
  are rebuilt from the remaining evidence where that is possible. This amends ADR 0019 decision 6,
  which retires those Views and leaves their text in place.
- Remaining reads, including fetch by id, use the existing shared read predicates (#884).
- An erase that knows it skipped copies it cannot address reports `erased_incomplete` (#895).
  For the opt-in query log a memory erase does so with the reason `saved_queries_unchecked`. The
  erase is still finished: that reason alone never blocks writes or causes a retry. Saved lab runs
  are the exception (amended 2026-12-24): the labs are meant to move out of Menhir (#72) and no
  longer save runs, so a memory erase leaves old saved runs to the diagnostic retention window and
  is not incomplete because of them. `not_covered` still lists them. Amended 2026-12-25 (#895): the
  first start of 0.4 deletes the old saved runs, so this applies only to a run saved by an older
  version after that, or when that deletion failed. Runs saved without a namespace
  are the other case: no erase can reach them, so they make the erase report `erased_incomplete`.
  An erase also removes the leftover records: the check notes on the memory or in the namespace,
  an artifact's evidence note and reference when the artifact's memory is erased (evidence another
  memory also uses is kept), read markers for the erased turn or episode, and merge rebind records
  for the erased namespace or erased typed assertions. Artifact memories
  belong to no named namespace, so they and their evidence are erased by id only.

## Considered alternatives

### Fix each writer separately

Rejected. ADR 0018 already rejected this pattern, and the `UNFENCED` list is what remains of it.

### A separate library or service

Rejected. The check must share the write's transaction or lock, so each writer would still have to
change. Menhir is the only user.

### Add the keys to `ErasureMarker`

Not chosen. A marker is found by node id and exists only for a memory erase. A retry has a key and no
node id, and a namespace erase writes no markers.

### Expire erased-key records

Rejected. A retry after expiry would store the erased text again.

### Key the hashes with a server secret

Not chosen. It would make guessing harder for someone who has only the graph, but it adds a secret
that must never be lost or rotated: either would silently stop old records from matching.

### Store per-member markers for a namespace erase instead of comparing epochs

Not chosen for running writers. The epoch covers every member with one value. Retry keys still need
one record each, because a retry carries no epoch.

### Hold the fence until the sidecar purge commits

Not chosen. It would stop every fenced write in the namespace for as long as a sidecar quarantine
waits for an operator, and it would protect no graph text that is not already deleted.

### Store a minimum writer version in the graph

Not chosen for 0.4. Releases that already exist would not read it, so it cannot stop the writers that
are the risk here. It could help with a later change of this kind.

### Leave retired View text in place, or delete the View nodes

Leaving the text is rejected: it can be the erased text. Deleting the nodes is not chosen because it
would break the version chain and its links to evidence that remains.

## Consequences

- One database-visible rule covers running writers, retries and repairs.
- Writers in one namespace take the fence lock more often. Measured on 2026-12-22 for `add_memory` and
  turn capture, before (`738a2d76`) and after (`d8034f9e`) step 2, 88,000 writes, none failed. Values
  are p50 / p99 in ms:

  | Engine, writers | `add_memory` before | after | turn before | after |
  |---|---|---|---|---|
  | FalkorDB, 1 | 1.7 / 2.7 | 2.2 / 3.1 | 1.2 / 1.9 | 1.8 / 2.7 |
  | FalkorDB, 8 in one namespace | 10.9 / 21.3 | 15.4 / 24.7 | 4.9 / 24.3 | 15.3 / 19.9 |
  | FalkorDB, 8 in 8 namespaces | 10.7 / 21.1 | 12.6 / 36.2 | 5.1 / 24.7 | 8.6 / 20.7 |
  | Neo4j, 1 | 9.2 / 13.5 | 11.9 / 17.2 | 5.7 / 9.0 | 8.8 / 16.4 |
  | Neo4j, 8 in one namespace | 23.0 / 45.7 | 59.0 / 379.7 | 21.1 / 148.2 | 41.3 / 281.6 |
  | Neo4j, 8 in 8 namespaces | 21.8 / 62.1 | 40.0 / 79.4 | 12.9 / 22.2 | 30.4 / 51.1 |

  The worst case is Neo4j with eight writers in one namespace, where the p99 varied from 310 to
  1,528 ms between repeats. A write also waits for as long as an erase holds the fence lock. The runs
  used embedded FalkorDBLite, no vector indexes, synthetic erased-key records and a host that was not
  guaranteed quiet.
- Recording a typed assertion takes the same lock. Measured on 2026-12-23 before (`07d30878`) and after
  (`04ddff36`) the typed-assertion part of step 3, 44,000 writes, none failed, p50 / p99 in ms:

  | Engine, writers | assertion before | after |
  |---|---|---|
  | FalkorDB, 1 | 6.5 / 10.6 | 7.5 / 12.1 |
  | FalkorDB, 8 in one namespace | 56.4 / 132.0 | 73.3 / 86.4 |
  | FalkorDB, 8 in 8 namespaces | 72.0 / 91.4 | 72.5 / 92.7 |
  | Neo4j, 1 | 9.0 / 14.2 | 12.4 / 19.1 |
  | Neo4j, 8 in one namespace | 21.1 / 169.3 | 58.9 / 508.1 |
  | Neo4j, 8 in 8 namespaces | 15.2 / 172.0 | 29.9 / 257.5 |

  The conditions were the same as above. The FalkorDB medians overlap between repeats; the Neo4j ones
  do not. The single epoch read before each batch of rows is not included.
- `add_memory` is refused, and can be retried, while an erase holds its namespace. Before the
  admission covered it, it was accepted.
- While an unfinished erase holds the fence, the affected namespace's fenced writes are blocked until
  a retry or an operator finishes it. That happens after a failed graph step, after a crash between
  seal and release, or when the release itself failed. A lasting graph fault therefore blocks writes
  in that namespace until an operator acts. Every product writer of step 3 checks the fence.
- An unfinished namespace erase without a graph-step record, such as one from an older version, can
  only be finished by deleting everything now in the namespace. The operator command shows how many
  newer memories that includes and refuses without an explicit flag.
- Erased-key records grow with the number of erased items. They stay in the graph permanently, beside
  the ids in `erasure_subjects`. This amends ADR 0020, which called those ids the only trace.
- When a client sends neither a prompt id nor a key, `turn_key` is derived from the text. Repeating
  that exact text in the same session, source and directory is then refused after an erase. A client
  avoids this by sending a prompt id or its own key.
- For those text-derived keys, someone with database access who also knows the session details could
  confirm a guess at erased text.
- Blanking a View also removes text that came from other memories until the View is rebuilt.
- Items erased before this ships stay unprotected against retries, because their keys are gone.

## Stored erase result (added 2026-12-25)

A finished erase saves its final result in `graph_operations.erasure_result`: a base reason, fixed
reason codes, whether a replay finished it, and the claim token. It holds no memory uuid, namespace,
name or exception text. It is written in the same update that sets `COMMITTED`, and read
(`read_erasure_result`) only when the row is `COMMITTED` by the claim that wrote it. Anything else
reads as not recorded. A result marked resumed may lack codes that a replay cannot derive again.

Known limits:

- A late twin is found after the commit, and the failure code is added to the row before the
  follow-up runs and again after it. The saved result can look clean if the process stops before the
  first addition, or if that addition fails and the second one fails or never happens (the follow-up
  raises or the process stops).
- A late twin that the sweep finishes later leaves the old `late_twin_erase_failed` code in place.
- A graph error while checking for a late twin saves `late_twin_erase_failed` even if there was none.
- A replay that repeats the purge saves what the repeat run found, not what the first run found.
- The reasons a re-sent namespace erase carries over are lost if it stops before its commit. The
  earlier erase's own record keeps them.

## Rollout

Each step is its own pull request and leaves the system working:

1. Fence release and quarantine (#893, #896), with the operator command and the graph-step record.
   A second pull request keeps the fence closed after a failed graph step and adds the attempt ids
   and the automatic retry. Both ship in the same release: with only the first, a failed namespace
   erase still opens the fence, and its replay can delete memories stored since.
2. The admission, erased-key records and both retry paths (#1345).
3. The other product writers, then the lint rule (#927).
4. View text and the remaining reads (#901, #884).
5. Honest erase results (#895).

**Older processes.** A release with any of steps 1 to 3 must not share a graph with an older Menhir
process, including a CLI or script run from an older checkout. An older sweep releases quarantined
erases, an older replay ignores the graph-step record, an older writer does not check erased keys,
and an older erase records none. Nothing enforces or detects this. The release notes must tell
operators to stop every older process first. They must also say that an erase left `PREPARED` by an
older version cannot be fully protected: a replay cannot record the keys of nodes that are already
deleted, and finishing a namespace erase in either version deletes memories stored since. Only the
new operator command shows how many first.

**Rollback.** Finish every `PREPARED` and `NEEDS_REVIEW` erase before going back to an older release,
and stop every newer process first. An older release ignores the graph-step record, so its replay can
delete a namespace again, including newer memories, and its sweep opens the fence of a quarantined
erase. Nothing enforces this, so the release notes must say it. With no unfinished erase, going back
is safe for existing data: the older release ignores `ErasedRetryKey` nodes. The protection is off
while it runs, and items it erases have no key records after the upgrade is repeated.

## Verification required

Each graph case runs on Neo4j and FalkorDB:

- A writer reads its source, an erase completes, and the writer then commits: refused, for a memory
  erase and for a namespace erase.
- A turn and an `add_memory` call are retried with the same key after an erase: refused with 410. A
  new key: accepted. During the erase: a retryable refusal.
- The same key after each reset path: accepted. After an erase and then a reset: still refused.
- A same-key create races the erase, both before and after its keys are recorded: no erased text
  remains once the erase completes.
- The erase crashes after the seal, between recording batches, and after recording but before
  deleting. Each replay finishes with every key recorded once.
- The graph delete fails after the keys are recorded and another writer tries to copy a derived fact:
  refused. The automatic retry then finishes the erase, and no erased text remains.
- Retries keep failing: the row moves to `NEEDS_REVIEW`, writes stay refused, and the operator
  command finishes the erase.
- A namespace erase fails its graph step and a node is then added, by an `EXEMPT` writer while the
  fence is closed or by any writer after an older version opened it: neither the scheduled retry
  nor startup replay deletes anything or records the new node's retry key, and the operator command
  refuses without the flag. With no new node, the retry finishes. Every node type that a namespace erase deletes is listed.
- An operator tries to close a quarantined erase that has no graph-step record: refused, and the
  fence stays closed.
- Writing the graph-step record fails: the fence stays closed. A crash between the record and the
  release: the replay deletes nothing from the graph and opens the fence.
- An attempt loses its place to a retry, and then its delete, its fence release and its completion
  record each run late, both while the retry runs and after it finished: none has any effect, and
  the fence of the retry stays closed until the retry opens it.
- A namespace erase finishes its graph step and is quarantined, a new memory is stored, and the erase
  is then finished: the new memory and its sidecar text remain, and so do newer rows in every table
  that is purged by namespace name. Older rows are blanked. The same holds for rows written after
  the fence opens and before the first purge, and when the first attempt crashed between those two
  points.
- Every sidecar column that is purged by namespace name has a boundary rule; a test fails without one.
- Erased-key records survive a namespace erase and a reset of their namespace.
- The orphan sweep keeps the fence for `PREPARED` and `NEEDS_REVIEW`, including after a failed
  release, and releases it for `COMMITTED`, `REVERSED` and `FAILED`. The operator command finishes a
  quarantined erase.
- A FalkorDB write that fails leaves no partial text.
- The lint fails for an `UNFENCED` product writer.
- After an erase no dependent View version holds its text, no read path returns it, and an erase that
  skipped known copies, other than old saved lab runs, reports `erased_incomplete`.
- No erased-key record contains memory text.

## Evidence in the repository

- `src/menhir/services/erasure_fence_registry.py` (`COPIERS`)
- `src/menhir/infrastructure/publish_fence.py` (`execute_copy_fenced`)
- `src/menhir/infrastructure/erasure_fence.py` (`release_orphaned_erasing_ops`)
- `src/menhir/services/erasure_coordinator.py` (`_erase_and_verify`, `replay_prepared_row`)
- `src/menhir/infrastructure/base/graph_writes.py` (`write_turn_evidence`)
- `src/menhir/infrastructure/typed_assertion_models.py`
- `src/menhir/infrastructure/memory_queries_core.py` (`NAMESPACE_ERASE_PREDICATE`)
- `src/menhir/services/ingest_intake.py`, `src/menhir/api/routes_ingest.py`
- `tests/test_erasure_text_writer_lint.py`, `tests/test_erasure_fence_seal_online.py`

## Non-goals

This ADR does not cover backups, log files, model-written paraphrases (ADR 0019), full indexing of
lab payloads by memory, the benchmark-only `namespace_rebuild_erase.py`, or the remaining P2 erasure
issues.
