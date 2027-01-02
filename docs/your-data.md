# Your data in Menhir

Menhir stores memories in Neo4j, or in an embedded FalkorDB file (experimental, see
[the README](../README.md#install-and-start)), and keeps a local SQLite telemetry sidecar next to it. This page
lists every store, how long it is kept, and how to remove it. Erasure is incomplete today: see
[What deletion does not remove yet](#what-deletion-does-not-remove-yet).

## Where things live

| Item | Location |
|---|---|
| State directory | `MENHIR_STATE_DIR`, else `WORKSPACE_ROOT/.agent`, else `~/.menhir` |
| Telemetry sidecar (SQLite) | `MENHIR_MCP_TELEMETRY_DB`, else `<state dir>/mcp_telemetry.db` |
| Neo4j | `NEO4J_URI`, default `bolt://localhost:7687`. The bundled compose file keeps data in the `neo4j_data` volume. |
| Embedded FalkorDB (only with `MENHIR_GRAPH_BACKEND=falkor`) | `MENHIR_FALKOR_PATH`, default `menhir.rdb` in the state directory. Beside it sits the write log folder `<file>.aof` (for `menhir.rdb`, `menhir.rdb.aof`). Where this page says Neo4j, the same stores are used. Deleted text can stay in that log until it is compacted or Menhir stops cleanly. Retention and erase on FalkorDB have not been verified store by store, and FalkorDB file clean-up is still issue #1706. |
| Log files | `MENHIR_LOG_DIR`, default `<cwd>/logs` |
| OAuth state | the `oauth_as_dir` setting, else `MENHIR_OAUTH_AS_DIR`, else the state directory |
| Secrets (`.env`) | `ENV_FILE`, else `./.env`, else `<state dir>/.env` |
| Hook files (only if you install the hooks) | `~/.claude/menhir-turns/*.json` (`MENHIR_TURN_STASH_DIR`), `~/.claude/menhir-turn-hook.log` (`MENHIR_TURN_HOOK_LOG`), `~/.claude/hooks/.turn_counter.json`, `~/.claude/hooks/project-index.json` |

## What Menhir stores

| Store | What it holds | Where | Kept for | How to remove |
|---|---|---|---|---|
| Memories | Raw memory text (up to 48,000 chars), optional `diff` (up to 50,000 chars), source, session and user ids, namespace, embedding. The Graphiti twin episode carries the same body and diff. | Neo4j `:Episodic` | Indefinitely. A daily job can replace a body with a summary; demoted SESSION memories are deleted after 14 days. A merge keeps the higher scope of the two memories and clears the survivor's expiry date; an unmerge does not bring an expiry date back. | `delete_memory` |
| Entities and facts | LLM-extracted entity names and summaries, fact text, embeddings | Neo4j `:Entity`, `RELATES_TO` | Indefinitely | `delete_memory` on the entity uuid removes one entity and its edges. Nothing removes a single fact edge. |
| Views | Scalar, history, timeline and counter values built from memories | Neo4j `:Entity` with `view_kind` | Indefinitely | `delete_memory` on the view uuid |
| Typed assertions | Typed claims extracted from turns and memories | Neo4j `:TypedAssertion` and related heads | Indefinitely | Removed with their memory by `delete_memory`, and by `delete_namespace` |
| Hook-captured prompts (TurnEvidence) | Accepted raw user prompts with `cwd`, `transcript_path`, `prompt_id`, session id, git branch and commit | Neo4j `:TurnEvidence` | No pruning found | `delete_memory` (also removes turns admitted by that memory), `delete_namespace` |
| TODOs | Content, code ref, priority, status, due date | Neo4j `:Todo` | Indefinitely | `delete_namespace`. No tool deletes a single TODO; `close_todo` and similar only change status. |
| WorkArtifacts | Title, type, status, source path and hash, open questions | Neo4j `:WorkArtifact` | Indefinitely | `delete_namespace`. No tool deletes a single one. |
| Candidates and flags | Low-trust candidates; `user_flagged` markers | Neo4j nodes and properties | Candidates until reviewed; flagged memories are exempt from decay | `delete_memory`; `unflag_memory` |
| Code-structure graph | File and symbol names, paths, signatures, first-line docstrings, README first paragraph | Neo4j, shared group (empty `group_id`) | Refreshed every 30 minutes by default; rescans prune stale entries | No tool |
| Scan memory | What the last scan read from each file of a project on the server's own machine, so that a rescan reads only changed files: names, paths, signatures, imports, call targets, first-line docstrings, endpoint paths and a hash of the content | One SQLite file per project folder in `<state dir>/scan-memory` | Rewritten by each scan; a deleted file's rows go with the next one. Kept when the project folder is gone | Delete the files while no scan runs. The next scan reads everything again. |
| File-event metadata | Dirty flags, file hash and mtime on existing file entities | Neo4j file entities | Overwritten per event | No tool |
| Telemetry (observability) | `mcp_events` (500-char payload preview, sizes, client, session), `lifecycle_events`, `episode_task_events`, `lifecycle_actions` | Sidecar SQLite | 30 days (`MENHIR_TELEMETRY_OBSERVABILITY_RETENTION_DAYS`) | Erasure clears addressable rows; the one-time unmatched history clear blanks unmatched rows (below); old `mcp_events` rows with no key are cleared once at the first start (below) |
| Telemetry (diagnostic) | `failure_events` (may hold prompt previews and tracebacks); the legacy `recall_receipts` table (old recall ratings, no longer written) | Sidecar SQLite | 90 days (`MENHIR_TELEMETRY_DIAGNOSTIC_RETENTION_DAYS`) | Erasure by episode or namespace; erasing a memory also clears the failure text of its whole namespace (below); the one-time unmatched history clear blanks unmatched `failure_events` rows (below). No erase removes existing `recall_receipts` rows, which hold no memory text; they go when they age out. An export of the whole store includes them, a namespace export does not |
| Conflict suppressions | `conflict_resolutions`: the two memory uuids, status, action and reviewer of each resolved conflict, used to keep resolved pairs suppressed | Sidecar SQLite | Never pruned; `conflict_cooldown_days` only decides whether a row still applies | Not reached by erasure (the columns are classified as non-content) |
| Revisions | Full old and new field values, including pre-compression original content (the rehydration archive) | Sidecar `memory_revisions` | 14 days (`MENHIR_REVISION_RETENTION_DAYS`) | Erasure by node uuid; the one-time unmatched history clear blanks unmatched rows (below) |
| Merge and graph-operation journals | `merge_audit` (full content of absorbed nodes); `graph_operations` (full snapshots of merged and TTL-deleted nodes) | Sidecar SQLite | Never pruned | `merge_audit` is marked erased by erasure; erasure also purges the `graph_operations` snapshots that name an erased item; the one-time unmatched history clear blanks unmatched closed delete snapshots and errors (see below) |
| Usage, registries, leases, queues | `llm_usage_events` (tokens, model, may hold prompt text in error fields), client and session registries, scheduler leases, pending actions, `erasure_subjects`, `departed_subjects`, the `departed_subjects_backfill` marker | Sidecar SQLite | Never pruned | `llm_usage_events` by episode via erasure; a namespace erase uses `departed_subjects` to purge that namespace's history; the one-time unmatched history clear also blanks unmatched `llm_usage_events` and `pending_actions` text (below); these rows themselves stay and the rest has no removal path |
| OAuth and client state | `client_tokens.db` (SHA-256 token hashes), `menhir_oauth_as.db` (OAuth clients, auth codes, refresh tokens), signing key | OAuth directory | Auth codes 120 s; refresh tokens 30 days; stale unused clients 24 h; revoked clients stay | `revoke_client` (soft) |
| `.env` | API keys and secrets | See above | Until you remove it | Delete the file |
| Logs | `server.log`, `server.err.log`, `server.access.log`, which may include memory text | Log directory | Rotated: 5 MB x 3 backups each | Delete the files |
| Hook client files | Turn-id stash, failure log (never the prompt text), turn counter, project index | `~/.claude` | Stash files are never deleted; hook log has no rotation; counter entries 24 hours | Delete the files, set `MENHIR_TURN_EVIDENCE_ENABLED=0`, or remove the hooks |
| Backups | Optional graph export (`scripts/export_graph_backup.py`, gzipped JSONL, embeddings excluded by default); hosted encrypted backups | `MENHIR_BACKUP_DIR`, default `<repo>/backups/` | Export: no retention | Delete the files |
| Snapshot staging (off by default) | Uploaded project-snapshot bytes | `<state dir>/snapshot-staging` | Until the staging cancel tool is used | Staging cancel tool |

Setting a retention variable to `0` disables pruning for that tier. Pruning runs as scheduled jobs
inside a running server.

Automatic deletion is a separate switch. Expired-memory (TTL) deletion, decay deletion and orphan
episode cleanup run only when `MENHIR_AUTO_DELETE_MODE=on`; the default is `off`, so nothing is
deleted on a timer until you turn it on. `on` has no LLM approval yet. In `propose` the would-be deletions are recorded as
`delete_proposal` rows in the sidecar (ids and numbers, no text) and nothing is deleted. Automatic
merging has its own `MENHIR_AUTO_MERGE_MODE` (default `propose`). Deleting on request, erasure,
namespace delete and unmerge do not depend on either switch.

## Removing data

- **`delete_memory(node_uuid)`** is a hard delete and needs the operator tier. REST equivalent:
  `DELETE /api/memory/{uuid}`. It removes the memory node, its Graphiti twin, admitted TurnEvidence
  with their projections, typed assertions and consolidation watermarks, and clears addressable
  sidecar content columns. It also removes the memory's check notes (the stored result of a
  stale-anchor verification, with its free-text notes), the read markers of the turns and episodes
  it erases, the merge rebind records that name its erased typed assertions, and an artifact's
  evidence note and reference when the erased id is the artifact's memory; evidence another memory
  also uses is kept. Read markers and merge rebind records hold ids only, no text. Writing a check
  note is refused once an erase covers the memory or its namespace: `erased` (REST 410) or, while
  the erase runs, `erase_in_progress` (REST 503). It reports `nothing_to_erase`,
  `graph_already_absent`, `residual_content_after_purge` (quarantined), and a note when some
  sidecar rows could not be addressed. The REST reply carries `deleted`, true only for a complete
  erasure, and the `reason` the erasure saga reported, so a caller can tell `graph_already_absent`
  from `nothing_to_erase`.
  When the saga recorded why an erasure was incomplete, the reply also lists those codes in
  `incomplete_reasons` (for example `foreign_target` when a client pinned to one namespace names
  captured evidence in another).
  An erase reply names the erase (`op_id`, or `Erase id:` in the tool's text), and Menhir keeps the
  final result of a finished erase with that record. Erases finished by older versions have no saved
  result. This applies to namespace erases too.
  `erase_status` (operator tier) reads that record back by `op_id`: its progress and its saved
  result, if any, or whether it is still unfinished, waiting on an operator, closed by an
  operator before it finished (some text may remain), never started, or unknown.
  A memory still PENDING or ENRICHING is kept as FAILED with its content removed. It
  accepts memory, entity, TurnEvidence and typed-assertion ids.
  Approving a structured suggestion (a candidate that states a value) stores copies of its words as
  evidence messages. Erasing the suggestion or any of those messages removes the suggestion and all
  of them, and the erased suggestion cannot be approved again. Erasing one claim by its own
  (typed-assertion) id removes only that claim: its source message and the suggestion stay, and the
  reply names the message to erase next.
  Entities and facts derived from the memory are handled by provenance (#423): one only the erased
  memory supports is deleted; one other memories also support keeps them, but its summary and fact
  text are blanked and it is flagged for re-derivation from the remaining sources. An entity that
  loses its other sources while the erase is running is deleted too. Every namespace
  has a "you" entity. Erasing a memory never deletes the anchored "you" entity: its text is
  scrubbed and it is rebuilt from the remaining sources, and it can be left with an empty summary.
  The separate inferred "you" entity can still be deleted, and passing the id of either one to
  `delete_memory` still deletes it. Content that conflict resolution absorbed
  from the memory is cut out of the surviving entity. If that entity was rewritten since
  (compressed, woken up with new context, or replaced by a longer duplicate), it goes back to its
  own full text without the absorbed part, and what was added after that text was saved is dropped;
  if no text is left that is known to be clean, its content is blanked. The same goes for an entity
  the text reached through another one: if A was merged into B and rewritten there, and B was then
  merged into C, erasing A also cuts B's part out of C. Some older or duplicate merges are still
  missed (#902, below). Views built from the memory stay as empty nodes: their text, values and subject names
  are removed from every version (current, superseded and retired), including text that came from
  other memories. A namespace erase and the turn-evidence purge on both engines do the same. After
  an erase finishes, history recorded afterwards for the "you" entity is saved. So is history for an
  entity or fact the erase kept because another memory also supports it; the items the erase deleted
  stay blocked. If the erased memory was already gone and the erase named no namespace, a kept fact's
  history also stays blocked, because nothing says which namespace the fact is in. A
  background pass at startup lifts any block an earlier erase left on a "you" entity,
  except on ids whose erase epoch is unknown.
- **`delete_namespace(namespace, max_nodes=200, force=False, dry_run=False)`** is hard and
  irreversible, operator tier. REST equivalent: `DELETE /api/namespace/{ns}`. It removes the
  namespace's memories, TurnEvidence, typed assertions, TODOs and WorkArtifacts, the check notes
  that carry the namespace, and the read markers and merge rebind records. It deletes both the
  anchored and the inferred "you" entity. It counts the check
  notes that carry the namespace in its preview, in `deleted` and against `max_nodes`; older notes
  written without a namespace are deleted with their memory but are not counted. It refuses
  `default`, the shared structure group and a name with spaces around it, and `max_nodes` is a
  blast-radius guard, not a backup. Use `dry_run=true` first; it lists the counts per label. Its
  `not_covered` also lists unattributed undo-merge history; a real erase is then not complete (see
  [One-time clear of unmatched history](#one-time-clear-of-unmatched-history)).
- **`list_namespace_memories(namespace="default", kind="memory")`** and
  **`delete_memories(node_uuids, dry_run=True)`** are how to remove data from `default`, which
  `delete_namespace` refuses. Both need the operator tier. The listing pages a namespace's memories,
  TurnEvidence or typed assertions by id. `delete_memories` takes up to 100 of those ids and erases
  each one exactly as `delete_memory` does. It previews by default, so pass `dry_run=false` to erase.
- **Soft tools change status and remove nothing:** `close_memory`, `close_todo`,
  `close_stale_todos`, `resolve_todo`, `supersede_todo`, `reopen_todo`, `unflag_memory`,
  `transition_artifact`, `supersede_artifact`, `revoke_client`. `resolve_conflict` marks the removed
  node GONE and absorbs its content into the survivor.
- **`menhir erasure-backfill [--apply] [--redact-unaddressable]`** redacts legacy telemetry rows
  that erasure could not address. Old MCP call log rows (`mcp_events`) with no memory id, namespace
  or session don't need it: the first start of this version clears their text once and keeps their
  times and outcomes. If that fails, erases report `erased_incomplete` until a later start
  finishes it, unless a waiver from `scripts/accept_erasure_residue.py` covers those rows. The
  script accepts only the columns you name with `--column table.column`; `--dry-run` lists them.
- **The MCP call log keeps a row for each erase call**, and for later calls that name an erased
  memory. For a call about one memory, such as `delete_memory`, the row holds the memory's id, the
  time and the outcome, but no text. For `delete_memories` and `delete_namespace` it holds no memory
  ids, only a preview of the request with the ids redacted; the namespace name stays. These rows are
  removed with the rest of the log after 30 days (`MENHIR_TELEMETRY_OBSERVABILITY_RETENTION_DAYS`).
- **`menhir erasure-blank-views [--apply] [--json]`** blanks the Views that erases done before this
  change retired but left with their text: the Views retired with reason
  `contributing_evidence_erased` or `contributing_namespace_erased`, plus every older version
  reachable from them by `SUPERSEDES` links that is not current. It also clears leftover subject
  names (`view_key`, `predicate`, `domain` and their `claimed_` copies; not on `scalar_state` or
  `scalar_history`) and old error text from View repair receipts, except the error on a claimed
  receipt or on a finished one that holds no name (a fixed text). It previews
  by default; `--apply` blanks permanently and cannot be undone. An older version not linked to an
  erased View cannot be found; that includes a version already replaced before the erase by a View
  that is still current. It prints counts per `view_kind`, the older-version count, the receipt
  count and, with `--json`, the View uuids, never a subject, name, key or text. The server also
  clears the repair receipts by itself at every normal start (not in candidate-readonly mode).

There is no `erase_memory` MCP tool and no data export command.

While an erase is running or stuck in a namespace, `memory://node/...` returns that namespace's
memories with no text and says why (`withheld`), and the `memory://scope/...` and
`memory://type/...` lists leave them out. This covers the whole namespace, even when only one
memory is being erased. Once the erase finishes, the erased memory is not found, or, if it was still
being processed when it was erased, is returned with no text and `withheld: erased`.

The same holds for other reads once an erase covers a memory or its namespace (an erase marker on
the memory, or an unfinished erase in the namespace):

- **Provenance.** `get_provenance` answers `withheld`, never "not found", and names no episodes,
  evidence or anchor paths. For a memory no erase covers, its episodes leave out the covered ones.
- **Processing status.** The row keeps its identity and state, with no name, content, summary or
  error text.
- **Conflict lists.** Group listings leave covered members out. A lookup by group id keeps a
  member held only by an unfinished erase, with its id and status, but no name or content.
- **Enrichment.** The queue listing leaves covered episodes out. The stale-enrichment read keeps
  the row but leaves out its name and error text.
- **Todo links.** A todo's inbound links leave covered memories out.
- **Views.** `GET /views`, recall, the timeline and the View report leave out a View that an erase
  covers, or that was built from a covered memory. This includes counters and their history.
- **Recall.** Text a recall read before the erase began, including its source memories, is checked
  again before it is returned.
- **Linked memories.** The memories linked to a code file leave covered ones out.
- **Todos and reminders.** Lists and searches leave covered ones out. `get_todo` keeps the id,
  status and dates, and says the text is withheld.
- **Artifacts.** Lists, questions and links leave covered ones out. `get_artifact` keeps the id,
  type, status and dates, and says the rest is withheld.
- **Candidates.** The review inbox leaves covered ones out. Approving one is refused as `erased` or
  `erase_in_progress`, and it stays a candidate.
- **Background work.** Conflict scans and reviews, consolidation, compression of old memories,
  embedding repair, the `retire` judge, fact extraction, merge checks and rewriting facts after an
  erase check for an erase before every request they send to the model or the embedder, including
  retries. They skip covered memories and can pick them up later. Text sent before the erase began
  can't be called back.

The operator's namespace listing (`list_namespace_memories`) stays visible.

### Writing the same thing again after an erase

An erase keeps a hash of each retry key it removes, so a late retry cannot bring the text back:

- **The same memory call, same `idempotency_key`** (`add_memory`, `add_memory_and_track`,
  `POST /api/memory`): refused as `erased` (REST 410). Do not retry it. A new key stores it as a new
  memory, and so does a call with no key.
- **The same captured turn** (`POST /api/turn-evidence`): refused as `erased`. Only a new
  `prompt_id` or `turn_key` stores it again. A turn sent with neither gets a key made from its text,
  so the same text in the same session, source and directory stays refused.
- **While an erase is running** in a namespace, new memories and turns there are refused as
  `erase_in_progress` (REST 503 with `Retry-After`). Try again later.
- **`ingest_document` and `ingest_project`** may store the same content again: running the ingest
  is a new decision. `ingest_project` skips an unchanged project, so pass `force=True`.
- **A namespace reset is not a privacy erase.** It records nothing, so the same data can be loaded
  again, including by a late retry. A reset does not lift the refusals of an earlier erase.
- **`add_todo` and `add_candidate`** refuse a write an erase forbids with `erased` or, while an
  erase is running, `erase_in_progress` (try again later).
- **`TEMPORAL` memories with `valid_at`** are on the same admission and refuse the same way.
- **Items erased by an older version** have no key record. Todos and reminders carry no retry key,
  so the same text sent after an erase is stored as new; a citation of something removed by a
  namespace erase is not recognised; and after an erase, startup reconciliation can register
  documents still on disk again.

## One-time clear of unmatched history

Once after an upgrade, a background job blanks the text of history rows about items that are gone
from the graph and whose namespace was never recorded. It covers `memory_revisions`,
`lifecycle_actions`, `pending_actions`, `failure_events`, `episode_task_events`,
`lifecycle_events`, `llm_usage_events` and closed delete rows of `graph_operations`. It is
irreversible.

The first start after the upgrade only records the time. The text is cleared by the first start at
least a day later, so a server that is never restarted does not clear anything.

It keeps:
- rows about items still in the graph (nodes, relationships, reserved or resolved episodes);
- rows about items with a recorded namespace (`departed_subjects` or `erasure_subjects`), and
  items named by a journal row that has not finished;
- rows naming several items, unless every one of them is unmatched;
- undo-merge and undo-split data (`merge_audit` snapshots and merge or split journal rows), and
  rows about items that such data could bring back;
- rows older than the graph's oldest item;
- rows from the hour before that first start or later.

If there is no older row, as on a new install, the job is finished at once. Otherwise it clears
nothing and tries again at the next start if:
- the graph is empty, unreadable or younger than that cutoff, or changed during the run;
- the graph holds no item that the older history names, so it may be the wrong graph;
- the `departed_subjects` backfill has not finished.

The history file does not record which graph it belongs to. Each normal start records the graph it
uses, and if two graphs are recorded before the job finishes, the job never clears anything. Some
mix-ups cannot be detected:
- a second graph that was only used before the upgrade;
- a second graph that was only served in benchmark or candidate-readonly mode, or whose identity
  could not be read;
- an older copy of the same graph restored beside newer history.

In these cases, history about items missing from the current graph can be cleared. Give each graph
its own history file to avoid this.

The `delete_namespace` reply adds `undo-merge history that no longer names its namespace` to
`not_covered` when an unattributed undo-merge row is kept, or `undo-merge history could not be
checked` when the check cannot finish. This applies to `dry_run` and a real erase; a real erase's
`complete` is then false. Nothing else about the reply changes.

## What deletion does not remove yet

- **Derived items with unknown provenance.** When an entity's facts have no recorded source
  episodes (older data), the erase cannot tell whether the erased memory wrote them, so it leaves
  them and replies `erased_incomplete` with the reason `unknown_provenance`.
- **An entity held by another unfinished operation.** If another unfinished operation holds an
  entity the erase would delete and is still in progress, the erase stops before deleting
  anything and can be retried. If that operation is waiting for operator review, the entity is
  left and the erase replies `erased_incomplete` with the reason `entity_held_by_other_operation`.
- **Re-derived text.** A shared entity or fact is blanked at erase time and re-derived from its
  other sources. Nothing yet verifies that a model-written paraphrase of the erased memory does not
  survive in another memory's derived text.
- **Merged text with no link.** Three cases can leave an erased memory's text in another one
  (#902). Conflict resolution merged A into B and B into C before Menhir recorded such chains,
  and B or C was rewritten since. Or B took in A's text and was then merged into C as a duplicate,
  and that text was rewritten before or after the duplicate merge. Or the erase ran before this fix: it removed the link to the
  compressed or woken-up memory, whose text can still repeat the erased text. Erase the other memory as well to
  remove it.
- **Merge history removed by an earlier erase.** An erase reads a shared entity's merge history
  before removing it, so entities merged away from the erased memory are purged too (#904). When an
  earlier erase already removed that history, a later erase can no longer find older text of
  entities that were merged into it from another memory.
- **Some extra processed copies.** A memory processed more than once can have extra processed
  copies that nothing links to it. A cleanup that runs every ten minutes finds and erases them once
  the erase is about an hour old, if the copy's name ends with the erased memory's id (#883). It
  keeps a copy that is in another namespace or that has the same name as a live memory. It does not
  find copies whose name was changed, copies of captured messages, copies left by a namespace
  erase, or copies of memories erased by a release that kept no erase record.
- **A typed assertion's source turn.** Erasing a typed assertion erases every version of it and
  marks the turn it was read from, so Menhir never reads claims from that turn again. The turn and
  its other claims stay, and its text is still stored until the turn itself is erased. Erasing an
  entity does the same for the turn behind every claim it deletes. The delete reply names the
  marked turns (at most 10 ids); `erase_status` and the REST delete response list all of them as
  `reread_blocked_sources`. Claims erased before this change are not covered: they can still be
  read again (#903).
- Views are not fully rebuilt. Views built from an erased memory stay as empty nodes: their text,
  values and subject names are removed from every version (current, superseded and retired),
  including text that came from other memories. A current-value or value-history View
  (`scalar_state`, `scalar_history`) is rebuilt from what is left when consolidation runs with
  scalar state enabled; timelines, counters and admission records are not rebuilt. Views retired
  by erases done before this change are cleaned by `menhir erasure-blank-views` (above). One case is
  missed: after two entities are merged, a counter of the merged-away entity that lists the erased
  memory only as an uncertain occurrence keeps its text.
- `delete_namespace` never removes the `default` namespace (#476,
  https://github.com/Archolith/menhir/issues/476). Its data shares a graph group with the
  code-structure graph, so it is removed by id instead (`list_namespace_memories`, then
  `delete_memories`). `default`'s TODOs and WorkArtifacts stay, because no tool deletes a single
  TODO or WorkArtifact. Memories saved with evidence attached (artifact memories) belong to no
  named namespace, so they and their evidence are also removed by id.
- `graph_operations` journal snapshots: erasure purges the ones that name an erased item (#475).
  Snapshots of completed deletes and TTL deletes are cleared after the diagnostic retention window.
  Merge snapshots are kept until the merged item is erased, because unmerge needs them. Journal
  rows themselves are kept; after these purges they hold ids and request metadata, not memory text.
- **A single-memory erase keeps saved search queries and legacy recall notes.** A saved search query
  (`recall_query_log.query`) is keyed by the namespace the recall ran in and its session, not by
  the memory, so only erasing that namespace (`delete_namespace`) scrubs the query text; its ids,
  scores and hash stay. While any saved query text exists, erasing a memory therefore replies
  `erased_incomplete` with the reason `saved_queries_unchecked`. If that is the only reason, the
  erase has finished: nothing is blocked or retried, and repeating it changes nothing. Saved
  queries from any namespace count, and turning the log off does not remove those already saved.
  The query log is off by default. The legacy `recall_receipts` table (old recall ratings) is no
  longer written. Its `reason` text is keyed by session only and carries no namespace, so no erase
  reaches it. The store clears any reason value as it is written, and its upgrade cleared older
  ones.
- **A namespace erase also purges the history of items that already left that namespace.** Items
  that were deleted, merged away, expired or rebuilt before the erase are found through
  `departed_subjects` (below), and their sidecar history is purged: revision, lifecycle and
  failure rows, and finished journal snapshots (#895). An item the graph still holds elsewhere
  keeps its history. If the departed list or the graph liveness check cannot be read, the erase
  deletes nothing before it starts, or stops before the graph delete and is retried. A dry run
  counts these items and writes nothing for them. Old history that nothing can match to a
  namespace is left by a namespace erase, because only the uuid is stored; the
  [one-time clear](#one-time-clear-of-unmatched-history) blanks the text of such rows about items
  that are gone and not recorded anywhere. A snapshot of another delete or merge
  that is still unfinished during the erase is not cleared by it; a later erase of the same
  namespace clears it.
- **A single-memory erase also clears failure text in its namespace.** When Menhir fails to process
  a message, the failure record keeps the error, a preview of the model's reply and a traceback.
  The model may have been shown earlier messages, so that text can quote a memory erased later.
  Erasing a memory therefore clears the text of every `failure_events` row in its namespace, and a
  message that was being processed during the erase stores its failure without text (#895). Each row
  keeps its time, message id, stage, classification and error type, so older failures in that
  namespace are harder to troubleshoot. Model-call and lifecycle events store only an error code or
  type. Rows written before this change have no namespace, and older events repeated the text: their
  text is cleared too, unless the message is known to live in another namespace. If the memory had
  already left the graph, this happens only when `departed_subjects` names its namespace.
  The failed message's own last error in the graph (`processing_error`) is reduced in the same way:
  only the fixed words that decide whether the message is retried are kept, so its retry does not
  change. The queue health report groups failures by their error text, so after an erase it can
  name "error text cleared" as the top cause and its counts can change. Two limits. Erases that
  finished before this version are not repeated: failure text they left stays until the next
  memory erase in that namespace. An older Menhir version running beside this one still stores
  failures with their full text and without a namespace, and only the next erase clears them.
- **Which namespace a removed item belonged to.** When a memory, episode, candidate or todo
  leaves the graph other than by an explicit erase, menhir keeps that item's id, its namespace
  name, a kind label and a timestamp in the SQLite sidecar (`departed_subjects`). Only ids and
  namespace names are kept, never memory text. These rows are never pruned, and they stay after
  that namespace is erased. The table is also filled from older journal and merge-audit rows:
  once when the journal is first opened, and again at every namespace erase.
- A check note names the memory it was written about. When that memory was merged into another
  memory, the note still names the merged-away memory, so deleting the surviving memory leaves
  the note.
- `merge_audit`, `llm_usage_events`, the registries, `erasure_subjects` and
  `departed_subjects` are never pruned.
  Erased ids stay in `erasure_subjects` permanently.
- **Saved lab runs.** Older versions could save Recall Lab and Extraction Lab runs. The first start
  of this version deletes them; if that fails, Menhir logs a warning, starts
  anyway and tries again at the next start. If an older version still runs against the same sidecar
  after that, a run it saves stays until its namespace is erased or the diagnostic retention window
  ends. Erasing one memory does not remove it.
- **A search running during a namespace erase.** With the query log on, a search that started
  before the erase can save its query just after the erase cleared the log. That text stays until
  the namespace is erased again or the 90 days are over.
- **An erase can end the undo of a merge.** Undo data that names an erased item, or a shared
  entity or fact whose text the erase had to hide, is cleared. Undoing that merge is then refused
  with `snapshot_erased`, also when the other merged item was not erased.
- **A dry run can count too little.** Some derived items are found only while the real erase
  runs, so it can clear more sidecar rows than its preview showed.
- Log files may contain memory text and are never rewritten.
- Backups are not touched by erasure.
- No tool deletes a single fact edge, a TODO, or a WorkArtifact.
- **Deleted text can stay in the graph database's files.** After an erase no query returns the
  text, but Neo4j does not overwrite the old bytes: they were still in its store files,
  transaction logs and full-text index in a test on Neo4j 5.26 Community (not re-checked on 2026.11). Someone who can read the
  raw files could recover them. FalkorDB has not been checked (#1706).

The sidecar is compacted hourly (`VACUUM`, then a WAL checkpoint), so content that a purge blanked
does not survive in free pages after the next compaction.

Deleting the sidecar file is not a supported way to erase data: it holds the only unmerge copy, the
erasure journal and the erased-id suppression record.

## Things that leave your machine

- The memory body, its diff, and captured turns are sent to the LLM and embedder you configure
  (`LOCAL_LLM_BASE_URL` for a local model, otherwise OpenAI). That provider's policy applies.
- Graphiti's PostHog telemetry is off by default.
- Recall rerank model download: unless `MENHIR_RECALL_RERANK_MODEL_DIR` is set or
  `MENHIR_RECALL_RERANK_AUTO_DOWNLOAD=false`, a long-running server downloads about 92 MB from
  Hugging Face (`HF_ENDPOINT`, default huggingface.co) the first time it starts, then reuses the
  cached copy (`MENHIR_RECALL_RERANK_CACHE_DIR`, else `HF_HOME`; the container image keeps it in
  the `/srv/menhir/cache/huggingface` volume). No memory, query or token is sent. The request says
  `menhir-recall-rerank` as its User-Agent. huggingface_hub may also fetch its agent registry from
  the same host about once a day; `HF_HUB_DISABLE_TELEMETRY=1` stops that, and the image sets it.
  Whatever the endpoint serves must match the pinned digests or it is not loaded. Hooks never
  download. ONNX Runtime's telemetry events are turned off when the model loads.

## Local vs hosted

- **Local stdio:** the MCP server binds the operator tier, so `delete_memory` and `delete_namespace`
  are available. It needs a running `menhir serve` and `MENHIR_BACKEND_URL`.
- **Hosted:** operators are denied `delete_namespace`, `mint_client` and `revoke_client`. Agent
  clients cannot call `delete_memory`.
- SESSION scope is a relevance scope, not access control. Recall ranks the caller's own session's
  SESSION memories and leaves out other sessions', but the context loaders, recall history and
  timeline, and the `memory://` resources return SESSION memories from any session in the
  namespace. To keep one client's memories from another, put them in separate namespaces
  (`MENHIR_CLIENT_NAMESPACES`).
- Hosted backups live in the private deploy repo and are outside this page. Retention of the
  encrypted backup archives is unknown from this repository.

## Privacy settings

- `MENHIR_SECRET_POLICY` defaults to `redact`: recognised credentials in memory text are replaced with
  `[REDACTED:<kind>]` on write and on recall. `refuse` rejects such writes; `off` stores and returns
  text as given. See [security posture](security-posture.md).
- `MENHIR_PRIVACY_REDACT` defaults to off. When on, it masks memory contents in the console
  dashboard's log tail and changes what the recall query log stores (next item).
- `MENHIR_TELEMETRY_RECORD_RECALL_QUERIES` defaults to off. When on, each recall (MCP recall tools and
  `POST /api/recall`) adds a `recall_query_log` row to the sidecar with the query text (credentials
  redacted under `MENHIR_SECRET_POLICY`), a SHA-256 of the query, and the ordered result ids and
  scores. Rows are kept for 90 days. With `MENHIR_PRIVACY_REDACT=true` the query
  text is not stored; only the hash, ids and scores are. Each row records the namespace the recall ran
  in, or `default` when none was given. Erasing that namespace scrubs the query text; the ids, scores
  and hash stay.
- Logs and the recall audit trail never hold query text. They show a reference,
  `sha256:<12 hex> len=<n>`, which is the start of `recall_query_log.query_sha256`. Errors that could
  echo the query keep their type and stack, and their message is withheld.
- The two optional audit logs (consolidation audit and recall audit, phases `consolidation_audit`
  and `recall_audit` in `lifecycle_events`) no longer store memory values or text from memories: no
  values, attribute names, scopes, units, source-derived times, vote labels, view keys or exception
  messages. They keep ids (assertion ids, View uuids), counts, outcomes, fixed reason codes and
  exception class names. They also keep the namespace and a hashed query reference.
  Entries written outside a consolidation pass or a tracked recall show most ids, the namespace
  and the reason as `[redacted]`.
- So the logs no longer show which value was accepted or rejected. On the first open with this
  version, details already saved in both logs are cleared once, and Menhir cannot show them again.
  Their bytes normally leave the database file straight away. If another process is reading the file
  at that moment, they stay until a later SQLite checkpoint. Copies in backups made earlier are not
  touched.
- To stop prompt capture, set `MENHIR_TURN_EVIDENCE_ENABLED=0` or remove the hooks.

## Source references

Paths are under `src/menhir/` unless they start with `scripts/` or `deploy/`, or are
`docker-compose.yml` at the repository root.

- Locations: `infrastructure/paths.py`, `env_file.py`, `infrastructure/logging_config.py`,
  `config/settings_model.py`, `docker-compose.yml`
- Memories and lifecycle: `infrastructure/episode_lifecycle*.py`, `infrastructure/memory_queries*.py`,
  `services/ingest_limits.py`, `services/lifecycle_decay.py`, `services/lifecycle_consolidation.py`
- Erasure: `services/erasure_coordinator.py`, `core/backend_runtime_data_ops*.py`,
  `infrastructure/telemetry/erasure_purge.py`, `infrastructure/telemetry/erasure_inventory.py`,
  `mcp/tools/ingest/delete_memory.py`, `mcp/tools/ops/delete_namespace.py`, `cli/__init__.py`
- TurnEvidence and hooks: `infrastructure/turn_evidence_repository.py`,
  `scripts/hooks/menhir_turn_evidence_common.py`, `scripts/hooks/menhir_file_event.py`
- TODOs, WorkArtifacts, candidates, structure: `infrastructure/todo_repository.py`,
  `infrastructure/work_artifact_repository.py`, `infrastructure/candidate_repository.py`,
  `infrastructure/structure_queries.py`
- Telemetry sidecar and retention: `infrastructure/telemetry/store.py`,
  `infrastructure/telemetry/lifecycle_store_stats.py`, `services/scheduler_tasks*.py`,
  `services/maintenance_scheduler*.py`, `infrastructure/graph_operations_prepare.py`
- OAuth: `api/client_token_store.py`, `api/oauth_refresh_store.py`, `api/auth_code_store.py`
- Access tiers and tool profiles: `tiers.py`, `access_contract.py`, `mcp/tool_profiles.py`,
  `api/client_policy.py`
- Backups: `deploy/menhir-backup-local.sh`, `scripts/export_graph_backup.py`, `deploy/README.md`
- Privacy: `config/feature_flags.py`, `privacy.py`
