# Section audit: S3.3 (oracles, time rules, intent, evidence)

Reviewed at `92e6c6acbc5fc5ca64404b888a9c890b57aadf00` on 2026-12-30. Seven units, all 18 audit codes.

Result: no P1. 1 open P2 (S3.3.3 F01), 45 open P3 findings, 2 unconfirmed observations and 24 pieces of unwired code. Nothing was removed.

All old findings are closed: fixed, rejected, or only partly left. Where part is left, the remainder has a new ID.

Two reviewers, one after the other, read the units. The orchestrator then checked the findings against the code and ran the two most serious ones through recall on Neo4j 2026.11.0, with the search hits supplied by the test. Nothing was run on FalkorDB.

S3.3.4's first finding needs the owner's decision because its fix changes ranking.

## S3.3.1 Oracle contract and bounded executor

Record `70d872c9-4226-4e3c-aa08-8d703827c57e`, replaces `9d962133-325f-48b5-bfb8-9d014253ef34`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11.

Audit codes with findings: A01, A03, A09, A10, A11, A12, A13, A15.

- **F01** (A09) The per-oracle timeout and concurrency limit do not apply to the oracles in use. Every default oracle runs inline on the event loop, so per_oracle_timeout_s, the worker threads and the per-loop limit of 16 have no effect in production. The class and evaluate docstrings promise both bounds without saying so. The five oracles are short local code, so nothing is slow today. *Fix:* Say in the docstrings that the bounds cover extension oracles only, or delete the worker path. (confirmed from code)
- **F02** (A11) The inline failure path has no test. Production uses only inline oracles, but every failing-oracle test uses a class that goes to the worker path. A prefetch exception reaching the caller is also untested. *Fix:* Add one test where an inline oracle raises and one where prefetch raises. (confirmed from code)
- **F03** (A12) OraclePacket.to_dict has no caller and leaves out fields. Nothing in src, tests or scripts calls it. It omits results, contributions and ranking_score; the trace reads those fields directly. *Fix:* Delete the method. (confirmed from code)
- **F04** (A12) OracleTarget.SAFETY and SCOPE_KEYS are unused in src. No oracle emits SAFETY, and the combiner only reports it as inapplicable (#1288). SCOPE_KEYS is read by one test. *Fix:* Delete SCOPE_KEYS; decide SAFETY with #1288. (confirmed from code)
- **F05** (A10) Candidates are deep-copied for a batch oracle that reads only ids. _run_batch_with_slot copies every candidate for each batch oracle, including PrecomputedBatchOracle, which looks up ids in a ready result. Measured at 1.3 ms for 50 candidates. *Fix:* Skip the copy for the precomputed oracle. (reproduced offline)
- **F06** (A03) A read-only mapping nested in candidate metadata cannot be copied. CandidateMemory deep-copies metadata, and deepcopy raises TypeError on a nested mappingproxy. In recall that would drop the oracle order and the warden gate for the request. No src caller nests one. *Fix:* Convert nested read-only mappings before copying. (reproduced offline)
- **F07** (A15) An oracle's own TimeoutError is reported as the deadline. The handler for asyncio.TimeoutError also catches a TimeoutError raised inside an oracle, so the note says 'timeout' for an error that is not the executor's limit. *Fix:* Note the difference when the elapsed time is under the limit, or accept and document it. (confirmed from code)
- **F08** (A15) A failing oracle logs one warning per candidate. Each failed candidate and oracle pair logs a line, so one broken oracle over 50 candidates writes 50 warnings per recall. The lines hold no memory text. *Fix:* Log one line per oracle and recall with a count. (confirmed from code)
- **F09** (A13) The executor docstring credits immutable metadata for repeatable results. Results are repeatable because each consumer gets its own deep copy. The docstring says the metadata is an immutable mapping. *Fix:* Correct the sentence. (confirmed from code)

Unwired code:
- ORPHANED, remove: `domain/oracles.py#OraclePacket.to_dict`. Searched src, tests and scripts: nothing calls it on a packet. The ranking trace reads the packet's fields directly. See the finding on this method.
- TEST_ONLY, undecided: `services/oracle_executor.py#_run_sync`, `services/oracle_executor.py#_sync_slots`. Both src callers build the executor with default_oracles(), and is_inline_oracle accepts every default oracle, so this worker path runs only for an oracle a test supplies. Keep it only if oracles from outside Menhir are still planned; otherwise it can go.

Not established:
- No hung or slow extension oracle was run against the shared thread pool.
- Unconfirmed (A04): Hung extension oracles might fill the shared thread pool. The limit of 16 workers per loop can exceed the default thread pool size on a small machine, so hung workers could block other asyncio.to_thread users. It needs a custom oracle, which no src path supplies. Not run.

## S3.3.2 Per-candidate oracle set

Record `97edadaa-8806-4d5d-a872-c35de91f8dca`, replaces `6eb2c0dd-fc9a-4420-8674-961a7f2353bc`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10.

Audit codes with findings: A01, A02, A09, A11, A13, A15.

- **F01** (A01) Six query inputs of the oracles are never supplied. No src caller sets QueryContext.repo, branch, symbols, tests, as_of_time or as_of_world_only. The repo and branch axes of ScopeOracle and the symbol and test overlap of StructureOracle therefore never act in recall. The StructureOracle docstring says so for symbols and tests; nothing says so for the rest. *Fix:* Document them as extension inputs, or delete the ones nothing plans to use. (confirmed from code)
- **F02** (A09) The text scorer behind SemanticOracle is never reached in recall. Recall always supplies the similarity, and default_oracles() is called without a scorer, so the semantic_scorer parameter and the word-overlap scorer matter only to tests. *Fix:* Make the similarity required and delete the scorer, or document it as a test aid. (confirmed from code)
- **F03** (A02) A non-finite similarity would score as a perfect match. _oracle_similarity in recall_policies.py returns 1.0 for NaN, because min(1.0, nan) is 1.0, so SemanticOracle's own check never sees it. Search drops non-finite scores earlier and no other source of one was found. *Fix:* Return 0.0 for a non-finite value in _oracle_similarity. (reproduced offline)
- **F04** (A11) No test follows an intent result into the combiner. Tests check the oracle's result alone. A change to the affinity weights or to how the combiner treats NEUTRAL would not fail this unit's tests. Nothing pins that structure overlap uses files only when the query has only files. *Fix:* Add one combiner test for a preferred, neutral and penalized role. (confirmed from code)
- **F05** (A15) The 'no_temporal_anchor' note is wrong when only created_at is known. Under a world-time as-of query a candidate with only created_at gets this note although an anchor exists. The score is right. *Fix:* Use a note that names the missing validity time. (confirmed from code)
- **F06** (A13) The module header lists the wrong default oracles. It names Evidence as part of the cheap set. default_oracles returns Intent instead and leaves Evidence out. *Fix:* Correct the header. (confirmed from code)

Unwired code:
- ORPHANED, remove: `services/retrieval_oracles.py#_s`. Searched src, tests and scripts: only its definition remains. Scope and temporal metadata are now read by the shared domain helpers.
- TEST_ONLY, keep: `services/retrieval_oracles.py#EvidenceOracle`. default_oracles leaves it out, and no src code builds one. Only the inline type check and tests name it. Its docstring and the zero weight for its family record that it is an opt-in diagnostic.
- TEST_ONLY, undecided: `services/retrieval_oracles.py#LexicalSemanticScorer.similarity`, `services/retrieval_oracles.py#_tokens`. Its callers in src are SemanticOracle's fallback branch only, and both places that build candidates (recall_support_frontier.py and recall_support_adjacency.py) always set the precomputed similarity. It is SemanticOracle's default when no similarity is supplied. Removing it means making the similarity required.

Not established:
- Whether an episode receipt's own source should win over the episode's source for evidence kinds was not traced.
- Nothing was run on a live Neo4j or FalkorDB for this review.

## S3.3.3 Bitemporal fact producer

Record `a1cbd214-70c4-4907-b063-60ebfe3ee3e9`, replaces `2e3c847c-560b-445c-bda2-43e4b36c96ff`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10.

Audit codes with findings: A01, A02, A03, A06, A09, A11, A13, A14, A15, X03.

- **F01** (A02) **P2** An as-of question drops a memory whose value was replaced after that date. For a past world-time date, recall projects the start of an entity's facts from its active edges only. When a value changed after the date, the active edge starts later, so the entity is judged not yet valid and removed, although its earlier fact was true at the date. Run on Neo4j 2026.11.0: 'what was the deploy target as of 2025-09-01' lost an entity whose fact held from 2025-01 to 2026-06. The plain question and the 'what did we know as of' question return it, and an entity whose only fact ended is also kept. Every active edge must start after the date. *Fix:* For a past world-time date, take the bounds from every same-namespace fact edge, including replaced ones. (reproduced on Neo4j)
- **F02** (A15) Rows with an unreadable date are dropped without a trace. A bound that does not parse gives INVALID_BOUNDS, and recall removes the memory or fact with no log line, count or gap. *Fix:* Count the removed rows in the recall gaps. (confirmed from code)
- **F03** (A02) A compact date cutoff means the start of the day. '2026-01-05' covers the whole day, but '20260105' parses as midnight, so a fact from later that day is excluded. Only the as_of parameter can carry this form. *Fix:* Detect a date-only value by parsing it, not by its length. (reproduced offline)
- **F04** (A02) was_known_at treats the 'superseded' marker as an unreadable date. temporal_role handles the marker; was_known_at returns False for it at any date. Nothing in src calls the function. *Fix:* Settle it with the unwired functions: delete it, or share the marker check. (reproduced offline)
- **F05** (A03) temporal_role ignores as_of, check_known_at and now when a context is given. TemporalOracle passes both as_of and context. If they ever disagreed, as_of would lose without notice. *Fix:* Raise when both are given and differ, or drop the extra parameters. (reproduced offline)
- **F06** (A06) A blank date is absent in one check and unreadable in another. search_valid_at_allows('') is False, so search drops the row, while temporal_role treats a blank bound as absent. No writer of a blank date was found. *Fix:* Treat blank like missing in search_valid_at_allows. (reproduced offline)
- **F07** (A02) parse_iso8601 rejects a lower-case z. '2026-01-01T00:00:00z' reads as no date. The databases and Python write upper case, so only outside input is affected. *Fix:* Accept either case. (reproduced offline)
- **F08** (A13) Two docstrings do not match the code. format_temporal_provenance documents 'stopped being true at' but prints 'stopped being true'. The module docstring names belief.py as a consumer; belief.py does not import it. *Fix:* Correct both. (confirmed from code)
- **F09** (A11) Some time rules have no test. Missing: world_time_key across time zones, ties in the edge projection, the 'superseded' marker in was_known_at, and the projection for a past world-time date, which is why the first finding went unnoticed. *Fix:* Add the projection case with that fix and the others if the functions are kept. (confirmed from code)
- Accepted (A02): format_temporal_provenance raises on an unreadable as_of. It is written as a label helper, but a bad as_of raises InvalidTemporalCutoff. Nothing in src calls it.

Unwired code:
- UNWIRED, undecided: `domain/temporal.py#matches_query`, `domain/temporal.py#is_valid_at`, `domain/temporal.py#was_known_at`. Searched src and scripts: nothing outside temporal.py calls it. .agent/plans/backlog/menhir-rung1-temporal-intent-reconciliation.md plans to route recall's fact filter through matches_query and says it is not wired. Either carry out that plan or remove the three functions with their tests.
- UNWIRED, undecided: `domain/temporal.py#order_by_world_time`, `domain/temporal.py#world_time_key`, `domain/temporal.py#format_temporal_provenance`. Searched src and scripts: nothing outside temporal.py calls it. .agent/plans/backlog/menhir-temporal-chronostratum-plan.md lists it as a timeline step whose recall wiring is still held back. Depends on whether the timeline plan is still wanted.
- TEST_ONLY, undecided: `domain/temporal.py#is_current_belief`. Its src callers are matches_query and recall_policies._filter_to_current_beliefs. Nothing in src calls either; tests call both. Goes with matches_query and _filter_to_current_beliefs.

Not established:
- The as-of finding was run on Neo4j only. The FalkorDB query projects the same edges but was not run.

## S3.3.4 Task intent, content role and affinity

Record `8ad89895-754d-4ddb-9159-bb33be07d3c2`, replaces `488752ea-d32b-48e8-9950-cf29c0930215`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09.

Audit codes with findings: A01, A02, A11, A12, A14.

- **F01** (A14) 'before I', 'after I' and 'when I' turn a present question into a history question. These cues have no tense check, although the comment above them says each cue has a past-tense verb. On Neo4j, 'what flags do i set before i deploy' put a memory whose fact had ended first and left off its HISTORICAL label; the same question with 'we' put it last with the label. Its fact line still says superseded, and neither question removed or admitted anything the other did not. The cues were added on purpose for questions about the user's past. *Fix:* Owner decision, because it changes ranking: drop the three cues, or require a past-tense verb after them. (reproduced on Neo4j)
- **F02** (A12) Two classifiers read history from the same question and can disagree. Task intent and temporal intent keep separate cue lists. 'have we already tried this' is history for one and current for the other; 'what did we believe about the floor' is the reverse. See also #852. *Fix:* Share one list of history cues. (reproduced offline)
- **F03** (A02) The cue 'did I' is missed at the end of a question. The cue needs a space after it, so 'which one did I?' is not read as a history question. *Fix:* Accept the end of the text or punctuation too. (reproduced offline)
- **F04** (A02) Test files are recognised for Python only. Files such as src/test/java/AFoo.java, a.test.ts and foo_test.go get no TEST role, so they are not preferred for a debugging question. *Fix:* Accept the common test names of other languages. (reproduced offline)
- **F05** (A01) primary_intent is used only by tests. Nothing in src calls it and no plan mentions it. *Fix:* Delete it with its tests. (confirmed from code)
- **F06** (A11) No test covers which lens wins when intents disagree. HISTORICAL over ANY over CURRENT is a rule of task_intents_to_lens, but nothing pins HISTORICAL against ANY. *Fix:* Add one test. (confirmed from code)
- Accepted (A09): PENALIZE and IGNORE weigh the same. Both are 0.0. The comment on the weights says this is intended, so the difference only documents intent.
- Accepted (A02): Some single-word cues are broad. 'still' reads as checking whether something is current and 'why is' as debugging. The effect is small.
- Accepted (A03): Deferred and abandoned documents count as active. Only SUPERSEDED or a replacement makes a document historical.

Unwired code:
- TEST_ONLY, remove: `domain/query_intent.py#primary_intent`. Searched src and scripts: only tests/test_query_intent.py calls it. Recall uses the whole list of intents, and no plan mentions this helper.

Not established:
- Only the cues named in the findings were tried; the cue lists of the other intents were read, not run.
- The two history questions were run on Neo4j only, with the search hits supplied by the test.

## S3.3.5 Log-space oracle combiner

Record `0d5e59a8-986d-4106-9f17-aed968b8c2a6`, replaces `435dbf2e-e30b-4df5-afff-6f8e36974151`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08.

Audit codes with findings: A01, A02, A05, A10, A11, A12, A13, A15.

- **F01** (A05) One non-finite score drops the ranking for the whole recall. A huge finite rerank logit times a role weight can overflow. rank() then raises, and recall falls back to the input order with no oracle ranking and no warden gate for any candidate. A real reranker's scores are small, so it needs a faulty provider. A test pins the raise. *Fix:* Refuse out-of-range logits in calibrated_rerank_logit so that only that candidate counts as unscored. (confirmed from code)
- **F02** (A11) Penalty and scope values have no exact test. No test checks the number for scope support, for a relevance, scope or currentness contradiction, or for the conflict branch, so a changed constant could pass. *Fix:* Add exact-value cases to tests/test_oracle_combiner.py. (confirmed from code)
- **F03** (A15) The packet's uncertainty is never read. The combiner computes uncertainty from missing evidence, but its only reader is OraclePacket.to_dict, which nothing calls. *Fix:* Show it in the ranking trace, or delete it with to_dict. (confirmed from code)
- **F04** (A10) The family cap depends on result order. The cap is shared by all roles and applied in result order, so which role loses depends on order. Reaching it takes about 14 results from one family for one candidate; the default oracles give one each. *Fix:* State it in the docstring. (confirmed from code)
- **F05** (A13) A comment says the conflict branch is pending on three old issues. The comment in _combine_one names #566, #579 and #659. No default oracle emits a CONFLICT result, so the branch runs only for test or extension oracles. *Fix:* Say that instead, or delete the branch. (confirmed from code)
- **F06** (A15) The 'inapplicable evidence' line does not say why. It names the oracle but not the target or polarity that was refused. *Fix:* Add both to the text. (confirmed from code)
- **F07** (A12) SAFETY has no route and role keys mix two styles. A SAFETY result is only reported as inapplicable (#1288). Role keys are plain strings except for rerank, which uses the Role enum. *Fix:* Use the enum for all role keys; decide SAFETY with #1288. (confirmed from code)

Unwired code:
- TEST_ONLY, remove: `domain/oracle_combiner.py#LogSpaceOracleCombiner._ranking_score`. rank() sums the terms itself; only tests/test_oracle_combiner.py, tests/test_recall_ranking_strategies.py and tests/domain/test_cf59_temporal_lens_vocabulary.py call this wrapper. The tests can sum _ranking_terms, which is what recall uses.

Not established:
- The numeric range of the real reranker's logits was not measured.

## S3.3.6 Recall oracle frontier

Record `b1e9b1d8-56c4-4377-8d94-b1c13e2f962d`, replaces `9643baf8-d753-4160-b2bf-7aa42cd6bab7`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12.

Audit codes with findings: A04, A07, A11, A12, A15, X02.

- **F01** (X02) A replacement artifact's id is returned without a namespace check. fetch_candidate_provenance returns the id of the artifact that supersedes a linked one, and recall passes it on as superseded_by. The linked artifact is checked against the memory's namespace; the replacement is not. An artifact in the default namespace may be superseded by one in a named namespace, so a default-namespace reader could see the random id of a named namespace's artifact. No name, path or text is returned. *Fix:* Apply the same namespace rule to the replacement in both backends and add a test. (confirmed from code)
- **F02** (A11) No test compares the two provenance queries. Neo4j and FalkorDB have separate hand-written versions of fetch_candidate_provenance with a different structure. They read as equivalent, but no test checks that both return the same artifacts, anchors and fact times. *Fix:* Add one parity test that runs on both engines. (confirmed from code)
- **F03** (A11) Two merge cases have no test. No test covers include_current_edge_projection=False, or a memory anchored in more than one project keeping its existing project. *Fix:* Add both cases to tests/test_s3_c10_frontier.py. (confirmed from code)
- **F04** (A04) The unused suppression planner would write its audit rows on the event loop. _plan_view_authority_suppression writes to SQLite directly when auditing is on. Recall does not call it while HIDE_REPLACED_MEMORIES is off. *Fix:* Move the writes to a thread before the planner is used again (see #1261). (confirmed from code)
- **F05** (A15) The unused suppression planner replaces the recall's audit id. It calls begin(), so later audit rows of the same recall would carry a different id. Recall does not call it today. *Fix:* Reuse the current id. (confirmed from code)

Unwired code:
- INERT, keep: `services/recall_support_frontier.py#RecallFrontierMixin._plan_view_authority_suppression`. Recall calls it only when scalar_view_suppression.HIDE_REPLACED_MEMORIES is True, and that constant is False. The owner chose in #1672 to show a memory whose value was replaced instead of hiding it.
- UNWIRED, undecided: `services/recall_support_frontier.py#RecallFrontierMixin._run_facet_pass`. Part of the facet lane. Recall runs it only behind enable_facet_candidates and enable_facet_shadow. Both default to False, and no setting, environment variable, REST field or MCP argument sets them. Issue #348 decides whether the whole facet lane is kept or removed.

Not established:
- Nothing was run on a live Neo4j or FalkorDB for this review; the two provenance queries were compared by reading.
- Erasing a single work artifact was looked for with a text search only; none was found.

## S3.3.7 Evidence-kind mapping

Record `8346ae7e-36b5-4709-8951-3b2a613cfac4`, replaces `cb359855-c5c0-4f00-bc49-97776a110654`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08.

Audit codes with findings: A01, A12, A13.

- **F01** (A01) The guards against self-reinforcement are not connected. has_external_anchor, is_synthetic_only, resolve_touch, durable_heat_allowed and within_meta_depth_budget have no caller in src. The module docstring says so. *Fix:* Decide whether the guards are still planned; if not, delete them with their tests. (confirmed from code)
- **F02** (A13) The memory policy says Guard 1 is enforced. .agent/memory-policy.md says it gates durable heat on a productive outcome. Nothing in src reads that check. *Fix:* Say that the check exists but is not enforced. (confirmed from code)
- **F03** (A12) The old source mapping still trusts any caller label. evidence_kind_for_source maps labels such as 'test' and 'git' to outside evidence, which recall stopped doing. Only tests call it, but a comment in recall_support_frontier.py still names it. *Fix:* Delete the module function and correct the comment. (confirmed from code)
- **F04** (A13) kinds.py names a module that does not exist. Two comments in domain/truth/kinds.py cite belief_evidence. *Fix:* Remove the two references. (confirmed from code)
- Accepted (A12): The module functions read only the default registry. An extended registry has no effect on them, as the registry's docstring says.

Unwired code:
- UNWIRED, undecided: `domain/self_reinforcement.py#has_external_anchor`, `domain/self_reinforcement.py#is_synthetic_only`, `domain/self_reinforcement.py#resolve_touch`, `domain/self_reinforcement.py#durable_heat_allowed`, `domain/self_reinforcement.py#within_meta_depth_budget`. Searched src and scripts: nothing calls it. .agent/archive/plans/menhir-r8-control-rails-plan.md describes the guard it was written for, and the module docstring says the guards are not enforced. Depends on whether the self-reinforcement guards are still planned.
- TEST_ONLY, remove: `domain/self_reinforcement.py#evidence_kind_for_source`. Recall uses episode_source_evidence_kind instead. Only tests call this function; recall_support_frontier.py names it in a comment. It still trusts any caller label, which recall no longer does.

Not established:
- Whether source labels reach a log was not checked.
- Unconfirmed (A14): Evidence kinds from artifacts might be taken on trust. Kinds stored on :Evidence nodes come from the caller's list and reach evidence_kinds without the check that episode sources get. The only effect found is a ranking preference for the TEST role. Whether artifact capture checks them first was not traced.
