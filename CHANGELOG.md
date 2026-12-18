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

## 2026-12-17 - Prepare counting target selection for default-silo cutover

- Add a counting-only planner that folds the two verified default spellings before applying the job limit, keeps dirty work first, and skips unverified ownership. Omitted and empty overrides stay distinct.
- The planner is not connected to the running scheduler. Before cutover, feed it verified discovery without a raw-spelling limit that can hide named work. Existing selection queries, leases, cursors, and other lanes are unchanged.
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

