# Changelog

Older entries: [`CHANGELOG-archive.md`](CHANGELOG-archive.md).

The legacy `user` extraction prompt work in the archive is marked "Superseded by `automatic-memory-v1` on 2026-09-06". `tests/test_canonical_self_contract_docs.py` checks for that phrase in this file.

## 2026-12-24 - the unused `ErasureVeto` is deleted (#1165)

- `services/erasure_veto.py` had no production caller. The archive, revision-fold and merge-audit readers call `suppressed_node_uuids` in `infrastructure/erasure_subjects.py`; graph reads check the erase fence and markers.
- Still open on #1165: the explorer's recent-events reader, the Recall Lab and Extraction Lab run readers, `fetch_recent_failures` and `fetch_recent_lifecycle_events` return stored text without a suppression check.

## 2026-12-24 - people named in one memory get merge suggestions

- With `MENHIR_IDENTITY_MATCH` on, people first named in the same memory (two spellings of one name, say) are now compared with each other, and a merge suggestion (`p`) is recorded on the later one.
- `same_memory_match` in `domain/identity_match.py` requires a similar name: a shared role or an overlapping summary alone never counts as one person, and numbered labels ("Student 1" / "Student 2") are not paired. It only adds suggestions, changing no resolution, score or band, and does nothing while `MENHIR_IDENTITY_MATCH` is off (default).

## 2026-12-24 - SpannerCG comparison and a code graph accuracy record (#1487)

- `docs/research/prior-art/spannercg-comparison.md` compares Google's SpannerCG and its upstream CodeGraph with Menhir's code graph, ranks improvements and advises against adopting either scanner now.
- `.agent/reference/menhir-code-graph-accuracy-record.md` records measured call links, test selection and blast-radius size on Menhir's own repository.
- The prior-art index, landscape matrix, research index, reference index and file index point to both.

## 2026-12-24 - the subject export refuses during an erase (#884)

- `export_subject_data` reads the erasure fences before the suppression record and again before the manifest. An active in-scope fence, a moved epoch or a failed fence read raises `ExportRefused`. The bundle is built in a staging folder and moved in when complete, so a refusal leaves the output folder as it was. A blank namespace filter means `default`. Nothing in the product calls this service yet.
- Explorer node and graph reads for both engines live in `infrastructure/explorer_reads.py`.

## 2026-12-23 - `execute_copy_fenced` is the write admission (ADR 0028 decision 1)

- It takes `read_epoch: int | NEW_TEXT`; anything else is a `TypeError` before any lock. `read_epoch: int | None` is gone from the derived writers; candidate approval with no stored epoch returns `not_written`.
- Sources are refused by a marker or `rederive_pending`; `anchor_uuids` by a marker only; `retry_keys` by an `ErasedRetryKey`. Only the re-derive job passes `repairs_flagged=True`.
- New reasons: `retry_key_erased` (permanent) and `source_rederive_pending` (neither permanent nor transient).
- No product writer passes `NEW_TEXT` or `retry_keys` yet.

## 2026-12-22 - An erase records retry keys before it deletes (ADR 0028 decision 2)

- Each turn `turn_key` and episode `ingest_key` an erase removes becomes one `ErasedRetryKey` node (`record_key`, `key_type`, `namespace_key`, `op_id`), written before the first graph delete. Nothing reads them yet.
- `record_key` comes from `domain/erased_keys.erased_record_key`; the write admission must use the same function.
- If recording fails, nothing is deleted, the fence stays closed and the row stays PREPARED. A reset records nothing.
- A namespace erase records in keyset batches of 1000, each a checked write; a held replay checks each batch against its member list.
- Subject exports and replay snapshots leave the label out on both engines.
- The two new indexes are required phase-one indexes on both engines, so an existing install creates them at its next start (which re-runs the idempotent phase-one bootstrap once).
- Gap until the write admission: the first attempt of a namespace erase has no member list, so a turn or episode written between the recording and the delete is deleted without a record.

## 2026-12-22 - A replayed erase runs under its own attempt id (ADR 0028 decision 6)

- On a real fence a replay seals (or takes over) the fence under a new attempt id and passes the attempt to every graph write; a replaced replay releases nothing and writes nothing to the journal.
- A namespace replay without a graph-step record deletes only what the stored member list names. Anything else, or a damaged list, moves the row to `NEEDS_REVIEW` with the fence closed and no sidecar purge. A row from an older version has an empty list.
- Only `complete-erasure --include-newer` lists current members again and deletes without the list.
- Member hashes are not counted as subjects, and the dry run counts a member known only by its hash as recorded.
- A replay of a memory erase whose graph step is recorded takes only the fences that still list the op: it never closes an open one, and with none listed it does not repeat the delete.
- A replay writes its seal and repair discoveries only while it owns the row. If the row was taken, the dispatcher reports the lost claim (`LIVE_OWNER`), which does not block startup.
- A subject read that fails because SQLite is busy or locked fails the replay instead of quarantining the row.

## 2026-12-22 - The first attempt of an erase runs under an attempt id (ADR 0028 decision 6)

- `ErasureCoordinator` seals with a fresh attempt id, passes the attempt to every graph write and releases only that entry. A replaced attempt releases nothing and writes nothing to the journal.
- The fence is released only after the graph step is recorded, for first attempts and replays. A seal, floor or delete failure on a first attempt now leaves the fence closed until a retry or an operator opens it.
- A namespace erase stores its member list (`GRAPH_MEMBER` subjects) with PREPARE and adds what appeared before the seal ahead of the first delete. Retries enforce the list (see the attempt-replay fragment).
- Replays run under an attempt id too (see the attempt-replay fragment).
- A revocation seen at the release stops the erase before the purge. The purge transaction first proves the row is still this attempt's. A receipt checkpoint that fails before the release records the exception type on an owned row.

