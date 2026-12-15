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