## 2026-12-22 - A failed erase attempt marks itself ended (ADR 0028 decision 6)

- After a failed first attempt, and after a FAILED dispatcher replay of an erase, the row gets the ended mark, written once the heartbeat has stopped and after the last graph call. No mark for lost ownership, a stale transition or a `BaseException`. A lost fence entry (`ErasureAttemptLostError`) counts as an ordinary failure while the row is still PREPARED under the token, and gets no mark if the row moved or cannot be read; `replay_prepared_row` itself and the operator finish write none.
- A marked owner token cannot renew its lease again. Every retry claims the row with a new token first.
- A mark that cannot be written is kept in the process and written by `flush_pending_ended_marks(journal)`. The scheduled retry job `erasure_retry` flushes first on every run.
- The caller text `Menhir retries it automatically.` relies on that job (see the retry-job entry of the same date).
- `ErasureCoordinator` errors now reach backend callers as `ErasureUnfinishedError` (HTTP 500, code `erasure_unfinished`), and `BackendClient` raises the same type from that reply.

## 2026-12-22 - Harden the erase retry journal and the stored graph-step record

- `claim_abandoned_operation` and `reopen_quarantined_erasure` raise `GraphOperationError` for an `EXPLICIT_ERASURE` row when the new token is the current owner, the token that quarantined the row (reopen) or already has a `graph_operation_claims` row (shared helper with `claim_ended_erasure`), after the existing return-False checks and with nothing written.
- `renew_owner_heartbeat` returns False for a token that marked its attempt ended, so a running heartbeat latches `lost` and `owned_mutation` refuses the token at entry (it renews once first).
- A retry claim, an erase takeover or a reopen records the outgoing (or quarantining) owner as a `recorded_owner` claim (`INSERT OR IGNORE`), so an owner from before `graph_operation_claims` counts as held.
- An unreadable `erasure_retry_count` counts as 0 and the mark stores the Python value; a retry time more than 7200 s ahead of now counts as due (now is read after the write lock is held); a retry column that is not valid UTF-8 reads as NULL; a takeover of an unmarked erase raises the count by one (a crashed attempt), a marked one is not counted twice. The mark's UPDATE also refuses a second write by the same owner.
- A graph-step record that is not valid UTF-8 reads as damaged (`UNDECODABLE_RECORD_TEXT`, no bytes) instead of raising in `get`, `iter_by_state`, `list_by_state` and `list_by_batch`, the record write and the commit check. Another column with bad bytes still raises, naming the column only.
- `capture_namespace_bounds` writes 0 for a missing rule-"id" table; `namespace_bounds_missing_tables` and the reason `bounds_incomplete` (reported, not stored) make a namespace erase incomplete when its record omits an existing table, also when a replay finds everything already purged. A memory erase has no bounded matches and never gets the reason.
- Docs: `.agent/data_models.md` (column text, `recorded_owner`). Tests: `tests/test_claim_ended_erasure.py`, `tests/test_graph_step_record_utf8.py`, `tests/test_erasure_bounds_incomplete.py`. No caller uses the new journal methods yet.

## 2026-12-22 - Close gaps in the namespace erase member list (follow-up to the ADR 0028 decision 6 member list)

- `identity_cypher` (`src/menhir/infrastructure/namespace_erase_members.py`): a blank key (empty or only whitespace) counts as missing, for `uuid` and every keyed label's key, so a node with only a blank key is unidentified and a checked delete refuses it. A blank first property falls through to the second (blank `turn_id` -> `turn_key`). One helper renders "text or null"; the identity keeps the raw, untrimmed text. `CountingFlagState.namespace_key` and the watermarks keep their own rules.
- A location's owner is the smallest non-blank owner key (`reduce` over the owners), not the first of an unordered list, so the identity no longer depends on the order the owners were created in. Both places that used the owner now render it from one function.
- `list_namespace_members` uses the namespace as passed (stripped) and no longer falls back to `group_id` itself; the backends resolve it as the deletes do, so listing and delete send the same parameters.
- Falkor turn purge with a member list: `_delete_selected` returns how many nodes it deleted, and the purge reports that count of `TurnEvidence` instead of the number it selected. Without a member list nothing changes.
- Internal only; nothing calls the member list yet.

## 2026-12-22 - List the nodes a namespace erase removes and refuse a retry that would remove others (ADR 0028 decision 6)

- New `src/menhir/infrastructure/namespace_erase_members.py`: one identity table and one Cypher builder for both engines, and `NamespaceMembers` (uuids, hashed graph members, count of unidentified nodes). `namespace_erase_member_listing.py` builds the list from the deletes' own selections. Graph members are stored as `<label>|<sha256>`; no raw key, path or namespace text is kept, logged or put in an exception.
- `capture_namespace_members(group_id, *, namespace=None)` on both backends and the adapter, next to `capture_namespace_uuids`.
- `ErasureAttempt.members` (default `None`, today's path). With a list, the namespace delete and both turn-evidence purges select the nodes they would delete, refuse (`ErasureUnlistedMembersError`, counts only) any node that is unlisted or has no identity, and run the delete behind a gate that re-compares the exact doomed set inside the statement. A changed set restarts the check up to three times, then `ErasureMembersChangedError`. The Falkor turn purge deletes only the nodes it selected and checked.
- With an attempt, the repair rows of these deletes carry `operation_id = "<op_id>:<uuid>"`; repairs of that operation count as listed. Without an attempt, query text and parameters are unchanged.
- New subject type `GRAPH_MEMBER` (born purged) in `erasure_subjects.py`; it is not a closure subject type.
- Internal only; nothing calls the new check yet.

## 2026-12-22 - Erase failures are recorded by exception type only

- The erasure coordinator logs, returns and stores the exception type for an erase, not its text (ADR 0028 decision 6): the PREPARE failure, the purge failure, and the WAL checkpoint, census, observation drop, fence release and orphan release logs. The reconcile dispatcher does the same for `EXPLICIT_ERASURE` rows; other kinds keep their text. The exception still propagates unchanged.
- The twin erase compensation logs and returns the exception type only.
- `reopen_quarantined_erasure` refuses undecodable `request_json`, `owner_token` or `resolved_by_token` without quoting it.
- Still open:
  - Outer layers can still log or return an erase's exception text: the `delete_memories` error row, the MCP tool tracker log, the HTTP handler's traceback and the writer heartbeat log.
  - A replay can report complete when the first attempt failed after the delete but before its record.
  - An erase that deleted only derived facts reports `nothing_to_erase` and hides failed checks.

## 2026-12-22 - Runbook: finishing an unfinished erase (ADR 0028)

- `.agent/workflows/operations_runbook.md`: tenancy-refused erase is `FAILED`; `newer_members`; the graph-reset exception to the recorded boundary; a closed fence stays closed after a failed `--apply`; the `clear-review` warning; "deletes everything" limited to namespace erases.

## 2026-12-22 - No merge rebind row while a namespace erase holds the fence (ADR 0028 decision 6)

- Property P for the merge rebind: `TypedAssertionRepository.rebind_assertions` (shared by Neo4j and FalkorDB) creates no `AssertionRebind` node and moves no assertion while ANY namespace it would touch has a non-empty `EvidenceNamespaceFence.erasing_ops`. A retried namespace erase must never find a rebind node its first attempt did not list, or it refuses for good; so a rebind that would run under a closed fence refuses instead of moving anything.
- One statement, following `claim_due_scalar_activations`: collect the candidate fence keys, lock them in SORTED order with `fence_lock_cypher`, MATCH the assertions AGAIN after the locks, and MERGE the journal rows and move only when no locked fence is closed and no matched assertion has an unlocked key. A check before the lock proves nothing. No list is used as a grouping key.
- All-or-nothing across namespaces (`namespace=None`): if any locked fence is closed, NOTHING changes in any namespace, and an assertion whose namespace key was not locked/open is treated as refused too. A statement row always reports `refused_keys`; a refusal raises the new text-free `AssertionRebindFenced` (message names no ids and no content). No assertion to move => the statement locks nothing (no `NamespaceFence` node is created) and returns no row => the unchanged `{"rebound": 0, "source_keys": []}`.
- `handle_merge` now calls `rebind_assertions` BEFORE the two retire loops, so a refusal retires no View either; the retire calls (`list_scalar_state_views`/`list_scalar_history_views`/`retire_*`) key on the VIEW's own `view_subject_uuid`, never on an assertion `subject_uuid`, so they still find the absorbed Views after the rebind. On refusal the exception propagates and NO `ScalarReconcile` receipt is written.
- `_replay_merge_chain` catches `AssertionRebindFenced` BEFORE the generic handler: one `logger.warning` line (op_id, ns; no traceback, no `exc_info`), the op still goes to `errored`, and its downstream is not traversed; the next pass completes it once the fence opens.
- A rebind that moves anything sets the op's completed `ScalarReconcile` receipt back to `pending` in the same statement. Before, a downstream merge replayed after its receipt was written and then failing to retire or rebuild was skipped by every later pass: the survivor's View stayed out of date, and the deleted entity could keep a current View. An unscoped move (`namespace=None`) reopens the op's receipts for every namespace. Merges that were already stuck this way before the upgrade have nothing left to move and are not repaired.
- Limits: only each assertion's own namespace is locked; a null-namespace assertion waits for any closed namespace on the same entity; a refused op is retried while it has a live row to move, or a binding-pending one and no old receipt; superseded rows alone are never retried and stay on the deleted entity.
- `restore_rebound_assertions` creates no `AssertionRebind` row and is unchanged.

## 2026-12-22 - No new repair rows while a namespace erase holds the fence (ADR 0028 decision 6)

- Property P: no `ScalarProjectionRepair` or `ViewProjectionRepair` row is created in a namespace whose `EvidenceNamespaceFence.erasing_ops` is non-empty, except by the erase itself (its `<op_id>:` operation-id exemption is unchanged). Two writers could still do it, which left a row off the retry's recorded list and made every retry refuse.
- `TypedAssertionRepository.claim_due_scalar_activations` (shared by Neo4j and FalkorDB) stays one statement: pick due assertions (closed namespaces dropped before `LIMIT`, only so they do not use up the limit), lock every chosen fence in key order with `fence_lock_cypher`, keep the keys whose locked fence is idle, then MATCH the assertions again by id with every due condition re-checked and restricted to those keys, then SET and MERGE as before. Skipped assertions stay `activation_pending` and are claimed after the fence opens. `$as_of` is the lock nonce (nothing reads `lock_nonce`); parameters are unchanged.
- `produce_scalar_rebuild_receipts` (Neo4j batch of up to 500, FalkorDB per target) locks the fence of every target namespace (sorted) and creates nothing if any is closed, in the same statement as the MERGE. It always returns a row with `closed`; a missing key counts as open. A closed batch raises the new text-free `ScalarReceiptsFenced`; the service turns it into `ApplyRefused`, the run stays resumable (`receipts_produced` not set, lease released), and a re-run is idempotent. A resume without `receipts_produced` lists the targets again and refuses when an approved one is gone, so it does not recreate rows for subjects an erase removed; a resume with `receipts_produced` creates none.
- FalkorDB turn purge `_delete_selected`: fewer distinct nodes deleted than distinct ids passed in raises `ErasureMembersChangedError` (only when a member list is in force).
- Docstrings: `namespace_erase_members` names `_KEYED_LABELS`; `blank_text_cypher` states the engine difference.
- Both statements take a fence lock, so they must run off the event loop; both do (scheduler `asyncio.to_thread`, sync CLI).

## 2026-12-22 - A re-sent namespace erase continues the unfinished one (ADR 0028 decision 6)

- A target-key conflict at PREPARE raises `UnresolvedOperationError(op_id, state)`; its text is unchanged. `erase_namespace` (not dry runs, not `erase_memory`) hands it to `services/erasure_resend.py`.
- The row is claimed only when its owner marked the attempt ended (`claim_ended_erasure(ignore_delay=True)`, which skips just the due time) or is ABANDONED (`claim_abandoned_operation(check_writes_allowed=True)`). `claim_ended_erasure` now always refuses while recovery holds the gate.
- A failed re-send marks the row with `count_failure=False`, so the retry count does not rise.
- Each re-send calls `flush_pending_ended_marks` first. A re-send retries an unfinished namespace erase at once, beside the scheduled retry job and live startup replay.
- `replay_prepared_row(report=...)` returns the full erase result to the re-send; its diagnostics are unchanged.
- `delete_namespace` raises `EraseRefusedError(reason, op_id)` for `prepare_failed` and the re-send refusals, so neither reset path reaches the turn purge. REST maps it to 409 `erase_refused` and `BackendClient` restores the type. `erase_namespace` still returns the same dicts.
- A memory erase stores `namespace_keys`. PREPARE and both claims refuse it while a namespace erase without a valid graph-step record covers a key (`graph_operations_namespace_block.py`); namespace PREPARE never looks at memory rows, so the wait is one-way. The startup dispatcher reports such a row as `WAITING`, which does not fail the startup pass or saga admission; a fence the memory erase already sealed stays closed until its replay.
- `delete_memory` raises for `namespace_erase_unfinished` instead of returning `False`. `erase_memory` clears a late twin's compensation flag only when the follow-up succeeded.
- The residue count skips `last_error` of a PREPARED erase row when it is a bare exception type name. Before, a failed memory erase sent every later namespace erase covering its node to `NEEDS_REVIEW`.

## 2026-12-22 - A scheduled job retries unfinished erasures (ADR 0028 decision 6)

- New scheduler job `erasure_retry` (60 s; `services/erasure_retry.py`, run off the event loop). It runs in every `MENHIR_SAGA_RECONCILE_STARTUP_MODE` under the scheduler lease.
- It replays only a `PREPARED` `EXPLICIT_ERASURE` row that the run claimed with a new token: `claim_ended_erasure` for an attempt marked ended, `claim_abandoned_operation(check_writes_allowed=True)` for an owner proven gone. Namespace rows run first.
- After each claimed attempt the ended mark is written, however it ended. At 8 counted failures the next run moves the row to `NEEDS_REVIEW` without a replay or a wait and logs one warning; the fence stays closed.
- The job result, the logs and `last_error` carry op ids and exception type names only. No row's exception fails the job; a failure to list rows does.
- The replay is not inside the scheduler's `revocation_scope`: the row's claim protects it, as for an API erase. A lost scheduler lease or a stop only keeps the next row from starting, as does the 60 s budget per run.
- `claim_route(row)` (`erasure_ended_mark.py`) is shared by the job and the re-send; `_readable_retry_count` is now `readable_retry_count`.

## 2026-12-22 - Journal support for retrying an ended erase (ADR 0028 decision 6)

- `graph_operations` gains `erasure_attempt_ended_token`, `erasure_retry_count` and `erasure_next_retry_at` (nullable, migrated additively; listed as text-free in the erasure inventory).
- New `record_erasure_attempt_ended` (the owner marks its attempt over; counted once, with a backoff of 60 s doubling to 3600 s) and `claim_ended_erasure` (another claim takes the row only on the current owner's own mark, with a token that never held the op; records a `retry` claim). Takeover and operator reopen clear the mark; reopen also clears the count.
- No caller uses them yet, so behavior does not change. Internal only; nothing in `changelog.d/`.

## 2026-12-21 - Check the caller's attempt under the fence before every erase write (ADR 0028, stacked step 1)

- New `src/menhir/infrastructure/erasure_attempt_guard.py`. `run_checked` wraps an erase statement so it runs only from inside one write transaction (Neo4j) or one `fence_locks` hold (Falkor) that re-read the fence entries and confirmed the caller's own attempt entry. A write whose attempt was replaced by a retry changes nothing.
- The six graph writes of an erase (memory delete, both "target already gone" cleanups, namespace delete, turn-evidence purge, merge-audit scrub) take an optional `attempt`; `None` keeps today's code path, query text and hold keys. No caller passes one yet, so erases behave as before.
- Internal only; no user-visible change.
- The unguarded Falkor turn-evidence purge now passes its namespace key to `fence_locks.hold` as a one-element list, so it holds the namespace itself instead of one lock per character of its name.

## 2026-12-21 - Record which attempt holds an erasure fence (ADR 0028, stacked step 1)

- New `src/menhir/infrastructure/erasure_fence_attempts.py`. A fence can record the attempt that holds it in `erasing_attempts`. `take_attempt` and `release_attempt` write only where that attempt is still current, so a replaced attempt cannot seal or release its replacement's fence.
- `seal_memory` and `seal_namespace` accept an optional `attempt_id` and `owns`. No caller passes them yet, so erases behave as before. A later step wires in the coordinator.

## 2026-12-21 - ADR 0028: one write admission for erased sources

- `adr/0028-one-write-admission-for-erased-sources.md` extends ADR 0018: every writer of text from an erasable source passes one check, and an erase records retry keys so a late retry cannot restore the text. It amends ADR 0019 (retired Views lose their text) and ADR 0020 (digests of erased retry keys are kept). Accepted by the owner for 0.4; not implemented yet.

## 2026-12-21 - ADR 0029: score recall by correctness and tokens

- `adr/0029-score-recall-by-correctness-and-tokens.md` decides to report percent correct, memory tokens per question and correct answers per 1k memory tokens together, and to rank recall settings by percent correct minus a fixed price per 1,000 memory tokens. The owner approved a price of 1 point and an accuracy margin of 3 points; the bench does not compute the score yet.

## 2026-12-21 - Document the section SME consultation workflow

- New `.agent/workflows/sme-consult.md`: which SME tools each kind of work requires (route and brief for planning, `sme_impact` before review or commit), what the other tools answer, how to use related-issue fold-in candidates, how to read answers, the `SME:` receipt, and the response contract.
- `AGENTS.md` and `.agent/README.md` link to it. Machine setup for the private server stays outside this repository.

## 2026-12-18 - ADRs 0022-0025 and amendments to 0004 and 0007

- ADR 0022 records the storage split: Neo4j for meaning and the extraction queue, SQLite for operational history, the scheduler lease and the saga journal.
- ADR 0023 records built-in OAuth with exact rights per client for one owner and their agents; the decided keyless-restriction startup refusal is not built yet and is tracked in #1446.
- ADR 0024 records the Oracle, Warden and Mutator roles in recall: the strictest Warden verdict wins and only the write path changes memory.
- ADR 0025 records the six gates a typed View must pass to override a graph fact, and the foundation rule for leading; the tier-list mismatch is left open for the owner.
- ADR 0004 gains a dated amendment on the scheduler lease, revocable Neo4j work and background passes; ADR 0007 gains one on retiring benched experiments to archive branches and `feature_flags.RETIRED`.

## 2026-12-18 - ADR 0021 for the default silo

- `adr/0021-one-logical-default-silo.md` records the settled default-silo rule: the logical name stays `default`, storage moves to one stored spelling (an explicit empty string), reads match both spellings until cutover, identity and counting are fixed first (#1412, #1416, #1420), and public input does not change (#1401). The public blank-input rule and the remaining rollout stages are listed as open owner decisions.

## 2026-12-18 - ADRs 0026 and 0027 for the Graphiti fork and FalkorDBLite

- ADR 0026 records that Graphiti changes go natively into the Archolith fork, released and adopted by a pin bump, with no Menhir-side patching; the move to Graphiti 1.x is left open.
- ADR 0027 records Neo4j as the default and FalkorDBLite as an opt-in embedded backend on Linux and WSL2, with no FalkorDB fork; parity with Neo4j is left open under #109.

## 2026-12-18 - Document logging failures without leaking user data

- `.agent/workflows/logging-and-troubleshooting.md` gains a section on logging exceptions on data paths: use `withheld_exc_info` and `query_ref`, add data-free fields such as Neo4j status codes, how to test that messages stay out of the log, and the helper's limits.

## 2026-12-18 - ADRs 0017-0020 for namespaces and erasure

- `adr/0017-namespaces-organize-not-isolate.md` records the 2026-11-15 owner decision that a namespace organizes memory and scopes recall but is not tenancy, and corrects the framing of ADR 0005 without changing its mechanics.
- `adr/0018-erasure-fences-every-writer.md` records the erasure fence: an erase seals a per-namespace epoch that Graphiti's publish and every other registered writer of memory text check in their own transaction, enforced by the copier-registry lint.
- `adr/0019-shared-facts-re-derived-after-erase.md` records how an erase treats facts other memories support: kept, blanked, hidden from recall and re-derived from the remaining sources, with unknown provenance reported as `erased_incomplete`.
- `adr/0020-erasure-keeps-no-copy.md` records that the erase record holds ids only, sidecar content is blanked under `secure_delete` and compacted out of the file, and a denylist stops late writers.

## 2026-12-18 - ADRs 0012-0016 for the Ingest & Retain section

- `adr/0012-store-first-extract-later.md` records, retrospectively, why intake stores the raw episode before any model call: as long as the base data is kept, everything derived from it can be rebuilt.
- `adr/0013-retire-dont-delete.md` records the 2026-11-25 owner decision that retirement (visibility only, reversible) is the default end of life, notes the GONE path still hard-disabled since the 2026-07-03 hotfix, and lists automatic retirement and SESSION TTL expiry as open decisions.
- `adr/0014-scrub-credentials-at-intake.md` moves the #577 owner decisions (scan at intake, `detect-secrets`, `redact` by default, output backstop) from the plan into an ADR.
- `adr/0015-human-facts-not-ended-by-non-human-sources.md` records the #168 edge-invalidation guard: a non-human source never ends a human-sourced fact, and errors keep the edge.
- `adr/0016-scan-where-the-checkout-lives.md` records the 2026-12-13 decision to scan on the client and publish validated observations for hosted repositories, and what the plan's publication invariants left unbuilt.

## 2026-12-18 - Correct stale Graphiti fork and FalkorDB wording

- `pyproject.toml` and `.agent/architecture.md` describe the Graphiti fork as synced to upstream v0.32.1 instead of based on 0.31.2.
- `.agent/architecture.md` no longer says the Falkor backend cannot be chosen from setup or the environment; it is opt-in through `menhir setup --backend falkor` or `MENHIR_GRAPH_BACKEND=falkor`.
- `cypher_dialect.py` cites the GitHub issue numbers (#1216, #1217) instead of the old Forgejo ones.
- `docs/runbooks/release.md` uses a placeholder fork version in the bump example.

## 2026-12-23 - Person merge suggestions need evidence

- `MENHIR_IDENTITY_MATCH` (off by default): a new person records a proposed merge (`p`) only when the pair has a similar name, the same stated relation, or a name the identity gate accepts. Before, every rejected search candidate could become a proposal, so unrelated people filled the review inbox.
- `relation_said.role_named` reads a bare role ("mom") as the relation. Only `identity_match.has_match_evidence` uses it, so it can earn a suggestion but never changes a score, a band or a link.
- A new person whose candidates all lack evidence records no band, reasons or proposal.

## 2026-12-15 - S1 decay, rehydrate and consolidation fixes (W1, W2, W35, W36, W8)

- Decay: the SQLite `memory_revisions` archive row is written after the fenced `compress_node`, and only through `record_memory_revision_unless_erased` (one `BEGIN IMMEDIATE` that refuses an `erasure_subjects` or denylist row), so an erase racing a compression leaves no copy of the text.
- Rehydrate: `fetch_rehydration_state` always returns an integer fence epoch (Neo4j `head(COLLECT{})` was null when no fence node existed, disabling the epoch check); a missing or `rederive_pending` node is never touched; `complete_rehydration` refuses `rederive_pending` on the state-flip and text paths; the oldest-archive and unmasked summary/name fallbacks and the contextless revision row are gone.
- `bridge_and_delete_falkor` holds the fence lock for the node's fence key (it passed a str to `hold`, which iterates characters). The relationship fingerprint is a multiset on both engines, so a parallel-edge swap is refused.
- Policy: `MemoryTypePolicy` tolerates missing `edge_count`/`rehydration_count`/`last_accessed_days_ago` and honours a node-level `decay_exempt`; TEMPORAL candidates are selected by `target_date`, not edge count; the compress idle window is the type policy's `compress_days`.
- Retire: `gather_evidence` scopes receipts and temporal facts by namespace and withholds secrets before clipping; `fetch_node_receipts(namespace=)`; the retention episode-pair match is same-tenant; session consolidation skips memory-retired nodes.

## 2026-12-14 - Client sync functional-test fixes

- Endpoint structure paths are `endpoint:{file}:{route}` (`structure_queries_project.py`, same as `snapshot_structure.py`); the `endpoints` read orders by `n.name, n.structure_path`. Old route-only nodes go with the complete-scan endpoint prune.
- Symbol reads that sort by `symbol_line` add `name`, then `structure_path` (`graph_structure_reads.query_context`, `neo4j_backend/entity_reads.query_symbols`, `falkor_backend/backend_reads`).
- `_STRUCTURE_NAME_OWNERSHIP_CYPHER` also gates a rename (`renamed_owners = 0`: no project entity for this `project_id` under another `structure_project`). On a refused statement `raise_if_structure_renamed` raises `StructureNameConflict` (a `StaleStructureScan`); `observation_apply` maps it to `observation.name_conflict`. Used by `lock_structure_project`, `refresh_indexed_binding` (native) and the Falkor publication statement.
- `scan_and_write_project` pre-checks the rename after `settle_project_identity` and before `begin_structure_scan` and the scan: `get_structure_existing_names(name, project_id)` (new on `GraphBackend`, Neo4j `entity_reads`, Falkor `reads_provenance`, `MemoryGraphAdapter`; wraps `structure_existing_names`) non-empty raises `StructureNameConflict`. The `_do_write` gate is unchanged (race backstop). `routes_handlers.backend_invoke` maps it to 409; `BackendClient._request` re-raises it; `IngestProjectTool.endpoint` turns it into `McpToolRefusal(code="name_conflict")`. Watcher (`scheduler_tasks_structure`) never calls `scan_and_write_project` and writes under the recorded name, so it is unchanged. `ingest_document` writes through `write_document` with no name gate and is not covered.
- `query_structure` `projects` lines carry ` [last write: by= auth= source=]` from `last_write`.
## 2026-12-14 - Default namespace in scalar recall suppression (#1277)

- `typed_assertion_write_repository.py` matches both default spellings on stale and current assertions and their scalar view.
- `test_scalar_view_suppression_provenance_live.py` checks query scope and mixed-spelling suppression.

## 2026-12-13 - Agent-tier observation tools, held-bytes staging quotas, write attribution (P4)

- `mcp/tools/ingest/observation_staging.py`: `_ObservationTool.required_tier = "agent"`, scope `menhir:write` (all five tools). `api/routes_support_admin.py`: `apply_project_observation` moved to `_OP_TIER_AGENT`. Snapshot staging, `host_repository`, `unhost_repository` stay operator.
- `snapshot/receive.py` / `receive_records.py`: `StagingQuotas.max_staged_bytes_per_principal` (`principal_cap_bytes`: explicit value, else `min(512 MiB, disk_budget_bytes)`; explicit value above the budget raises `ValueError`). `_held_bytes`: RECEIVING = `declared_bytes`, otherwise on-disk blob size. Checked in the begin pre-check and in `_verify_reservation` (reserve, then verify, back out on violation). Code `ERR_PRINCIPAL_BYTES = snapshot.upload.staged_bytes_for_principal`. No lock file.
- `snapshot/receive.py` race fix: `_reclaim_orphans` removes a recordless dir only when the newest mtime of the dir and its entries is older than `ORPHAN_GRACE_S` (60 s, judged against `time.time()`, since mtimes are wall-clock and the injected clock may be fake); `_verify_reservation` reads via `_records_for_verify` / `_read_record_strict` (absent record.json skipped, present-but-unreadable retried then refused with `ERR_DISK_BUDGET`, reservation backed out). Tests: `tests/snapshot/test_staging_reservation_race.py`; the two existing orphan tests age their dir with `os.utime`.
- `infrastructure/structure_write_fence.py`: `WriteAttribution`, `record_cypher_for`; the record clause (`WITH p SET ... WITH p`, FalkorDB-safe) sets `last_write_by/source/auth/at` in the publication CAS statement. Plumbed through Neo4j and Falkor `write_project_structure` / `refresh_indexed_binding`, Falkor native publish and refresh, the scheduler watcher (`system:watcher`), the background rescan (`system:rescan`), local ingest (session id) and `observation_apply` (`observation:<upload_id>`, auth from `core/request_context.request_write_auth()` captured on the request).
- `cli/sync.py` `_remote_target(settings, observation=True)`: `menhir sync --send-observation` resolves `agent_key`, then `api_key`, then `operator_key`; plain `menhir sync` stays operator-only. Standalone `menhir_scanner/__main__.py` `_send` takes `MENHIR_AGENT_KEY`, falling back to `MENHIR_OPERATOR_KEY` (stdlib only); help text updated.
- `list_structure_projects` (both backends) returns `last_write`.
- `scanner/src/menhir_scanner/__main__.py` `_send`: success line now matches `cli/sync.py` (`Applied observation: <outcome> (project <id>, scan generation <n>)`, missing fields `unknown`, values escaped via `ascii`); `scanner/tests/wheel_smoke.py` assertions updated.
- `scanner/hatch_build.py`: the build hook raises for `version == "editable"` with a message pointing to `pip install ./scanner`; `scanner/README.md` says so. Wheel file list unchanged.
- `tests/test_cli_setup.py`: `test_check_and_diagnostics_load_the_env_file` registered no undo for `MENHIR_API_HOST`/`MENHIR_API_KEY` when absent, so the `.env` load leaked into later tests on the same worker; `_isolate_env_keys` (setenv then delenv) fixes it, with regression `test_env_file_scenario_leaves_no_environment_behind`.
- Static-key principals are self-declared: the per-principal cap is fairness, not isolation; attribution reports `self_declared`.
- Docs: `docs/hosted-repositories.md` ("Who published a project"), `docs/post-install.md`, `.agent/tasks-mcp.md`, `.agent/mcp-tools.yaml`.

## 2026-12-13 - Applying client observations to remote projects (P3b)

- `snapshot/observation_envelope.py`: `ObservationEnvelope` and `validate_envelope` — `host_label` (via `remote_host`), `root_path` (non-empty, at most 1024 chars, no control chars), `scan_started_at` (positive int, Unix ns) and optional `name` (default last component of `root_path`; `[A-Za-z0-9._-]{1,128}`, not `.` or `..`). `default_host_label` sanitizes the local hostname for the CLI.
- `mcp/tools/ingest/observation_staging.py`: `begin_project_observation` now requires `host_label`, `root_path`, `scan_started_at` and takes optional `name`; the validated envelope is stored on the upload record. New operator-tier `apply_project_observation` tool, taking `upload_id`: claims a sealed, validated upload, refuses a concurrent apply with `observation.apply_in_progress` and an unvalidated one with `observation.not_validated`, stores the verdict, drops the staged bytes, and is idempotent per upload (a repeat returns the stored outcome).
- `services/observation_apply.py`: `apply_observation` settles the remote checkout (hosted repositories only; a binding naming another repository is refused, never rebound) and writes the supplied scan without reading any checkout. Refusal codes: `observation.unhosted`, `observation.stale_order`, `observation.name_owned`, `observation.stale_scan`, `observation.frozen`, `observation.invalid`, plus `observation.not_validated` / `observation.apply_in_progress` from the tool.
- `infrastructure/structure_write_fence.py`: `last_observation_at` on the identity and `StaleObservation` — an observation whose `scan_started_at` is not after the stored value is refused, never-backwards; local ingest passes no observation time.
- `cli/sync.py`: `menhir sync --send-observation PROJECT_KEY` sends the envelope, accepts `--name` and `--host-label`, and applies after validation (no longer leaves the graph unchanged); it never falls back to a source archive.
- `services/remote_projects.py`: remote projects (identity host `remote:<label>`) are skipped by the structure watcher (status `remote`), the background symbol rescan and Beacon evidence capture, and refused by local ingest (`ingest_project`, document ingest and the direct structure write). The lookup fails closed (`RemoteProjectsUnknown`): ingest and the rescan refuse, and the watcher reports `remote_check_unavailable` and scans nothing.
- `scanner/src/menhir_scanner/__main__.py`: `--send-observation` sends the envelope (`--name`, `--host-label`) and applies, like `menhir sync`; `remote_host` moved to stdlib-only `domain/remote_host.py` so the scanner wheel can ship `observation_envelope`.
- `structure_write_fence.py`: name ownership now `collect`s owner ids, then matches rivals with `IN`; FalkorDB failed the inline-map form (`alias owner`) when no project entity matched. The observation record clause is wrapped in `WITH p ... WITH p` for FalkorDB.
- `apply_observation` retries a superseded scan generation (`observation.stale_scan`) up to 3 attempts in all and reports `attempts`, so a concurrent write cannot make an older push win by refusing a newer one.
- Tests: `tests/test_observation_apply.py`, `tests/test_remote_project_guards.py`, `tests/infrastructure/test_p3b_observation_order.py`, `tests/mcp/test_observation_apply_tool.py`; `.agent/mcp-tools.yaml` observation_staging ids gained `mcp.tool.apply_project_observation`.
- Staging fixes: `StagingReceiver.sweep` in-flight-apply guard used `type(x) is (int, float)` (always False); now `isinstance(started, (int, float))` and not bool, so an `applying` record under an hour old survives `terminal_retention_s`. `ApplyProjectObservationTool.endpoint` runs `decode_observation(blob)` via `asyncio.to_thread`. Tests: `tests/snapshot/test_receiver_and_bundler_guards.py`, `tests/mcp/test_observation_apply_tool.py`.

## 2026-12-13 - Remote binding hosts, hosted-repository registry, one identity per structure name (P3a)

- `infrastructure/project_identity_binding.py`: `remote_host(label)` (`remote:<label>`; cannot equal `socket.gethostname()`); `host=` on `bind_project_identity`, `binding_for_root`, `root_binding`. Backends: `write_project_structure(..., host=)`, `lookup_project_root_binding(root, host=)`, `active_project_id_for_root(root, host=)`, Falkor `bind_project_identity(host=)`. `refresh_indexed_binding` already carries the host in its `IdentityClaim`. All default to `binding_host()`.
- `infrastructure/hosted_repository_registry.py` (+ constraints in schema bootstrap, both backends) and MCP tools `host_repository`, `unhost_repository` (operator) and `list_hosted_repositories`.
- `services/project_identity_service.settle_remote_checkout` / `RemoteCheckoutRefused`: no filesystem, no git; hosted repositories only; existing binding with another `remote_key` is refused, never rebound. No caller yet (P3b).
- `structure_write_fence`: `_STRUCTURE_NAME_OWNERSHIP_CYPHER` appended to the publication guard (Neo4j `lock_structure_project(structure_name=)`, Falkor `publish_project`, native `refresh_indexed_binding`); `StructureNameOwned(StaleStructureScan)`. Document writes are not name-checked.
- Neo4j name race fix: `lock_structure_project(structure_name=)` first runs a separate `MERGE (:StructureNameLock {name}) SET held_at` statement (constraint `structure_name_lock_unique` in `HOSTED_REPOSITORY_CONSTRAINTS` / `PHASE_ONE_REQUIRED_CONSTRAINTS` / `PHASE_ONE_REQUIRED_INDEXES`), then the identity guard. Global lock order: name lock, then identity. Falkor unaffected (serial native writes; only the derived UNIQUE_NODES gains the label).

## 2026-12-13 - A live linked Git worktree is ingested as its own project (P2)

- `infrastructure/repo_topology.py`: `RootTopology.may_scan` admits `RootKind.WORKTREE` (live, resolvable `commondir`); `is_secondary_checkout` is now submodule-only. Stale or unresolvable worktrees (`UNRESOLVABLE`), submodules and missing roots are refused as before.
- `domain/project_identity.py`: `ensure_scan_root_owns_identity` no longer refuses a worktree and no longer needs `force_identity` for it. New `expected_kind`: a root whose topology kind differs from the kind captured at scan start is refused at write time. `scan_and_write_project`'s detached `_do_write` and `_background_symbol_rescan` (kind captured in `write_project_structure`) pass it.
- Identity is unchanged: a worktree is a new directory like any clone (`needs_decision` until an operator `identity_action=new`), nothing adopts or touches the primary's binding, and the fork rule still refuses a basename already recorded at another root unless a distinct `name` is given. No parent pointer is added.
- `domain/repository_identity.py`: `remote_key(url)` is the former `beacon_evidence.normalize_repository` (same behaviour; the old name stays an alias). Checkouts of one repository share a key and are found by `find_projects_by_repository`.
- Tests: `tests/infrastructure/test_worktree_projects.py`; the five worktree-refusal assertions in `test_cf257_scan_root_identity.py` now assert admission.

## 2026-12-09 - #1220 the dialect follows GraphBackend; clock switches render through it

- `Neo4jBackend.cypher_engine = "neo4j"` and `FalkorBackend.cypher_engine = "falkor"` (ClassVar), so `dialect_for(backend)` is right when shared code holds a backend. `GraphBackend.dialect` returns `dialect_for(self)`; `test_graph_backend_sync_guards.py` checks every concrete backend (`dialect_for(backend).engine == backend.name`, same dialect as its store) and that a backend without the marker is detected.
- The hand-rolled `"$x" if native else "datetime()"` clocks now render through `dialect.now("<same param>")` and `now_params`: `episode_lifecycle._clock_expression`, `erasure_fence` (`_marker_cypher`, `_lock_and_bump`, `_release_memory_body`, the marker params), `memory_queries` (nine sites), `structure_queries._edge_clock_expression` and `_write_edges_batch`, `structure_write_fence.raise_fence`, `typed_assertion_models._record_cypher`. Rendered Cypher and bound parameters are unchanged on both engines. Kept as they were because the instant is shared or caller-set: `episode_lifecycle._native_params` (`episode_now` also derives the lease and cutoff instants), `memory_queries.requeue_failed_derived_rederive` (`now` also derives `cutoff`), `typed_assertion_write_repository` (sets `assertion_now` for every query).
- Census: `_SHARED_CODE_BASELINE` `datetime(` lowered in episode_lifecycle (17 to 16), erasure_fence (5 to 2), memory_queries (32 to 23), typed_assertion_models (3 to 2); structure_queries and structure_write_fence leave the list. The quality-ratchet cycle list loses four modules.

## 2026-12-09 - #1220 derived erasure renders its Cypher through the dialect

- `infrastructure/cypher_dialect.py`: `CypherDialect` gains `to_string_or_null(expr)`, `remove_keys(var, keys)` (a static key list) and `keep_only_keys(var, keep, prefix=, prefixed=)`, each with a Neo4j and a FalkorDB form, offline tests and live cases.
- `infrastructure/memory_queries.py`: the derived-erasure statements (`_derived_edge_body`, `_holder_scrub_fragment`, `_derived_entity_write`, the edge/entity CALL blocks and the target-absent statements) are builders cached per dialect. `_native_derived_cypher` (regex rewriting), the `//` comment stripping and the `NOT x IN` parenthesization in `_execute_erasure` are gone; the clock is `dialect.now("erasure_now")`, and every `isinstance(self.neo4j, FalkorLiteRepository)` test is `dialect_for(self.neo4j).native`. Neo4j text is unchanged apart from whitespace in the two key-removal `FOREACH` lines.
