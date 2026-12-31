# Section audit: S4 (govern, curate and track work)

Reviewed at `f8801301c5b2e7c9752e99e03753fdfc7c920175` (main) on 2026-12-31. 25 units, all 18 audit codes, plus a wiring check of every entry point on Neo4j and FalkorDB.

Result: 8 P1 (#1972 to #1979), 33 new P2 (#1980 to #2012), 4 further P2 on issues that were already open, and 107 P3 findings (#2013). The 0.4 blockers are listed in #1106.

How it was done: parallel reviewers read every owned file and ran the paths on throwaway databases with a stub embedding and model server. Each P1 and P2 was then run again by the orchestrator, on both engines unless the finding names one, except where the evidence line says otherwise. v0.3.22 and release/0.4.0 (`d7eff6097f89`) were compared by reading code unless a finding says they were run. P3 findings were not all re-run by the orchestrator.

Since the review, `main` changed the evidence of S4.1.3, S4.1.6 and S4.1.8 through #1963, which removed a recall option that nothing read. The diff touches none of their invariants, but their tests were not rerun, so the report shows those checks as stale.

Wiring uses the registry's meaning: audit A09 (setting to constructed object to observable change), A01 reachability, and the `unwired_code` field.

## P1

- **S4.1.2 F10** (A14) A PROMOTED memory disappears from recall as soon as a similar memory is matched to it, with no judge and no operator. v0.3.22: yes; release/0.4.0: yes; main: yes. #1972.
- **S4.1.8 F01** (A09) Facts written by approving a structured candidate never reach recall_memories. v0.3.22: no; release/0.4.0: yes; main: yes. #1973.
- **S4.1.8 F02** (X01) Erasing the evidence of an approved candidate leaves its quote and value stored, and the value is still served. v0.3.22: no; release/0.4.0: yes; main: yes. #1974.
- **S4.2.2 F08** (A03) A memory removed by resolve_conflict comes back as a live, durable memory at the next consolidation. v0.3.22: yes; release/0.4.0: yes; main: yes. #1975.
- **S4.2.2 F09** (A03) A memory removed by resolve_conflict is put into a new conflict group by the next similar memory; the live memory then drops out of recall, and following the suggested resolution removes it too. v0.3.22: yes; release/0.4.0: yes; main: yes. #1976.
- **S4.3.3 F10** (A02) Git rename evidence overrides a different declared artifact_uuid: a new document takes over the old artifact. v0.3.22: yes; release/0.4.0: yes; main: yes. #1977.
- **S4.3.4 F24** (A05) One document marked SUPERSEDED stops the reconciliation cursor for good, so a rename plus edit duplicates the artifact. v0.3.22: yes; release/0.4.0: yes; main: yes. #1978.
- **S4.3.5 F18** (A06) add_todo stores any text as due_date; on Neo4j one bad value breaks reminders for every namespace, recall and decay. v0.3.22: yes; release/0.4.0: yes; main: yes. #1979.

## P2

- **S4.1.1 F13** (A06) Refreshing a pending preference replaces its content but keeps the old name and label. v0.3.22: no; release/0.4.0: yes; main: yes. #1980.
- **S4.1.1 F15** (X01) Pending candidates are shown and can be approved while an erase covers their namespace or their own uuid. v0.3.22: unknown; release/0.4.0: yes; main: yes. #1981.
- **S4.1.2 F11** (A06) Promoting an approved preference drops its scope, and an older, corrected rule applies everywhere again. v0.3.22: no; release/0.4.0: yes; main: yes. #1982.
- **S4.1.2 F12** (A14) Later agent memories are written into the summary of a PROMOTED memory, which keeps scope PROMOTED and confidence 1.0. v0.3.22: unknown; release/0.4.0: unknown; main: yes. #1983.
- **S4.1.3 F10** (A08) On FalkorDB every memory gets the same recall recency, because days_ago does not read ISO text. v0.3.22: no; release/0.4.0: yes; main: yes. #1984.
- **S4.1.4 F08** (A02) The user-tier gate accepts a sentence the user only quoted, because each sentence is judged without the one before it. v0.3.22: yes; release/0.4.0: yes; main: yes. #1985.
- **S4.1.4 F09** (A03) Text in the diff argument is stored and extracted at the user tier without being checked. v0.3.22: yes; release/0.4.0: yes; main: yes. #1986.
- **S4.1.4 F10** (X01) add_memory accepts a citation of an erased turn, while reminders and todos refuse it. v0.3.22: yes; release/0.4.0: yes; main: yes. #1987.
- **S4.1.8 F03** (A07) Structured candidate rows store a secret in value, attribute, scope and unit unredacted. v0.3.22: no; release/0.4.0: yes; main: yes. #1988.
- **S4.1.8 F04** (A15) An operator approves structured facts without being shown them. v0.3.22: no; release/0.4.0: yes; main: yes. #1989.
- **S4.1.8 F05** (X03) A candidate approved late overwrites a newer value, because a row without a date takes the approval time. v0.3.22: no; release/0.4.0: yes; main: yes. #1990.
- **S4.2.1 F07** (A05) scan_for_conflicts reports a finished clean scan when every similarity search failed. v0.3.22: yes; release/0.4.0: yes; main: yes. #1991.
- **S4.2.1 F08** (A14) Conflict review judges reminders without their text, because a blank summary hides the content. v0.3.22: yes; release/0.4.0: yes; main: yes. #1992.
- **S4.2.1 F09** (X01) scan_for_conflicts sends text covered by an active erase to the embedding provider and the LLM judge. v0.3.22: yes; release/0.4.0: yes; main: yes. #1993.
- **S4.2.2 F10** (X01) Consolidation sends the names of memories covered by an unfinished erase to the embedding provider. v0.3.22: yes; release/0.4.0: yes; main: yes. #1994.
- **S4.2.3 F10** (A09) A pinned client on the stdio bridge resolves a conflict but the decision is not recorded, so the pair is queued again. v0.3.22: yes; release/0.4.0: yes; main: yes. #1995.
- **S4.2.4 F09** (A02) resolve_conflict replace and discard_new drop the removed memory's text instead of absorbing it, for memories made by normal enrichment. v0.3.22: yes; release/0.4.0: yes; main: yes. #1996.
- **S4.2.4 F10** (A02) replace without remove_uuid also removes and absorbs a retired member that the list and the dry run do not show. v0.3.22: no; release/0.4.0: yes; main: yes. #1997.
- **S4.2.5 F06** (X01) Titles and open questions of work artifacts are still served while an erase of their namespace is unfinished. v0.3.22: yes; release/0.4.0: yes; main: yes. #1998.
- **S4.3.2 F18** (X02) A client working in a namespace is told that an artifact has no relationships when it has some. v0.3.22: no; release/0.4.0: yes; main: yes. #1999.
- **S4.3.3 F11** (A02) Moving a document and writing a new one at the old path swaps the two identities silently (no declared UUID). v0.3.22: yes; release/0.4.0: yes; main: yes. #2000.
- **S4.3.4 F25** (A04) On Neo4j a stale move or refresh of an artifact source is applied over a newer one. v0.3.22: yes; release/0.4.0: yes; main: yes. #2001.
- **S4.3.4 F26** (A05) While any identity conflict holds the cursor, documents registered or moved after it lose identity on their next rename plus edit. v0.3.22: yes; release/0.4.0: yes; main: yes. #2002.
- **S4.3.4 F27** (A06) Recorded blob OID and size stay stale after a hook edit or an uncommitted apply, and every later audit says unchanged. v0.3.22: yes; release/0.4.0: yes; main: yes. #2003.
- **S4.3.4 F29** (X02) audit_artifact_corpus tells a pinned client that the whole corpus is unregistered. v0.3.22: yes; release/0.4.0: yes; main: yes. #2004.
- **S4.3.5 F19** (X01) Todo text and dated-reminder text are still served, also into build_context, while an erase of their namespace is unfinished. v0.3.22: unknown; release/0.4.0: yes; main: yes. #2005.
- **S4.4.1 F01** (A14) Merging a person into an older node without a kind removes the person from every person-only read. v0.3.22: no; release/0.4.0: yes; main: yes. #2006.
- **S4.4.2 F01** (A01) The undo that review_merge points to is not in the installed package, and its script cannot open a FalkorDB store. v0.3.22: script part only; release/0.4.0: yes; main: yes. #2007.
- **S4.4.2 F02** (A06) Legacy undo accepts a merge that still has an exact snapshot, loses its facts for good and leaves the merge open, so the scalar repair pass moves the restored entity's later claims to the other entity. v0.3.22: yes; release/0.4.0: yes; main: yes. #2008.
- **S4.4.2 F03** (A06) Undoing the first of two merges into one survivor strips what the second, still active merge brought, and then the second can never be undone. v0.3.22: yes; release/0.4.0: yes; main: yes. #2009.
- **S4.4.3 F01** (A05) Claims of a split stay on the original for good when the new person is merged away before the scalar step finished. v0.3.22: no; release/0.4.0: yes; main: yes. #2010.
- **S4.4.3 F02** (A06) The new person made by a split has no entity_kind, so every person-only read and tool leaves it out. v0.3.22: no; release/0.4.0: yes; main: yes. #2011.
- **S4.4.4 F01** (A09) With default settings merge proposals are recorded but can never be listed or answered. v0.3.22: no; release/0.4.0: yes; main: yes. #2012.

## P2 on issues already open

- **S4.1.1 F12** (A05) A candidate whose contradiction check did not run is never checked later, although the code says the next scheduled scan does it. #869.
- **S4.1.1 F14** (A15) review_candidate says a refreshed, still pending candidate "was already approved". #826.
- **S4.4.2 F04** (A06) After a chain of merges is fully undone, get_entity_profile shows another person's facts (known #889 item 2, worse than filed). #889.
- **S4.4.2 F05** (A06) A merge of an entity with a typed assertion still cannot be undone exactly and is still listed EXACT (known #889 item 1). #889.

## Open issues that look fixed at this commit

Seen by the reviewers, not closed: #1512, #1513, #821, the first part of #1293, most of #1520 and the todo half of #1295. Check each against its own done-when list before closing.

Known issues that are worse than filed: #889 items 1 and 2, #826, #758 (a requeue plus review also clears a PROMOTED pair), and S4.3.5 F07 in #1581 (14 of 25 three-way todo races on Neo4j applied more than one transition; reviewer run, not repeated).

## S4.1.1 Candidate staging store and review transitions

Record `7d179e55-6cdd-4c79-91b8-16aac79e1327`, replaces `bf16893d-0922-42de-b35a-a309929661f1`.

Old findings closed: F01, F02, F03, F04, F05, F10, F11. Still open: F07, F08, F09. Not re-checked: F06.

Audit codes with open findings: A02, A05, A06, A07, A09, A10, A11, A12, A13, A14, A15, X01, X03.

- **F12** (P2, A05) A candidate whose contradiction check did not run is never checked later, although the code says the next scheduled scan does it. src/menhir/services/candidate_service.py:154-169 swallows the failure; the docstring at :117-118 says conflicts "are caught by the next scheduled conflict scan". No such job exists: services/maintenance_scheduler.py:273-330 has only confirm, review and auto-resolve jobs, which work on pairs already recorded, and consolidation reads SESSION nodes. Live on both engines (a test script steps 2 and 3): "pump at 40 psi" is stored, #869.
- **F13** (P2, A06) Refreshing a pending preference replaces its content but keeps the old name and label. pending_candidate_refresh (candidate_repository.py:87-100, shared by Falkor) sets n.content but never n.name or n.candidate_label, although $name and $label are passed. Live on both: name and label "Always indent with tabs", content and summary "Never indent with tabs, use spaces"; recall_memories returns name "Always indent with tabs" for it. #1980.
- **F14** (P2, A15) review_candidate says a refreshed, still pending candidate "was already approved". review_candidate.py:39-50 looks up any memory by uuid; the pending node itself matches. Live on both: "Candidate X is no longer awaiting review: a memory with this uuid exists, so it was already approved", while list_candidates still shows X@revision. The reverse also happens: approving X@revision twice answers "No candidate awaiting review" for an approved one, because the lookup gets the uuid with the @revision suf #826.
- **F15** (P2, X01) Pending candidates are shown and can be approved while an erase covers their namespace or their own uuid. candidate_repository.py:610-706 and falkor_backend/lifecycle_and_repairs.py:333-420 read, and promote_candidate (:498-542, falkor :240-278) writes, with no fence or marker predicate. Live, readonly key, during a failed erase: get_provenance and recall withhold every memory of tenant_a, list_candidates prints "content: Secret plan: move to Oslo in March"; review_candidate approve answers "it is now a PERSISTENT memory ... #1981.
- **F16** (A02) Blank content, label, source or cluster_id is accepted. Live: "Created CANDIDATE" for each blank field; two blank-cluster candidates of one source share one node.
- **F17** (A02) list_candidates cuts content at 300 characters and no tool shows the rest. list_candidates.py _CONTENT_LIMIT = 300; there is no detail tool.
- **F18** (A07) cluster_id is stored without secret scrubbing. normalize_candidate_inputs scrubs source, kind, types, strength and notes but passes cluster_id through (candidate_repository.py:246). Live on both: the reply is redacted, the node holds the test key in clear; fetch_candidate returns it.
- **F19** (A09) A repeated preference candidate is reported "Refreshed" but its evidence is dropped, and update_only always answers "Candidate changed". ON MATCH is skipped when preference_json is set (candidate_repository.py:396-419); live: distinct_sessions stays 1 after sending 9, reply "Refreshed". update_only without expected_revision needs preference_json IS NULL (:85), and the MCP tool does not expose expected_revision.
- **F20** (A10) Every add_candidate looks up its merge key without a matching index. candidate_repository.py merge key {source, candidate_cluster_id, namespace}; no index on candidate_cluster_id in schema.py or falkor_schema.py. live test: Falkor 1.7 ms empty, 9 to 12 ms at 50,000 entities (label scan); Neo4j 150,005 dbHits, 33 ms when the source label is shared by 50,000 entities, 5 dbHits when it is not.
- **F21** (A14) An approved scanner candidate carries no said-by label and no receipt. No contributing episode, so provenance stays None (recall_pipeline_run.py provenance step) and get_provenance returns episode_count 0 with no origin, although source, cluster and quote are on the node. In context it looks like a user-stated memory, next to others marked "agent-recorded".

Wiring:

- MCP add_candidate: LIVE; Neo4j ran, FalkorDB ran. curate profile; denied to keyless default on purpose. The 14 text/evidence arguments reach the store; update_only is refused for a preference candidate (F05)
- MCP list_candidates: LIVE; Neo4j ran, FalkorDB ran. content cut to 300 characters, no way to read the rest
- MCP review_candidate: LIVE; Neo4j ran, FalkorDB ran. operator only; agent key refused
- MCP review_inbox, candidates section: LIVE; Neo4j ran, FalkorDB ran. watched file
- POST /api/internal/backend/{create,list,fetch,reject,approve}_candidate: LIVE; Neo4j ran, FalkorDB ran. same path used by BackendClient (remote mode); run with a BackendClient whose transport was replaced by the test client, falkor only
- POST /api/internal/backend/promote_candidate: UNWIRED; Neo4j read, FalkorDB read. no caller in src; reachable by an operator key only. Agent key got 403 on both engines
- scheduler: advance_candidate_approvals: CONDITIONAL; Neo4j read, FalkorDB read. structured candidates only (S4.1.8)
- embed_entity_name: LIVE; Neo4j ran, FalkorDB ran. embedding stored on approve on both engines; split caller read only
- expected_revision (create_candidate): CONDITIONAL; Neo4j ran, FalkorDB ran. not a parameter of the MCP tool

Unwired code: 

- TEST_ONLY, undecided: `services/candidate_service.py#CandidateService.list_candidates`. grep of src and tests for .list_candidates( : the runtime calls graph_adapter.list_candidates directly (core/backend_runtime_admin_ops.py:1038); only tests/test_candidate_service.py calls the service method.

## S4.1.2 PROMOTED ground-truth authority tool

Record `9430be12-c80e-44ee-a557-3c0107b9d7b3`, replaces `9b511759-12cf-4964-bb3a-514067488a04`.

Old findings closed: F01, F04, F05. Still open: F02, F03, F06, F08, F09. Not re-checked: F07.

Audit codes with open findings: A02, A04, A06, A09, A11, A12, A14, A15.

- **F10** (P1, A14) A PROMOTED memory disappears from recall as soon as a similar memory is matched to it, with no judge and no operator. src/menhir/services/lifecycle_consolidation.py:428-450 records a pair with a PROMOTED side directly as unresolved, skipping the LLM review. src/menhir/services/assertion_pipeline.py:208 and domain/warden.py:226-275 then refuse BOTH members under current intent. Live on both engines: "The release window is Tuesday at noon." is promoted, then "The docs release window is Friday." is approved. recall_memories(" ... #1972.
- **F11** (P2, A06) Promoting an approved preference drops its scope, and an older, corrected rule applies everywhere again. preference_scopes.py:224 and :231 read Entity evidence with n.scope = 'PERSISTENT', so a PROMOTED node is left out. Live on both engines over MCP recall and REST: before, both rows say applies_to project, applies_here false; after, the older row says general, applies_here TRUE and the promoted correction has no preference_scope at all. A single project- or situation-only rule loses its label the same way, in recall_m ... #1982.
- **F12** (P2, A14) Later agent memories are written into the summary of a PROMOTED memory, which keeps scope PROMOTED and confidence 1.0. The enrichment appends the new fact to the entity summary (graphiti_core utils/maintenance/node_operations.py:1670-1678, archolith-graphiti-core at the pinned version). src/menhir/infrastructure/episode_stamping.py:178-215 locks source, confidence and namespace for PROMOTED but not the summary. Live on both engines through the real queue with a scripted model reply: summary before "Atlas stores its data in Postgres."; ... #1983.
- **F13** (A02) A promoted memory can no longer resolve a todo or receive a structured candidate. todo_repository_lifecycle.py:96, todo_repository_links.py:49 and the Falkor copies need scope = 'PERSISTENT'; candidate_approval_repository.py:98 and candidate_write_repository.py:163 need SESSION or PERSISTENT. Live on both: resolve_todo refused, approve failed: subject_unavailable; the same calls with an unpromoted memory succeed.
- **F14** (A04) promote_memory says "verified ground truth" for a memory that resolve_conflict removed, or that another call deletes at that moment. memory_queries_retention.py:253-287 checks neither freshness nor the state after waiting for the lock. live test: GONE memory promoted on both engines and never recalled. Neo4j held-lock runs: after a committed delete the reply is still "Promoted memory ..."; a node set to SESSION meanwhile is promoted.

Wiring:

- MCP promote_memory: LIVE; Neo4j ran, FalkorDB ran. operator, curate profile
- POST /api/internal/backend/promote_memory: LIVE; Neo4j read, FalkorDB ran. unpinned works; a pinned client gets 403 "not scoped to a namespace", so the tool fails in remote mode for pinned clients. Loud; same cause as #1665
- Consumers of PROMOTED: LIVE; Neo4j read, FalkorDB read. preference scope, todo resolution and structured approval read PERSISTENT only

Unwired code: none found.

## S4.1.3 Truth vocabulary SSOT

Record `bd00a92e-6c1d-4f24-9ecf-352e98aba53c`, replaces `0f1e9497-808e-41b2-8047-755a9459363b`.

Old findings closed: F04, F05, F06, F07. Still open: F01, F02, F03, F09. Not re-checked: F08.

Audit codes with open findings: A01, A06, A08, A11, A12, A13, A14, A15.

- **F10** (P2, A08) On FalkorDB every memory gets the same recall recency, because days_ago does not read ISO text. domain/utils.py:25-44 returns the default 30.0 for a string; services/recall_pipeline_run.py:563 passes last_accessed, which FalkorDB stores as text. live test: FalkorDB rec 0.05 and score 1.505 for both; Neo4j rec 0.929 against 0.0, scores 1.593 and 1.5. #1984.
- **F11** (A06) Any client can store a memory at the structural 0.9 tier by calling its source "project-scan". domain/utils.py:95 maps the label to 0.9 and the admission gate checks only user and manual. live test: episode and entities stored with 0.9; the same text from codex gets 0.5.
- **F12** (A13) Unit invariants and the kinds.py consumer list describe older code. I6 says four WardenLabel values, there are five (future). I3 says self_reinforcement keeps its own evidence_kind_for_source, it now delegates. kinds.py:16 names recall_service.py as a DIVERSITY_FAMILY importer, it no longer is.

Wiring:

- source label -> source_confidence_for: LIVE; Neo4j ran, FalkorDB ran. user and agent_inference seen; project-scan and claude-code read only.
- WardenLabel: LIVE; Neo4j read, FalkorDB read. Five values.
- EvidenceKindRegistry.episode_source_evidence_kind: LIVE; Neo4j read, FalkorDB read.
- EvidenceKindRegistry.has_external_anchor: UNKNOWN; Neo4j read, FalkorDB read. Nothing in src constructs EvidenceOracle.
- DIVERSITY_FAMILY: INERT; Neo4j read, FalkorDB read. #1581 F03.
- TruthAttestation, ReviewState: TEST_ONLY; Neo4j missing, FalkorDB missing. #1292
- domain/utils.py helpers: LIVE; Neo4j read, FalkorDB read. Not run one by one.

Unwired code: 

- TEST_ONLY, undecided: `domain/truth/attestation.py#TruthAttestation`. In src only the definition, attestation.py itself and package re-exports; tests/domain/test_truth.py uses it.
- TEST_ONLY, undecided: `domain/truth/attestation.py#review_state_from_confidence`. In src only the definition, attestation.py itself and package re-exports; tests/domain/test_truth.py uses it.
- TEST_ONLY, undecided: `domain/truth/kinds.py#EvidenceKindRegistry.with_definition`. No caller in src or scripts; domain/projection.py defines an unrelated method of the same name; tests/domain/test_evidence_kind_registry.py uses it.
- TEST_ONLY, undecided: `domain/self_reinforcement.py#is_synthetic_only`. No caller in src; tests/domain/test_self_reinforcement.py uses it.

## S4.1.4 User-tier admission gate and assertion spans

Record `5293b0d4-af8c-47ec-83f7-b759055af846`, replaces `4dde9ec6-99a3-4abe-9e1d-9e3b2c7d821d`.

Old findings closed: F02, F03, F04, F05, F07. Still open: F01. Not re-checked: F06.

Audit codes with open findings: A01, A02, A03, A05, A06, A11, A12, A13, A14, A15, X01, X03.

- **F08** (P2, A02) The user-tier gate accepts a sentence the user only quoted, because each sentence is judged without the one before it. src/menhir/domain/truth/assertion_spans.py:138-158 splits on newlines and terminators and :205-223 tests each piece alone; the introducing line is refused for its colon, the quoted line is not. live test, both engines: stored with source user, confidence 1.0. Function calls also accept "the deploy failed" from "This is false. The deploy failed." and "Is this right?\nThe deploy failed." ... #1985.
- **F09** (P2, A03) Text in the diff argument is stored and extracted at the user tier without being checked. ingest_intake.py:290 compares only the episode text, :333 stores the diff, enrichment_steps_helpers.py:74 appends it to the text sent for extraction, enrichment_steps_stamp.py:263 stamps the results. live test, both engines: entities Alice and Mallory have source user, confidence 1.0; recall_memories returns "Alice approved the 500 EUR payment to Mallory" as a current belief. a test script (FalkorDB): get_provenance shows the te ... #1986.
- **F10** (P2, X01) add_memory accepts a citation of an erased turn, while reminders and todos refuse it. episode_lifecycle_pending.py:156 calls execute_copy_fenced without anchor_uuids; temporal_repository.py:205 and todo_repository_create.py:280 pass them. live test, both engines: turn gone, marker present, add_memory answers Queued and the text is stored again; the same call as TEMPORAL is refused with "it cites erased content". live test: a marker set between gate and write leaves the text at source user, 1.0. #1987.
- **F11** (A01) Turns captured by the shipped hook cannot ground a user claim made over MCP. cli/turn_capture.py:180 stores the host session id; auth_session.py derives another one for MCP. live test, both engines: "session mismatch", stored at 0.5. scripts/hooks/README.md says the two ids never match and that the agent does not get the turn id.
- **F12** (A05) A user-tier memory whose evidence link failed is never linked again. live test, both engines: source user, 1.0, no ADMITTED_ON edge, and the retry returns the same row unchanged. A warning is logged.
- **F13** (A06) A line ending in "3." and a next line starting with a digit are joined into a number the user never wrote. assertion_spans.py:150 joins the pieces without the break: span "the replica count is 3.5 pods are down", stored as user, 1.0 (live test, FalkorDB; function run in a test script). "16.4" never splits, so the rule has no use and removing it fails no test.
- **F14** (A12) Reminder audits are written into the user namespace, and grants are recorded too. temporal_repository.py:211 passes the memory namespace and records every verdict; ingest_intake.py:510 uses agent-status and denials only, and says audits must not go into user memory. live test, both engines: "Admission granted: temporal claimed user" in tenant_a. Recall did not return it.
- **F15** (A15) A denied user claim is answered "Queued." with no word about the downgrade. live test, both engines: normal receipt; the stored source is agent_inference and only an operator audit row says so. The TEMPORAL receipt is silent too.
- **F16** (X03) A turn from years ago grounds a user memory dated today. live test, both engines: episode source user, 1.0, reference_time empty, and recall shows it with today as reference_time. The projection of the turn keeps 2019.

Wiring:

- MCP add_memory(source=user|manual, turn_evidence_uuid): LIVE; Neo4j ran, FalkorDB ran. live test: grounded 1.0; other text, other namespace, no evidence 0.5. "manual" was denied here because the turn had another session.
- op create_temporal(source=user): LIVE; Neo4j ran, FalkorDB ran. Same namespace user, other namespace and no evidence agent_inference.
- POST /api/turn-evidence: LIVE; Neo4j ran, FalkorDB ran.
- domain/admission.py decide_admission: TEST_ONLY; Neo4j missing, FalkorDB missing.
- infrastructure/admission_source.py loader: TEST_ONLY; Neo4j read, FalkorDB read.

Unwired code: 

- TEST_ONLY, undecided: `domain/admission.py#decide_admission`. grep of src and scripts finds only the definition; tests/test_admission_contract.py and tests/test_admission_semantics_ownership.py use it.
- TEST_ONLY, undecided: `infrastructure/admission_source.py#load_turn_evidence_admission_source`. Only the definition in src; tests/test_admission_contract.py uses it.

## S4.1.5 get_provenance receipt expansion

Record `452a7bea-7430-46ab-825e-e127a5e8c7a9`, replaces `f002d582-1223-4466-be87-bcd38dd95d6f`.

Old findings closed: F01, F03. Still open: F02, F04, F06. Not re-checked: F05.

Audit codes with open findings: A02, A06, A10, A11, A14.

- **F07** (A02) get_provenance does not strip node_uuid or accept the uuid@revision handle that list_candidates prints. Live: not_found.
- **F08** (A06) get_provenance can name a different source than the said-by label. withheld_memory.py returns epi.source; memory_queries_provenance.py uses coalesce(receipt.source, epi.source). Live with seeded rows: "message" in the receipt while recall said user. Whether enrichment leaves such rows was not shown.
- **F09** (A14) get_provenance lists a retired episode like any other source, and gives only its ingest time. withheld_memory.py:117-133 returns uuid, source, content, created_at and episode_id; no memory_retired and no valid_at or reference_time. a test script steps 2, 4 and 5, both engines: the retired episode is still shown without a mark, a statement from 2019 is shown as 2026-12-31 while the said-by data of the same memory says 2019, and the episodes come in no set order. The tool text promises "source dates".

Wiring:

- MCP get_provenance: LIVE; Neo4j ran, FalkorDB ran. core and lean profiles, readonly
- POST /api/internal/backend/fetch_node_receipts: LIVE; Neo4j ran, FalkorDB ran. foreign node returns null

Unwired code: none found.

## S4.1.6 Recall result provenance (said-by)

Record `588a260b-cbf2-4a7e-bf12-fff1105fad91`, replaces `73549773-ae62-4d5f-a689-eb2974003a1d`.

Old findings closed: F01, F02, F04. Still open: F03, F05. Not re-checked: none.

Audit codes with open findings: A08, A13, A14, A15, X01, X03.

- **F06** (A08) first_seen_at reads "2026-01-01T00:00:00Z[UTC]" on Neo4j. memory_queries_provenance.py toString(first_seen_dt); Falkor gives 2026-01-01T00:00:00+00:00.
- **F07** (A13) The labels are not documented for readers. grep over the repository: only CHANGELOG-archive.md, tests and the code name them; .agent/endpoints.md, README.md and the recall tool texts do not.
- **F08** (A14) The said-by label counts retired episodes. a test script step 2, both engines: the label stays "user + agent" although only the agent episode is still active.
- **F09** (A15) When the label read fails, agent memories look like user statements and the reply does not say so. recall_pipeline_run.py:1863-1892 logs and leaves provenance unset; every renderer shows unset like user. a test script step 6, both engines: "Fail (agent-recorded)" becomes "Fail", the note is unchanged.
- **F10** (X01) The said-by label still counts an episode that carries an erase marker, and returns its turn id. memory_queries_provenance.py _fetch_result_provenance_impl has no marker or fence check, unlike the receipt read. a test script step 1, both engines: get_provenance drops the episode, recall still says mixed with sources claude-code and user and the turn id of the erased episode.
- **F11** (X03) A future first_seen_at still passes through, though S4.1.6 F05 is ticked as fixed. derive_recall_provenance returns 2099-01-01T00:00:00Z unchanged; only the blank turn id half was fixed. #1581.

Wiring:

- Recall pipeline: LIVE; Neo4j ran, FalkorDB ran.
- MCP recall_memories, recall_context_memories: LIVE; Neo4j ran, FalkorDB ran. user-stated items carry no key, by design
- REST POST /api/recall, /api/context: LIVE; Neo4j ran, FalkorDB ran.
- MCP resources: LIVE; Neo4j read, FalkorDB read.

Unwired code: none found.

## S4.1.7 Belief domain substrate

Record `5003303c-ce4d-4458-a8e2-18122f5ffb1c`, replaces `1d8dccd2-aa79-42cf-9637-8c0a2b2608d9`.

Old findings closed: F02, F03, F04, F05, F07. Still open: F01, F06, F09. Not re-checked: F08.

Audit codes with open findings: A01, A09, A11, A12, A13.

- **F10** (A11) The 0.80 and 0.35 thresholds of the belief scorer are not pinned, though #1581 F08 is ticked. live test: both registered files still pass. Five other mutations are caught.
- **F11** (A13) Unit invariants I2 and I4 describe the scorer before its fixes. I2 says NaN strength passes and empty weights fall back to defaults; I4 says the superseded threshold is 0.70 and three buckets are dropped. live test: NaN is rejected, empty weights stay empty, the threshold is 0.55, no bucket is dropped.

Wiring:

- QueryIntent: LIVE; Neo4j read, FalkorDB read.
- RecallBucket: TEST_ONLY; Neo4j missing, FalkorDB missing. Its one importer is itself test-only.
- EvidenceSignal: INERT; Neo4j missing, FalkorDB missing. KIND_TO_SIGNAL has no reader in src.
- BeliefScorer, currentness_bucket, build_intent_aware_packet: TEST_ONLY; Neo4j missing, FalkorDB missing. #1292

Unwired code: 

- TEST_ONLY, undecided: `domain/belief.py#BeliefScorer`. No caller in src outside belief.py and re-exports; tests/domain/test_belief*.py use it.
- TEST_ONLY, undecided: `domain/belief.py#currentness_bucket`. No caller in src outside belief.py and re-exports; tests/domain/test_belief*.py use it.
- TEST_ONLY, undecided: `domain/belief.py#build_intent_aware_packet`. No caller in src outside belief.py and re-exports; tests/domain/test_belief*.py use it.
- INERT, undecided: `domain/belief.py#QueryIntent.CONFLICT`. services/assertion_pipeline.py:50 maps only current, historical and any; no other producer in src.

## S4.1.8 Structured candidate approval

Record `561677e0-aa80-405a-a418-438547c54520`. First review.

Audit codes with open findings: A02, A07, A08, A09, A11, A13, A14, A15, X01, X03.

- **F01** (P1, A09) Facts written by approving a structured candidate never reach recall_memories. src/menhir/domain/candidate_write.py:146-172 builds each TypedAssertion without name_embedding, so src/menhir/infrastructure/candidate_write_repository.py:154 stores null. Recall finds scalar slots only through search_assertion_embeddings (src/menhir/services/recall_pipeline_run.py:653). The ordinary path embeds at write time (src/menhir/services/typed_scalar_persistence.py:205). The only filler, backfill_assertion_e ... #1973.
- **F02** (P1, X01) Erasing the evidence of an approved candidate leaves its quote and value stored, and the value is still served. src/menhir/infrastructure/episode_lifecycle_twins.py:293-310 expands candidate -> evidence turn and episodes, never episode or turn -> candidate. a test script part A, both engines: delete_memory(episode) answers "Erased memory ...", and the quote is still in TurnEvidence.text, TypedAssertion.stated_span and Entity.candidate_structured, with the View still "seats = 42". live test, both engines: after erasing the subject and then ... #1974.
- **F03** (P2, A07) Structured candidate rows store a secret in value, attribute, scope and unit unredacted. domain/structured_candidate.py scrubs only quote and mention. a test script with the documented AWS example key, both engines: the quote is stored as [REDACTED:AWS Access Key], while the value is stored in clear in Entity.candidate_structured and, after approval, in TypedAssertion.value and value_json. get_entity_profile redacts it when read. #1988.
- **F04** (P2, A15) An operator approves structured facts without being shown them. list_candidates prints only "structured=yes" and the free-text content; review_inbox prints the label; the approval reply gives a count. No tool, REST route or Explorer page shows the rows (attribute, value, quote, subject). live test, both engines: the content read "cand content" while the row said status = another text; approval wrote the row at the user tier. #1989.
- **F05** (P2, X03) A candidate approved late overwrites a newer value, because a row without a date takes the approval time. src/menhir/services/candidate_approval.py:312 passes approval_started_at as fallback_valid_at; src/menhir/domain/candidate_write.py:144 uses it as valid_at. live test, both engines: current value 8, then 6 after the late approval; get_entity_profile returns 6 with previous_value 8. #1990.
- **F06** (A02) add_candidate accepts operation "occurrence", which approval can never write. a test script (FalkorDB): "failed: invalid_candidate; it can be approved again or rejected"; TypedAssertion requires an importance the row format has no field for.
- **F07** (A02) Approving again after subject_not_found reuses the same processed episode, so it fails the same way each time. a test script step 6, both engines: three approvals, same episode, same error, while the reply says it can be approved again.
- **F08** (A02) Subject match lets a shared relation outvote or replace the name. live test, function call only: Bob and Tom both "brother" gives ambiguous although Bob matches by name; Tom alone is matched for Bob.
- **F09** (A08) As-of and expired verdicts from approved facts can only be advisory. src/menhir/infrastructure/scalar_view_repository.py:492 excludes agent_quoted evidence, the kind approval writes; the current-value path has a tier fallback, the as-of and expiry paths (recall_pipeline_run.py ~990, ~1080) do not.
- **F10** (A13) Approval of structured candidates is not described for users, and the text that exists says something else. .agent/endpoints.md:334-383: add_candidate has no structured, namespace or update_only; review_candidate says approve flips to PERSISTENT, the embed is bounded at 30 s (code: 10 s) and an approved candidate reads as not found (a structured one answers already approved). memory-design.md:157-185 and the tool description ("Approve (ordinary memory, contradiction-checked)") say the same. A structured approval writes typ ...
- **F11** (A15) A reject that loses to a running approval says the candidate "was already approved". live test, both engines: "no longer awaiting review: a memory with this uuid exists, so it was already approved" while the state was ingesting; those candidates then failed. review_candidate._not_found reads the CANDIDATE node itself as the memory.
- **F12** (A15) An approval whose value could not be projected reports plain success. candidate_approval.py _project logs and returns nothing. live test, both engines: reply "wrote 1 typed assertion(s)", no View exists; approving again says "already approved; its facts are written", still no View. The rows stay projection_pending and a later approve or the consolidation repair heals them.

Wiring:

- MCP add_candidate(structured=): LIVE; Neo4j ran, FalkorDB ran. Profile curate; agent tier.
- MCP review_candidate: LIVE; Neo4j ran, FalkorDB ran. Profile curate. Not in the keyless default set (local_profile.py:28-34).
- op approve_candidate / reject_candidate / promote_candidate: LIVE; Neo4j ran, FalkorDB ran. ag-key and ro-key got 403. promote on a structured candidate returned false.
- BackendClient.create/approve/reject_candidate (remote mode): LIVE; Neo4j read, FalkorDB read. Client methods read; the routes they call were run.
- scheduler job advance_candidate_approvals: CONDITIONAL; Neo4j ran, FalkorDB ran. Falkor: the real scheduler advanced a mention candidate by itself. Neo4j: task function called directly. Off under MENHIR_BENCHMARK_MODE.
- mention-form evidence episode: CONDITIONAL; Neo4j ran, FalkorDB ran. Needs the enrichment worker, else refused as ingest_unavailable. The MENTIONS edge was seeded because the stub model extracts nothing.
- approved rows -> scalar state View -> get_entity_profile: LIVE; Neo4j ran, FalkorDB ran. The profile shows the value at tier user.
- approved rows -> recall_memories: INERT; Neo4j ran, FalkorDB ran. F01.
- projection_pending after a crash: CONDITIONAL; Neo4j ran, FalkorDB ran. a test script step 2. Needs the scalar lane, on by default.
- capability flags structured_candidates*: LIVE; Neo4j read, FalkorDB read. Constants, always true.

Unwired code: none found.

## S4.2.1 Conflict scan, LLM confirmation and stale auto-resolve

Record `97932653-0bf8-4c80-b99f-22697b43f5fe`, replaces `b93d8924-668e-4a94-ab13-1cacc0042628`.

Old findings closed: F02, F04, F05. Still open: F01, F03, F06. Not re-checked: none.

Audit codes with open findings: A02, A03, A04, A05, A06, A10, A11, A12, A13, A14, A15, X01.

- **F07** (P2, A05) scan_for_conflicts reports a finished clean scan when every similarity search failed. src/menhir/services/correlation_service_checks.py:73-79 logs and returns skipped=1; services/lifecycle_consolidation.py:522-533 drops it and lifecycle_conflicts.py:90-99 has no error field. a test script with search_scored raising: {"done":true,"new_conflicts":0,"scanned":4}, status OK, both engines. #1991.
- **F08** (P2, A14) Conflict review judges reminders without their text, because a blank summary hides the content. src/menhir/infrastructure/consolidation_queries_conflict_bridges.py:90,96,105,116 and falkor_backend/_consolidation_cypher_resolution.py use coalesce(summary, content, ''); reminders are stored with summary '' (todo_repository_create.py, temporal_repository.py:162), so content is never read. live test on both engines: the scan pairs the two reminders, the prompt shows "(no content)" for both and the same cut 60-character ... #1992.
- **F09** (P2, X01) scan_for_conflicts sends text covered by an active erase to the embedding provider and the LLM judge. src/menhir/infrastructure/neo4j_backend/timeline_replay.py:305-329 and falkor_backend/exports_reads.py:72-97 read summary/content with no fence or marker check. live test on both engines, fence set by hand, search stubbed: search queries "x1 SECRETISH","x2 SECRETISH", then 6 identity_judgment prompts containing the text; both nodes were also written to a new conflict group. The listing and the LLM review in the same stat ... #1993.
- **F10** (A03) Pairs the LLM never answers hold the oldest review slots, so newer pairs are not reviewed. live test: limit=2, two always-garbage pairs, third clean pair untouched after 3 runs. Needs as many permanently failing pairs as the limit (20 in the hourly job).
- **F11** (A03) A hidden best match ends the scan of a memory, so a real conflict behind it is never found. src/menhir/services/lifecycle_consolidation.py:497-511 returns True when set_conflict wrote nothing. live test on both engines: new_conflicts 0 with the hidden hit first, 1 after it is taken out. The hidden text also went to the identity judge (3 calls).
- **F12** (A05) One failing pair aborts the whole scan page and returns no cursor. live test: classify_pair raising gives ERR code internal for the page; loud.
- **F13** (A11) Tests do not notice a dropped namespace on the status write, a refused pair counted as a conflict, or a scan ended by a refused pair. live test: 13 mutations; 9 caught. These three survive all 83 related test files and the online set (189 passed). A fourth survivor, the pending-member check in the stale resolver, is a duplicate of a check in the repository.
- **F14** (A13) requeue_conflicts_for_llm_review offers false_positive and auto-resolved, which can never match. Those writes clear conflict_group_id and requeue needs it; a test script returns 0 for each. auto-resolved is part of #757, false_positive is not described there. #757.
- **F15** (A13) endpoints.md documents scan default limit 500; the tool uses 150. .agent/endpoints.md:570 against scan_conflicts.py:51

Wiring:

- MCP scan_for_conflicts: LIVE; Neo4j ran, FalkorDB ran. live test: 4 scanned, group written; paging works
- MCP run_llm_conflict_review: LIVE; Neo4j ran, FalkorDB ran. a test script; details show up in list_conflicts and recall status
- MCP requeue_conflicts_for_llm_review: LIVE; Neo4j ran, FalkorDB ran. only from_status=unresolved (or pending) has an effect; false_positive, auto-resolved and resolved always return 0
- internal ops scan_for_conflicts / confirm_pending_conflicts / requeue_conflicts_for_llm_review: LIVE; Neo4j ran, FalkorDB ran. a test script via the real client class; agent and readonly keys get 403. Op default from_status="pending" matches nothing (#1293)
- scheduler confirm_conflicts (hourly, 20): LIVE; Neo4j read, FalkorDB read. dispatch read; the service call behind it ran live
- scheduler review_unresolved_conflicts (weekly, 50): LIVE; Neo4j ran, FalkorDB ran. task function run live, runloop dispatch read
- scheduler auto_resolve_conflicts (daily, 14 days, 50): LIVE; Neo4j ran, FalkorDB ran. service method run live, runloop dispatch read; result visible only as recall unsettled_conflict (#757)
- enrichment check_correlation -> record_conflict_pair: LIVE; Neo4j ran, FalkorDB ran. pairs formed during real enrichment in a test script and a test script
- consolidation _check_contradictions_batch: LIVE; Neo4j ran, FalkorDB ran. run live; no conflict arose there
- MENHIR_CONFLICT_COOLDOWN_DAYS: OPT_IN; Neo4j ran, FalkorDB ran. a test script

Unwired code: none found.

## S4.2.2 Conflict group state persistence

Record `095ebb82-daa9-4875-a5fd-00d7e0119d64`, replaces `5c034a13-6336-40b2-a0e4-0d316c88cc25`.

Old findings closed: F01, F02. Still open: F03, F04, F05, F06, F07. Not re-checked: none.

Audit codes with open findings: A02, A03, A04, A06, A10, A11, A12, A13, A14, A15, X01.

- **F08** (P1, A03) A memory removed by resolve_conflict comes back as a live, durable memory at the next consolidation. src/menhir/infrastructure/consolidation_queries_session.py:52-60 (fetch) and :111-119 (promote) check scope=SESSION and lifecycle protection, not freshness=GONE, and set freshness ACTIVE; same in falkor_backend/_consolidation_cypher_session.py:19-76. live test on both engines with really enriched entities: removed "Atlas Service" is SESSION/GONE and absent from recall; three durable neighbours added by hand; recover_orph ... #1975.
- **F09** (P1, A03) A memory removed by resolve_conflict is put into a new conflict group by the next similar memory; the live memory then drops out of recall, and following the suggested resolution removes it too. src/menhir/infrastructure/consolidation_queries_conflict_status.py:28-47,79-96 (_active_conflict_member_cypher has no freshness test), falkor_backend/_consolidation_cypher_conflicts.py:35-50, infrastructure/base/graph_reads.py:13-45 (search admission lets GONE nodes through), consolidation_queries_resolve.py:122-126 (a GONE keep is accepted). live test on both engines, three memories added through add_memory with a stubb ... #1976.
- **F10** (P2, X01) Consolidation sends the names of memories covered by an unfinished erase to the embedding provider. src/menhir/services/lifecycle_consolidation.py:205-209 calls fetch_session_entities without leave_out_erasing, then :243-251 embeds each name (or content); src/menhir/infrastructure/consolidation_queries_session.py:30-72 has the gate but leaves it off by default. live test on both engines with a fence on tenant_a: the embedder received "SECRETISH name 0", "1" and "2", and all three were promoted. #1994.
- **F11** (A04) On Neo4j a review or requeue that overlaps a resolve leaves a member with a pending or unresolved status but no group; it can then never be merged or split and no tool can clear it. src/menhir/infrastructure/consolidation_queries_conflict_status.py:184-222 and :381-430 read the status in MATCH and then SET without a write lock and re-check, unlike remove_conflict_member. live test: confirm against keep_both, 7 of 25 rounds ended with group null and status unresolved, and the call returned True (5 of 25 in a test script). live test: requeue against keep_both, 11 of 30 ended with group null and pending_llm_review ...
- **F12** (A10) Consolidation loads every SESSION entity with full text, without a limit, and embeds each one again on every daily run until its 14 day TTL ends. src/menhir/infrastructure/consolidation_queries_session.py:44-72 has no LIMIT; live test: 5, 10 and 20 nodes cost 13, 23 and 43 graph calls and 5, 10 and 20 embedding calls, the same on a second run that demoted nothing. preview_orphan_recovery loads the same rows only to count them.

Wiring:

- set_conflict: LIVE; Neo4j ran, FalkorDB ran.
- set_conflict_member_status / remove_conflict_member: LIVE; Neo4j ran, FalkorDB ran.
- auto_resolve_settled_conflict_group: LIVE; Neo4j ran, FalkorDB ran.
- requeue_conflicts_for_llm_review: LIVE; Neo4j ran, FalkorDB ran.
- fetch_session_entities / promote_to_persistent / set_demote_ttl: LIVE; Neo4j ran, FalkorDB ran. live test, a test script
- set_conflict_group_status: UNWIRED; Neo4j read, FalkorDB read. no production caller

Unwired code: 

- UNWIRED, undecided: `infrastructure/consolidation_queries_conflict_status.py#ConflictStatusMixin.set_conflict_group_status`. Word search in src/: only the adapter delegate memory_graph_adapter_consolidation.py:216 calls it; 3 test files use it.
- UNWIRED, undecided: `infrastructure/falkor_backend/_consolidation_cypher_conflicts.py#set_conflict_group_status_falkor`. Called only by FalkorConsolidationRepository.set_conflict_group_status, itself without a production caller.
- UNWIRED, undecided: `infrastructure/consolidation_queries_session.py#SessionMixin.delete_session_nodes`. Word search in src/: adapter delegate and a docstring only; the TTL sweep uses delete_entities_returning_uuids.

## S4.2.3 Conflict listing and resolution tools

Record `90ee2660-364e-4549-b3f0-68f539041672`, replaces `d69e4836-ddc5-4d3d-b93d-56f4d9dc2184`.

Old findings closed: F01, F04, F06, F08. Still open: F02, F03, F05, F07, F09. Not re-checked: none.

Audit codes with open findings: A02, A03, A06, A09, A11, A12, A13, A14, A15.

- **F10** (P2, A09) A pinned client on the stdio bridge resolves a conflict but the decision is not recorded, so the pair is queued again. src/menhir/api/routes_handlers.py:302-341 refuses operations without a namespace parameter for pinned clients; record_conflict_resolution has none (core/backend_runtime_admin_ops.py:401-410), and mcp/tools/conflict/resolve_conflict.py:326-334 turns the refusal into a counter. live test on both engines, tool run with the real client class over the real route (the bridge process itself was not started): keep_both returns r ... #1995.
- **F11** (A02) dry_run does not predict a several_namespaces refusal. live test: dry run says 1 removed, the real call is refused. PR #1777 lists this as not changed. #1777.
- **F12** (A11) No test fails when resolve_conflict always sends allow_promoted_removal=true, or drops the namespace on replace. live test: 9 mutations of the two tools; both named here survive all 83 related test files and the online set (189 passed); the other 7 are caught.
- **F13** (A13) list_conflicts status=resolved and status=auto-resolved can never return a group. resolve and auto-resolve clear conflict_group_id, which the list requires; a test script count 0 right after an auto-resolve. auto-resolved is part of #757. #757.
- **F14** (A14) The older and newer tags are still given to members without a date. list_conflicts.py tags index 0 older and the rest newer. live test: two members without any date are tagged older and newer by uuid. #1581.
- **F15** (A15) list_conflicts does not say that groups were cut off by limit or are withheld during an erase. live test on both engines: limit=2 with 4 groups returns count 2 and nothing more; with a fence set the reply is count 0.

Wiring:

- MCP list_conflicts: LIVE; Neo4j ran, FalkorDB ran. status=resolved and auto-resolved always return an empty list
- MCP resolve_conflict: LIVE; Neo4j ran, FalkorDB ran. keep_both, replace, discard_new, dry_run, allow_promoted_removal all run
- resolve_conflict over the stdio bridge, pinned client: CONDITIONAL; Neo4j ran, FalkorDB ran. graph change works, suppression row lost (finding)

Unwired code: none found.

## S4.2.4 Resolution transaction, listing queries and bridges

Record `daa38520-cafc-490c-b819-eeb4eaa0cb11`, replaces `547dc41b-926b-4491-9a88-d4e4b91c9269`.

Old findings closed: F01. Still open: F03, F04, F05, F07, F08. Not re-checked: F02, F06.

Audit codes with open findings: A02, A03, A04, A06, A08, A11, A12, A13, A14, A15.

- **F09** (P2, A02) resolve_conflict replace and discard_new drop the removed memory's text instead of absorbing it, for memories made by normal enrichment. src/menhir/infrastructure/consolidation_queries_resolve.py:229,272-274 and falkor_backend/_consolidation_cypher_resolve.py:191,228-230 read only content and skip an empty one; listing and LLM review use coalesce(summary, content). live test on both engines, entities enriched through add_memory with a stubbed model, pair grouped with set_conflict: after replace the keep has content null, absorbed_from null, unchanged summ ... #1996.
- **F10** (P2, A02) replace without remove_uuid also removes and absorbs a retired member that the list and the dry run do not show. src/menhir/infrastructure/consolidation_queries_resolve.py:101-106,193-213 and falkor_backend/_consolidation_cypher_resolve.py:149-169 select members without the retired check the listing has (consolidation_queries_conflict_status.py:35-40). live test on both engines: dry run would_remove [e2]; the real call removed [e2, e3] and appended "E RETIRED TEXT" to e1. With one visible member the dry run says would_refuse no_rem ... #1997.
- **F11** (A08) The internal resolve op stores any resolution_status text. live test: resolution_status=banana written to the nodes; operator tier only.
- **F12** (A15) A group with an erase-marked hidden member can never be replaced and the message says to retry. live test: refused source_marked "retry after the erasure finishes" even with remove_uuid naming another member; markers are permanent. keep_both works.

Wiring:

- resolve_conflict_group: LIVE; Neo4j ran, FalkorDB ran.
- list_conflict_groups: LIVE; Neo4j ran, FalkorDB ran. group_id, status, created_before, oldest_first, include_all_members all have callers
- estimate_bridges_for_nodes: LIVE; Neo4j ran, FalkorDB ran.
- bridge_edges_for_nodes_detailed: LIVE; Neo4j ran, FalkorDB ran. FalkorDB resolve builds its bridges in its own statement
- list_conflict_pairs, bridge_edges_for_node, bridge_edges_for_nodes: UNWIRED; Neo4j ran, FalkorDB ran. run directly through the adapter in a test script

Unwired code: 

- UNWIRED, undecided: `infrastructure/consolidation_queries_conflict_bridges.py#ConflictBridgesMixin.list_conflict_pairs`. Word search in src/: only the adapter delegate and sibling wrappers call it; tests do.
- UNWIRED, undecided: `infrastructure/consolidation_queries_conflict_bridges.py#ConflictBridgesMixin.bridge_edges_for_node`. Word search in src/: only the adapter delegate and sibling wrappers call it; tests do.
- UNWIRED, undecided: `infrastructure/consolidation_queries_conflict_bridges.py#ConflictBridgesMixin.bridge_edges_for_nodes`. Word search in src/: only the adapter delegate and sibling wrappers call it; tests do.
- UNWIRED, undecided: `infrastructure/falkor_backend/_consolidation_cypher_resolution.py#bridge_edges_for_nodes_detailed_falkor`. Called only by FalkorConsolidationRepository.bridge_edges_for_nodes_detailed, which only the adapter delegate reaches; the FalkorDB resolve does not use it. No test names it.

## S4.2.5 Review inbox

Record `507a7262-8a1c-4626-b31a-55fb3e9be668`, replaces `4909fcc6-1b10-4572-ada7-b7993db323ca`.

Old findings closed: none. Still open: F01, F02, F04, F05. Not re-checked: F03.

Audit codes with open findings: A02, A06, A07, A11, A12, A13, X01.

- **F06** (P2, X01) Titles and open questions of work artifacts are still served while an erase of their namespace is unfinished. infrastructure/base/work_artifact_base_questions.py:162 has no erase check. live test, both engines: title and question text appear in the inbox, question text in list_artifact_questions and the title in get_artifact, also with an ErasureMarker on the artifact. Four other inbox sections go empty. #1998.
- **F07** (A06) With per_category=25 the duplicate-people section shows 25 as an exact count when more exist. review_inbox.py _merge_proposals asks for cap+1 = 26, merge_proposal_service.MAX_LIST_LIMIT caps at 25, and the returned total (28) is ignored. Live both engines: header "(25)", at 24 it is "(24+)"
- **F08** (A13) The unit definition describes five sections at 20 s. The code has seven sections at 13 s; duplicate people and people who may be two are missing, and line references moved.

Wiring:

- MCP review_inbox: LIVE; Neo4j ran, FalkorDB ran. ran in process on both engines; remote client ran on an empty inbox
- section Conflicts: LIVE; Neo4j ran, FalkorDB ran.
- section Failed enrichments: LIVE; Neo4j ran, FalkorDB ran.
- section Candidates: LIVE; Neo4j ran, FalkorDB ran. plain candidate only; the structured case is the owner's
- section Possible duplicate people: LIVE; Neo4j ran, FalkorDB ran. pending_actions source ran, MENTIONS source not
- section People who may be two: LIVE; Neo4j read, FalkorDB read. ran empty only
- section Stale TODOs: LIVE; Neo4j ran, FalkorDB ran.
- section Open artifact questions: CONDITIONAL; Neo4j ran, FalkorDB ran. shows a seeded question; no production writer (#677)

Unwired code: none found.

## S4.2.6 Operator warning acknowledgement

Record `c0a209f5-661d-43fa-8d99-91bebb68d297`, replaces `332d9afa-de9b-473d-8271-401e94f83017`.

Old findings closed: none. Still open: F01, F02, F03, F04, F05, F06, F08. Not re-checked: F07.

Audit codes with open findings: A02, A04, A06, A11, A12, A13, A15, X02, X03.

- **F09** (A06) One failed memory can be reported as two failed memories. memory_queries_overview.py:123 counts every FAILED episode, also evidence projections, while ready_count filters them. live test, both engines (states set by hand): one add_memory gives count 2, and the inbox lists two rows. With equal text the count is 1.
- **F10** (A12) The warning kinds are listed in the tool and in the store. acknowledge_warning.py:10 has its own tuple; no test names WARNING_KINDS. The backend would accept the kind and the tool refuse it.
- **F11** (A15) When the graph cannot be read, acknowledge_warning says there is nothing to acknowledge. backend_runtime_admin_ops.py:454 falls back to a zero snapshot and keeps it for the cache time. live test, both engines: "nothing to acknowledge: no active failed_episodes warning", and the warning list is empty.
- **F12** (X02) A pinned operator client can acknowledge graph-wide conflict and failed-memory warnings it is not allowed to see. AcknowledgeWarningTool is GLOBAL and acts on the unredacted list; live both engines: "acknowledged conflicts: global", acked_by client-a, hidden for every client

Wiring:

- MCP acknowledge_warning: LIVE; Neo4j ran, FalkorDB ran. agent key refused on tool and route
- internal op acknowledge_operator_warning: LIVE; Neo4j ran, FalkorDB ran. agent refused; success ran through the tool
- internal op get_operator_warnings: LIVE; Neo4j ran, FalkorDB ran.
- OperatorWarningSink: LIVE; Neo4j ran, FalkorDB ran. record ran; resolve on a successful call read and covered by tests
- session-start surfaces: LIVE; Neo4j ran, FalkorDB ran. ran, benchmark mode off
- build_context, recall_context_memories and add_memory receipt: LIVE; Neo4j read, FalkorDB read. my add_memory call used a wrong argument, so the receipt was not observed
- MENHIR_BENCHMARK_MODE: CONDITIONAL; Neo4j ran, FalkorDB ran.

Unwired code: none found.

## S4.3.1 WorkArtifact lifecycle model and document shape

Record `a3a761fa-9d58-4a45-ae44-8479ff05d29d`, replaces `3b90c18e-136b-4e4e-b626-00c7fd499227`.

Old findings closed: F02. Still open: F01, F03, F04, F05, F06, F07. Not re-checked: none.

Audit codes with open findings: A01, A02, A05, A06, A11, A12, A13, A14.

- **F08** (A02) The typed value READY_FOR_REVIEW is not accepted in a Status header. work_artifact.py:360 strips "_" as markup, giving "readyforreview": (None, unrecognized_status), stored as DRAFT with the reason. It is the only typed status that does not map to itself.
- **F09** (A02) An empty required field passes the shape check. artifact_shape.py:131: \S matches the closing asterisks, and \s* crosses the line end. validate_shape returns conforming.
- **F10** (A12) The wrapup-contract drift test is always skipped in this checkout. tests/test_artifact_shape.py:202-225 loads cth.agentsmith from a sibling folder. 15 passed, 1 skipped. No reference to agentsmith in .github or pyproject.
- **F11** (A14) A Status header is read by its first word, so "Complete rewrite needed" becomes COMPLETE, and a Status line in a code block wins. src/menhir/domain/work_artifact.py:344-377 and src/menhir/domain/artifact_reconciliation_metadata.py:24,190. live test: "Complete rewrite needed" -> COMPLETE; "Reviewed and rejected" -> REVIEWED; "Implemented partially" and "Implemented in 3 of 7 phases" -> IMPLEMENTED; "Approved pending security review" -> APPROVED. "Status: approved" inside a fence is used instead of the real "**Status:** proposed". The leading-word ru ...

Wiring:

- MCP transition_artifact -> can_transition: LIVE; Neo4j ran, FalkorDB ran. 325 cells
- MCP supersede_artifact -> supersession_cypher: LIVE; Neo4j ran, FalkorDB ran. 161 cells
- MCP link_artifacts -> relation_is_legal: LIVE; Neo4j ran, FalkorDB ran. 150 cells
- reconcile apply -> resolve_registration, status_from_header: OPT_IN; Neo4j ran, FalkorDB ran. driven through the service, not the CLI process
- validate_shape: TEST_ONLY; Neo4j ran, FalkorDB ran. also scripts/migrate_work_artifacts.py; #677
- normalize_declarations: TEST_ONLY; Neo4j ran, FalkorDB ran. #677
- question_statuses_allowing: TEST_ONLY; Neo4j ran, FalkorDB ran. #677

Unwired code: 

- TEST_ONLY, undecided: `domain/work_artifact.py#question_can_transition`. grep over src and scripts finds only the definition; the repository uses question_statuses_allowing.
- TEST_ONLY, undecided: `domain/work_artifact.py#normalize_declarations`. Its only caller is declare_from_frontmatter, which only tests and scripts/dev call.
- TEST_ONLY, undecided: `domain/artifact_shape.py#validate_shape`. Callers are record_shape and create_artifact(document=...); production registration passes document=None.

## S4.3.2 WorkArtifact registry persistence and lifecycle/link tools

Record `a0fd8597-bd0e-41fd-bcca-1c7372a317ef`, replaces `f8186ef3-8da8-4606-98c4-b175bb73f778`.

Old findings closed: F03, F04, F06, F11. Still open: F01, F02, F05, F07, F08, F09, F10, F12, F13, F15, F16, F17. Not re-checked: F14.

Audit codes with open findings: A01, A02, A06, A10, A11, A12, A13, A14, A15, X01, X02.

- **F18** (P2, X02) A client working in a namespace is told that an artifact has no relationships when it has some. src/menhir/infrastructure/base/work_artifact_base_relationships.py:213-252 scopes both ends with tenant_scope_cypher, which matches tenant_a only. get_artifact and list_artifacts match tenant_a plus default, and the tool's own ownership check admits the shared artifact. a test script and live test on both engines: unpinned "<- REVIEWS: Rev [review]"; client-a, and boss with namespace=tenant_a: "has no declared relationships. Rel ... #1999.
- **F19** (A01) get_artifact promises code locations that nothing in production stores. work_artifact_base_register.py passes code_refs=None and document=None, so HAS_LOCATION and shape are never written. structure_project is accepted there and has no effect.
- **F20** (A02) get_artifact_relationships answers "none were declared" for a uuid that does not exist. get_artifact_relationships.py: `if not data` never holds, because the backend always returns four lists. Live on both engines.
- **F21** (A06) Deleting a namespace leaves a shared plan SUPERSEDED with no replacement. live test, both engines: status SUPERSEDED, 0 replacements
- **F22** (A10) Each registration scans every ArtifactSource. work_artifact_base_register.py claim query filters on coalesce(current_locator_key, ...) OR an unscoped match, which cannot use the locator index. Not measured.
- **F23** (A10) get_artifact_relationships has no limit. src/menhir/infrastructure/base/work_artifact_base_relationships.py:207 has no LIMIT. live test: 3,000 incoming links give 3,000 lines, 97,892 characters.
- **F24** (A13) README says get_artifact returns Git-backed content. The tool returns metadata only and says to open the source document.
- **F25** (A14) get_artifact shows a source that was marked missing as an ordinary embodiment. src/menhir/mcp/tools/ops/get_artifact.py:64-71 prints medium, path and version and ignores resolution_status. live test: sources k0.md and k1.md are "unresolved" in the graph; the output has a plain embodiment line.
- **F26** (A15) A pinned transition of a shared artifact says "not found", though get_artifact shows it. a test script "trans pinned shared": Artifact not found. supersede_artifact explains the same refusal.

Wiring:

- MCP get_artifact: LIVE; Neo4j ran, FalkorDB ran. Tiers checked with the readonly, agent and operator keys. Remote client run on both engines.
- MCP list_artifacts: LIVE; Neo4j ran, FalkorDB ran. Tiers checked with the readonly, agent and operator keys. Remote client run on both engines.
- MCP get_artifact_relationships: LIVE; Neo4j ran, FalkorDB ran. Tiers checked with the readonly, agent and operator keys. Remote client run on both engines.
- MCP transition_artifact: LIVE; Neo4j ran, FalkorDB ran. Tiers checked with the readonly, agent and operator keys. Remote client run on both engines.
- MCP link_artifacts: LIVE; Neo4j ran, FalkorDB ran. Tiers checked with the readonly, agent and operator keys. Remote client run on both engines. A pinned remote client is refused (#1665).
- MCP supersede_artifact: LIVE; Neo4j ran, FalkorDB ran. Tiers checked with the readonly, agent and operator keys. Remote client run on both engines. A pinned remote client is refused (#1665).
- MCP list_artifact_questions: INERT; Neo4j ran, FalkorDB ran. Works on seeded questions, but nothing in production writes one, so it always says none (#677). review_inbox reads the same empty source.
- internal backend operations (the same seven): LIVE; Neo4j ran, FalkorDB ran. get, transition, link and supersede run with three tiers; list and questions through the remote client
- register_work_artifact: OPT_IN; Neo4j ran, FalkorDB ran. run through the service
- attach_artifact_source: CONDITIONAL; Neo4j read, FalkorDB read. Neo4j covered by the online test file; not run in my scripts
- REST: UNKNOWN; Neo4j missing, FalkorDB missing. No public REST route for artifacts; /api/tool-events reaches S4.3.4 only

Unwired code: 

- UNWIRED, undecided: `infrastructure/base/work_artifact_base_declarations.py#DeclarationMixin.nonconforming_artifacts`. grep over src and scripts: only the definition and its protocol entry.
- TEST_ONLY, undecided: `infrastructure/base/work_artifact_base_declarations.py#DeclarationMixin.declare_from_frontmatter`. Only tests and scripts/dev/_smoke_artifact_declarations.py call it.
- UNWIRED, undecided: `infrastructure/base/work_artifact_base_declarations.py#DeclarationMixin.record_shape`. Only scripts/migrate_work_artifacts.py and tests call it; no src caller.
- TEST_ONLY, undecided: `infrastructure/base/work_artifact_base_declarations.py#DeclarationMixin.delete_artifact`. Only the dev smoke script and tests; namespace delete uses its own query.
- TEST_ONLY, undecided: `infrastructure/base/work_artifact_base_questions.py#QuestionMixin.add_open_questions`. No src caller.
- TEST_ONLY, undecided: `infrastructure/base/work_artifact_base_questions.py#QuestionMixin.answer_question`. No src caller.
- TEST_ONLY, undecided: `infrastructure/base/work_artifact_base_questions.py#QuestionMixin.defer_question`. No src caller.
- UNWIRED, remove: `infrastructure/base/work_artifact_base_write.py#WriteMixin.relocate_source`. Only the definition and its protocol entry; relocation uses SourceMixin.relocate_artifact_source.
- UNWIRED, undecided: `infrastructure/base/work_artifact_base_register.py#RegisterMixin._dialect`. grep for self._dialect finds no use in the work-artifact modules; added after release/0.4.0.

## S4.3.3 Artifact reconciliation planner

Record `8c1114f9-79d6-417a-b907-485bafb99098`, replaces `7fbe34b2-81d2-44ab-8ddc-7951821dcc2d`.

Old findings closed: F01, F02, F08. Still open: F03, F05, F06, F07, F09. Not re-checked: F04.

Audit codes with open findings: A02, A03, A04, A05, A06, A09, A11, A12, A13, A14, A15, X02.

- **F10** (P1, A02) Git rename evidence overrides a different declared artifact_uuid: a new document takes over the old artifact. artifact_reconciliation_plan_uuid.py: a declared UUID unknown to the graph does `continue # registration handles it`, leaving the entry unclaimed; artifact_reconciliation_plan_renames.py _plan_git_renames then claims it and never compares entry.declared_uuid with snapshot.artifact_uuid (_plan_hash_matches does exclude declared UUIDs). a test script / live test t1a, t1b: "RELOCATE_SOURCE GIT_RENAME auth-v1.md - ... #1977.
- **F11** (P2, A02) Moving a document and writing a new one at the old path swaps the two identities silently (no declared UUID). git diff -M cannot report a rename whose old path still exists (A archive/next.md, M plans/next.md), so _plan_exact_locators claims the old path as content_changed and the moved file registers as new, although its hash equals the recorded integrity. live test t6nouid: October plan (IMPLEMENTED) now points at the November text; the archived October file is a new PROPOSED artifact; conflicts 0, cursor advanced. live test t5: s ... #2000.
- **F12** (A05) A moved document plus a new document at its old path needs two reconcile runs. src/menhir/domain/artifact_reconciliation_planner.py:85 sorts actions, and REGISTER_ARTIFACT comes before RELOCATE_SOURCE. live test: first run skips the registration with destination_already_claimed and holds the cursor (writes_skipped); second run applies it and advances. live test: the only order-related non-convergence left in 36,197 cases (408).
- **F13** (A11) Rename chain and swap tests feed the planner renames that git diff -M cannot produce. test_git_rename_precedes_stale_exact_locator_in_a_chain/_path_swap pass, but the collector never emits these because the old paths still exist, so production behaves as in the identity swap finding.

Wiring:

- plan_reconciliation via menhir artifacts audit/reconcile: LIVE; Neo4j ran, FalkorDB ran. Falkor full matrix ran through the CLI with the server store injected; the real CLI ran with the server stopped
- plan_reconciliation via audit_artifact_corpus: LIVE; Neo4j ran, FalkorDB ran.
- plan_reconciliation via startup pass: OPT_IN; Neo4j ran, FalkorDB ran. needs REPO and REPOSITORY settings; writes only in safe_apply
- parse_frontmatter / read_document_metadata / route_for_path / medium_for_path / is_index_document: LIVE; Neo4j ran, FalkorDB ran. menhir artifacts validate uses them without a graph
- rename chain and swap branch (can_vacate): TEST_ONLY; Neo4j read, FalkorDB read. git diff -M never yields a rename whose old path still exists

Unwired code: 

- TEST_ONLY, undecided: `domain/artifact_reconciliation_model.py#ReconciliationReport.safe_actions`. rg over src: only the definition; tests read it
- UNWIRED, undecided: `domain/artifact_reconciliation_metadata.py#DocumentMetadata.is_valid`. rg over src: only the definition

## S4.3.4 Reconciliation execution, source relocation and entry points

Replaces `7aef0ea0-81e8-44db-92ef-282436e6e2b3`. The record for this unit follows separately.

Old findings closed: F05, F15. Still open: F01, F02, F03, F04, F06, F08, F09, F10, F11, F13, F16, F17, F18, F19, F21, F22, F23. Not re-checked: F07, F12, F14, F20.

- **F24** (P1, A05) One document marked SUPERSEDED stops the reconciliation cursor for good, so a rename plus edit duplicates the artifact. src/menhir/services/artifact_reconciliation_service.py _apply_one returns superseded_registration_requires_replacement on every run, so apply ends in writes_skipped and never advances or creates the cursor. With no cursor, collect_git_evidence has no rename window but audit reports evidence_base_valid True. a test script "sup": cursor none on every run; git says R099 n.md->n2.md; plan is MARK_SOURCE_UNRESOLVED + REGISTER_ART ... #1978.
- **F25** (P2, A04) On Neo4j a stale move or refresh of an artifact source is applied over a newer one. src/menhir/infrastructure/base/work_artifact_base_sources.py:47-50 and 113-133 read the old locator and integrity, then SET, without locking the node first. a test script (deterministic): a newer commit is held, then a stale plan returns applied=True and the final path is stale.md; mark_artifact_source_unresolved in the same race answers stale_source_snapshot. live test: two relocations of one source through MCP both reported su ... #2001.
- **F26** (P2, A05) While any identity conflict holds the cursor, documents registered or moved after it lose identity on their next rename plus edit. src/menhir/services/artifact_reconciliation_service.py apply writes safe actions but keeps the cursor; the next diff C0..HEAD shows such a document as Added, or as first-path -> last-path, while the source sits at the middle path. a test script t2 and t2b: MARK_SOURCE_UNRESOLVED + REGISTER_ARTIFACT although git reports R096 for the last commit. #2002.
- **F27** (P2, A06) Recorded blob OID and size stay stale after a hook edit or an uncommitted apply, and every later audit says unchanged. adapter reconcile_file_event_source writes integrity but no version or size_bytes, and _source_write_props drops absent legs, so the old values stay beside the new hash; on a dirty tree build_entry takes the blob from the index. _relocate_or_refresh (plan_state.py) compares path, integrity, lane, status and schema, never version or size, so the later plan is NOOP "unchanged". live test hook: size 1795 recorded, 14 real; ... #2003.
- **F29** (P2, X02) audit_artifact_corpus tells a pinned client that the whole corpus is unregistered. work_artifact_base_snapshots.py filters a.namespace = $namespace exactly, while apply() has no namespace and always registers in default, which get_artifact and list_artifacts show to pinned clients on purpose. a test script "pin": CLI and boss NOOP 2 / sources 2; client-a REGISTER_ARTIFACT 2 / sources 0, "no conflicts", with a digest that differs from the CLI digest; client-a list_artifacts lists both artifacts. #2004.
- **F30** (A02) A source marked unresolved blocks its path for good: a rename onto it is a permanent conflict. mark_artifact_source_unresolved keeps current_locator_key and planner/relocate count it as an occupant; a test script t4 repeats DESTINATION_ALREADY_CLAIMED and holds the cursor.
- **F31** (A02) CLI relocate still reports a same-path move as applied. cli/artifacts.py relocate -> relocate_manually has no same-path check; #1581 ticks S4.3.4 F21 as fixed, but only the MCP tool was. #1581.
- **F32** (A02) Renames of non-ASCII paths are lost. Same cause as S4.3.4 F10 but the consequence is identity loss: a rename+edit of plän.md gives unresolved + new artifact, and no blob OID is ever recorded. #1581.
- **F33** (A05) On embedded Falkor, artifacts audit and reconcile exit with a traceback while the server holds the store. FalkorStoreBusy escapes from audit (prepare handles it, exit 3); reconcile with a bad --repo also raises. Same class as S4.3.4 F13. #1581.
- **F34** (A08) On Neo4j a relocation that loses a race for a path raises a raw ConstraintError. live test: 12 of 15 losers got ConstraintError, 3 got destination_already_claimed. No duplicates. FalkorDB returns the typed reason.
- **F35** (A09) relocate_artifact_source cannot move PDF or HTML sources. The tool has no medium argument and says "No source is recorded" for an existing html source; the backend op with medium=html works.
- **F36** (A14) Title and "status unmapped" note never follow the document after registration. src/menhir/services/artifact_reconciliation_service.py:542 sets the title only on registration. live test: the title stays "K3" under a new H1; get_artifact keeps "status unmapped: no_status_header" though the file now says "Status: approved".
- **F37** (A15) A file that cannot be read is recorded as missing, and validate reports ok. src/menhir/infrastructure/artifact_corpus_scanner.py:224-227 returns None on OSError. live test: MARK_SOURCE_UNRESOLVED with source_not_observed_in_corpus_scan is applied; validate says ok with fewer files.
- **F38** (A15) Startup safe_apply never says that the cursor is stuck, or why. src/menhir/core/runtime_startup.py:99-103 logs applied, skipped, conflicted and refused only. live test: two starts log INFO lines while the cursor stays behind HEAD.

Wiring:

- CLI artifacts audit / reconcile / prepare / relocate / adopt-repository: LIVE; Neo4j ran, FalkorDB ran. embedded Falkor: only with the server stopped
- CLI artifacts validate: LIVE; Neo4j ran, FalkorDB ran. no graph access
- MCP audit_artifact_corpus: LIVE; Neo4j ran, FalkorDB ran. readonly key refused; agent key refused outside the allowed roots
- MCP relocate_artifact_source: LIVE; Neo4j ran, FalkorDB ran. pinned client refused on a shared artifact
- POST /api/internal/backend/{fetch_artifact_corpus_audit,relocate_artifact_source}: LIVE; Neo4j ran, FalkorDB ran. pinned relocate 403
- remote backend client (both ops): CONDITIONAL; Neo4j read, FalkorDB read. client not run; the routes it calls were
- POST /api/tool-events with repository (scripts/hooks/menhir_file_event.py): CONDITIONAL; Neo4j ran, FalkorDB ran. needs the hook installed and a repository identity; create and delete do nothing by design; rename only from tools named move or rename
- MENHIR_ARTIFACT_RECONCILE_MODE / _REPO / _REPOSITORY: OPT_IN; Neo4j ran, FalkorDB ran. audit writes nothing, bad value acts as audit, safe_apply writes; did not run with benchmark mode on

Unwired code: 

- INERT, undecided: `infrastructure/artifact_corpus_scanner.py#GitEvidence.available`. rg for .available over src: no reader of this field

## S4.3.5 Todo persistence, lifecycle and tools

Record `97ecaaf2-9c76-459a-a907-d612fd937808`, replaces `5caa4f0b-a1f7-4868-8ad3-85633e5a4e18`.

Old findings closed: F01, F02, F03, F04, F08, F09, F14, F16, F17. Still open: F05, F06, F07, F10, F11, F12, F13, F15. Not re-checked: none.

Audit codes with open findings: A02, A04, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01.

- **F18** (P1, A06) add_todo stores any text as due_date; on Neo4j one bad value breaks reminders for every namespace, recall and decay. src/menhir/mcp/tools/ops/add_todo.py:95-104 and infrastructure/todo_repository_create.py:158-166 (target_date=$due_date, no validation; also Falkor todos_and_artifacts_todo_create.py) versus temporal_repository.py date.fromisoformat check. Neo4j readers call date(n.target_date): temporal_repository.py:284-285, cypher.py:444, consolidation_queries_decay.py:93,337-338, neo4j_backend/operator_reads.py:43. Live Neo4j aft ... #1979.
- **F19** (P2, X01) Todo text and dated-reminder text are still served, also into build_context, while an erase of their namespace is unfinished. No erase gate in todo_repository_read.py list_todos/get_todo, todo_repository_search.py, todo_context_search.py, the Falkor twins, or temporal_repository.list_in_window; only inbound links use row_erasure_gate_cypher (todo_repository_core.py). Live on both engines with a fence seeded for tenant_a: list_todos, get_todo, list_temporal_in_window and build_context's 'Related open TODOs' return the full text, while recall ... #2005.
- **F20** (A02) A PROMOTED memory cannot resolve, reopen or link a todo. todo_repository_lifecycle.py and _links.py require m.scope = 'PERSISTENT'; live both engines: 'Refused ... must be a durable non-structural memory'
- **F21** (A06) Every MCP todo says source: claude-code, whichever client made it. add_todo.py does not pass source; the repository default is claude-code; seen in get_todo output for client-a, client-b and boss
- **F22** (A07) structure_project and due_date of a todo are stored without secret scrubbing. todo_repository_create.py scrubs content, code_ref and source only. Live: synthetic ghp_ token stored in TodoLocation.project, Todo.due_date, Entity.target_date on both engines; the due_date is echoed in the reply. list_todos output is scrubbed on read.
- **F23** (A08) add_todo accepts namespaces every other writer refuses. namespace_group_id_error is not called; live: todo and reminder stored, similarity search for that reminder fails with GroupIdValidationError, so decay skips it each run
- **F24** (A08) A blank namespace means different things: get/list treat spaces as default, review_inbox and close_stale_todos as unscoped; Falkor close_stale treats an empty string as default, Neo4j as every namespace. Live: get_todo refuses its own todo with 'not found in namespace '; preview count for namespace='' is 4 on Neo4j and 2 on FalkorDB; namespace=' tenant_a ' previews 1 on Neo4j, 0 on FalkorDB
- **F25** (A10) Todo text has no size limit. Accepted on both engines; create_temporal applies validate_memory_payload (48,000 characters)
- **F26** (A13) resolve_todo and reopen_todo state the namespace rule backwards. resolve_todo.py docstring and refusal say the memory may be in 'the todo's namespace or the shared default bucket'; the query needs the TODO to be in the memory's namespace or default. Live: default memory on a tenant_a todo is refused for link (same predicate); resolve uses the identical clause (read)

Wiring:

- MCP add_todo: LIVE; Neo4j ran, FalkorDB ran. remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- MCP list_todos: LIVE; Neo4j ran, FalkorDB ran. remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- MCP get_todo: LIVE; Neo4j ran, FalkorDB ran. FalkorDB drops unresolved locations with no path (known, S4.3.6 F06). remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- MCP close_todo: LIVE; Neo4j ran, FalkorDB ran. remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- MCP close_stale_todos: LIVE; Neo4j ran, FalkorDB ran. remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- MCP resolve_todo: LIVE; Neo4j ran, FalkorDB ran. remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- MCP reopen_todo: LIVE; Neo4j ran, FalkorDB ran. remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- MCP supersede_todo: LIVE; Neo4j ran, FalkorDB ran. remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- MCP link_memory_to_todo: LIVE; Neo4j ran, FalkorDB ran. remote client: BackendClient over ASGI, unpinned ran on both engines; pinned is refused 403 for namespace-less writes (#1665)
- POST /api/internal/backend/{create,list,get,close,delete,resolve,reopen,supersede,link,close_stale}_todo(s): LIVE; Neo4j ran, FalkorDB ran. ran create, list, get, close, delete, resolve, close_stale directly; others through the remote client
- internal op delete_todo: LIVE; Neo4j ran, FalkorDB ran. hard delete reachable only through the internal route
- build_context todo section: LIVE; Neo4j ran, FalkorDB ran. scoped path ran; unscoped path covered by the online parity tests
- CLI session hook: LIVE; Neo4j read, FalkorDB read. the two internal operations were run, the hook process was not
- due_date -> HAS_REMINDER -> TEMPORAL entity: LIVE; Neo4j ran, FalkorDB ran. breaks on Neo4j for a non-ISO value, see P1

Unwired code: 

- INERT, undecided: `infrastructure/falkor_backend/todos_and_artifacts_todo_read.py#FalkorTodoReadMixin.close_todo`. Its namespace parameter: the only production caller, memory_graph_adapter_work_artifacts.py close_todo, passes uuid alone; Neo4j has no such parameter.

## S4.3.6 Todo location normalization

Record `78ec5568-e1e1-4f52-801e-dcb5bb84ed3c`, replaces `b7b73612-c737-46a4-ab63-ea01454ed05d`.

Old findings closed: F01, F02, F03, F04, F05, F07, F08. Still open: F06. Not re-checked: none.

Audit codes with open findings: A02, A08, A11, A15, X02.

- **F09** (A02) Common references are misparsed: file:line:column, nested pytest ids, #L42, and paths with ( ) or @. domain/todo_location.py:71-80: paths become "src/a.py:10", "tests/x.py::TestA", "src/a.py#L42"; the last two are not_a_path
- **F10** (X02) backfill_todo_locations.py ignores namespaces and marks every parsed path resolved. scripts/backfill_todo_locations.py: known projects and the file link query have no namespace predicate. live test: a tenant_a todo is linked to a tenant_b file, and "nowhere.py" is stored as resolved, while add_todo stores all three refs as unresolved: file_not_found.

Wiring:

- parse_code_ref: LIVE; Neo4j ran, FalkorDB ran.
- code_ref_file_predicate: LIVE; Neo4j ran, FalkorDB ran. utils.py linked, my_utils.py not; duplicate name reported ambiguous on both engines
- TODO_LINK_RELATIONS: LIVE; Neo4j ran, FalkorDB ran. blocks refused on both engines
- LOCATION_SCHEMA_VERSION: CONDITIONAL; Neo4j read, FalkorDB read. operator script

Unwired code: none found.

## S4.3.7 L4 institutional artifacts

Record `5173e4c6-4b62-48d4-90d2-e9475b73cc70`, replaces `ab694a3a-cfd6-452f-b611-5d61d48feecb`.

Old findings closed: F02, F03, F04, F07, F11. Still open: F01, F05, F06, F08, F09, F10, F12, F13, F14, F15. Not re-checked: none.

Audit codes with open findings: A01, A03, A04, A06, A08, A09, A11, A12, A13, A15, X02.

- **F16** (A03) An LLM re-capture rewrites the summary of a trusted L4 artifact, which stays trusted. ON MATCH sets summary and anchors on both engines: a test script "recap" keeps status trusted and the stored summary becomes the LLM text. Wider than F05, which covered historical ones.
- **F17** (A04) On Neo4j a promotion that races a supersession makes the superseded artifact trusted again. artifact_repository.py:159 checks the status before it takes the lock and does not check again. live test: 11 of 25 thread races, and a forced interleaving returns True with status trusted and superseded_by E2. FalkorDB 0 of 25.
- **F18** (A15) Promoting an already trusted L4 artifact reports not_found. artifact_service.py promote: any false write becomes not_found. Live on both engines.

Wiring:

- ArtifactService.capture, promote, supersede: TEST_ONLY; Neo4j ran, FalkorDB ran. No tool, route, CLI command, job or setting reaches it. Called directly in a test script.
- L4ArtifactMixin.find_artifacts, fetch_artifact: TEST_ONLY; Neo4j ran, FalkorDB ran. same
- L4ArtifactMixin.create_related_to_edge: UNKNOWN; Neo4j read, FalkorDB read. Belongs to the correlation unit; not traced.

Unwired code: 

- TEST_ONLY, undecided: `services/artifact_service.py#ArtifactService`. grep over src: only its definition and docstrings.
- TEST_ONLY, undecided: `infrastructure/memory_graph_adapter_l4_artifacts.py#L4ArtifactMixin.create_artifact`. Only ArtifactService calls it.
- TEST_ONLY, undecided: `infrastructure/memory_graph_adapter_l4_artifacts.py#L4ArtifactMixin.promote_artifact`. Only ArtifactService calls it.
- TEST_ONLY, undecided: `infrastructure/memory_graph_adapter_l4_artifacts.py#L4ArtifactMixin.supersede_l4_artifact`. Only ArtifactService calls it.
- TEST_ONLY, undecided: `infrastructure/memory_graph_adapter_l4_artifacts.py#L4ArtifactMixin.find_artifacts`. Only ArtifactService calls it.
- TEST_ONLY, undecided: `infrastructure/memory_graph_adapter_l4_artifacts.py#L4ArtifactMixin.fetch_artifact`. Only ArtifactService calls it.
- TEST_ONLY, remove: `domain/artifacts.py#Evidence.is_promotable`. grep over src finds only the definition; has_promotable_evidence is used instead.

## S4.4.1 Entity merge

Record `082a6278-e0e3-4dd4-a31b-3e4033e712a8`. First review.

Audit codes with open findings: A02, A03, A04, A06, A08, A10, A11, A12, A13, A14, A15.

- **F01** (P2, A14) Merging a person into an older node without a kind removes the person from every person-only read. src/menhir/infrastructure/correlation_queries_merge.py:418-446 sets no entity_kind or label on the survivor, and src/menhir/domain/merge_eligibility.py has no kind check. live test, both engines: "Mel" in the person list goes 1 -> 0, kind None, and review_merge finds no person pair; undo restores it. An organization also absorbs a person automatically. a test script shows the same through the coordinator; the review tool itself ... #2006.
- **F02** (A02) A pair the operator kept separate still goes to the conflict queue. services/correlation_service.py returns ("conflict", merge_abstained/KEPT_SEPARATE); a test script "kept" line, both engines. Consumer is owned by S4.2.1.
- **F03** (A03) An operator undo is silently reversed when the split-off entity reaches the old survivor through a third entity. services/merge_coordinator.py:231-235 and 276-280 check only the direct pair key; domain/merge_eligibility.py step 4b compares only the two nodes' own restored_from_merge stamp, which is lost with A. live test: "h auto A->B again PREVIOUSLY_UNMERGED", "h auto A->X 1", "h auto X->B (contains A) 1 None [{mf: [hX, hA]}]" on both engines.
- **F04** (A06) Trusted artifact entities are mergeable in mode on and lose their artifact fields and SUPPORTED_BY evidence. domain/merge_eligibility.py has no artifact term; a test script "artifact merge 1 None [{ia: None, ev: 0}]" both engines.
- **F05** (A08) MENTIONS edges moved by a merge lose uuid, group_id and created_at. correlation_queries_merge.py:507 MERGE (e)-[:MENTIONS]->(survivor) writes no properties; live test: before {group_id, surfaces, uuid: m1}, after {surfaces}.
- **F06** (A10) Each merge stores the whole survivor again, so the journal grows quadratically for a hub and is never pruned. live test, 40 facts per merge: the snapshot grows from 30 KiB (merge 1) to 666 KiB (merge 24); the telemetry database reaches 12.5 MB. src/menhir/infrastructure/telemetry/lifecycle_store_stats.py:98-103 leaves merge snapshots out of pruning on purpose, because undo needs them.
- **F07** (A11) No test covers the lineage half of the previously-unmerged veto. src/menhir/domain/merge_eligibility.py:274. mut/a test script and mut/live test: the mutant passes 258 offline and 42 online tests.
- **F08** (A13) review_merge "clear" says the pair will be proposed again when an earlier undo blocks it for good. a test script "clear msg": "the pair will be proposed again"; the next approve returns PREVIOUSLY_UNMERGED and _drop_decided hides the pair.
- **F09** (A15) The fact between the two merged entities is dropped and the result does not say so. correlation_queries_merge.py:449-453 skips it on purpose; a test script shows fact f3 gone and the result counts only facts_moved.

Wiring:

- MCP review_merge: LIVE; Neo4j ran, FalkorDB ran. a test script; agent key refused, other namespace refused, no proposal refused
- POST /api/internal/backend/decide_merge_proposal: LIVE; Neo4j ran, FalkorDB ran. a test script; the remote client method exists (backend_client_ops_candidates.py:202), read only
- MCP review_inbox: LIVE; Neo4j ran, FalkorDB ran. a test script shows both pairs
- enrichment and lifecycle: CorrelationService.classify_pair: CONDITIONAL; Neo4j ran, FalkorDB ran. a test script with the judge replaced; the judge was not run
- MENHIR_AUTO_MERGE_MODE: LIVE; Neo4j ran, FalkorDB ran. live test: off = nothing, propose (default) = proposal row, on = merged
- startup saga recovery (saga_reconcile_startup_mode, default observe): OPT_IN; Neo4j ran, FalkorDB ran. a test script ran the dispatcher itself; startup wiring read only
- record_merge sidecar: LIVE; Neo4j ran, FalkorDB ran. a test script

Unwired code: 

- TEST_ONLY, undecided: `domain/merge_snapshot.py#snapshot_size_bytes`. Searched src, scripts and tests: only the definition and one test file.
- TEST_ONLY, undecided: `infrastructure/correlation_queries_vetoes.py#CorrelationVetoMixin.correlation_exists`. Only the adapter wrapper in memory_graph_adapter_merge.py:36 calls it and nothing in src calls the wrapper; two test files do.
- TEST_ONLY, undecided: `services/merge_coordinator.py#MergeCoordinator.load_snapshot`. No src or scripts caller; other callers use merge_snapshot.load_snapshot.
- TEST_ONLY, keep: `services/merge_coordinator.py#MergeCoordinator.reconcile`. No src or scripts call of .reconcile(; three test files.
- TEST_ONLY, keep: `services/merge_coordinator.py#MergeCoordinator._replay_prepared`. Named only in docstrings and tests.

## S4.4.2 Merge undo

Record `a0a6eba0-d4eb-4549-86e4-05a2bb73df85`. First review.

Audit codes with open findings: A01, A03, A04, A06, A08, A09, A11, A12, A13, A14, A15.

- **F01** (P2, A01) The undo that review_merge points to is not in the installed package, and its script cannot open a FalkorDB store. review_merge answers "A merge can be undone with scripts/unmerge.py". A wheel built from this commit contains no scripts/unmerge.py, and deploy/Dockerfile installs only wheels. No CLI, MCP or REST undo exists (#665). scripts/unmerge.py:54-60 always opens Neo4jRepository: with MENHIR_GRAPH_BACKEND=falkor, --list says "reversible EXACTLY" while --inventory and --op end in a connection error. The coordinator its ... #2007.
- **F02** (P2, A06) Legacy undo accepts a merge that still has an exact snapshot, loses its facts for good and leaves the merge open, so the scalar repair pass moves the restored entity's later claims to the other entity. services/legacy_unmerge_coordinator.py never looks for the ENTITY_MERGE row and never calls mark_reversed. live test: the fact "Alice knows Bob" is replaced by an empty RELATES_TO, "Alice works at Nimbus" stays on Bob, entity_kind/group_id/freshness/embedding are gone, and exact undo then answers ALREADY_RESTORED. live test: merge row stays COMMITTED, inventory still says EXACT, and repair_incomplete_reconciliations (fed lis ... #2008.
- **F03** (P2, A06) Undoing the first of two merges into one survivor strips what the second, still active merge brought, and then the second can never be undone. services/unmerge_coordinator.py:267-277 passes because the values coincide; :425-466 computes rebound links from A's snapshot alone and restorable_survivor_properties writes S's pre-A values. live test: undo A returns restored 1; S with B still merged has sources [user], confidence 1.0, no e1 mention, no retention source, no link to N; a store with only B merged has [user, gpt], 0.5, e1, e1, N. Undo B then returns SURVIV ... #2009.
- **F04** (P2, A06) After a chain of merges is fully undone, get_entity_profile shows another person's facts (known #889 item 2, worse than filed). correlation_queries_snapshots.py:265-267 removes only the absorbed uuid from C, leaving merged_from [A] and A's audit entry. services/entity_profile_service.py:119 and 598 read facts and mentions of every merged_from uuid. a test script over MCP: Carol's profile returns "Alice works at Nimbus 0" and mention_count 2 instead of 1. Also: keep_separate(A,N) then refuses C<-N as KEPT_SEPARATE. Both engines. #889.
- **F05** (P2, A06) A merge of an entity with a typed assertion still cannot be undone exactly and is still listed EXACT (known #889 item 1). unmerge_coordinator.py:281-296; live test: MISSING_PEER, inventory EXACT, both engines. #889.
- **F06** (A15) The recoverability inventory lists undone merges as recoverable and erased merges twice. merge_recoverability.py:155-170 never drops REVERSED merges: a test script gives LEGACY_SIDECAR 2 with nothing merged. a test script gives erased_irreversible 1 plus GRAPH_SNAPSHOT_ONLY 1 for one erased merge, whose only snapshot is the tombstone, with the advice to back it up. This confirms the untraced item in #920. #920.

Wiring:

- scripts/unmerge.py --list/--op/--inventory/--legacy-absorbed: CONDITIONAL; Neo4j ran, FalkorDB missing. source checkout only (lead's candidate); on FalkorDB every option but --list fails
- dispatcher replay of ENTITY_UNMERGE: OPT_IN; Neo4j ran, FalkorDB ran. live test, three crash points
- dispatcher LEGACY_ENTITY_UNMERGE: CONDITIONAL; Neo4j read, FalkorDB read.
- split guard find_split_blocking_unmerge / find_unmerge_blocking_split: CONDITIONAL; Neo4j ran, FalkorDB read. tests/test_split_unmerge_guard_live.py
- scalar repair after merge or undo: CONDITIONAL; Neo4j ran, FalkorDB ran. a test script called the service directly; the scheduler call was read
- MCP / REST / CLI undo: UNWIRED; Neo4j missing, FalkorDB missing. known #665; lead is confirming the packaging side

Unwired code: 

- TEST_ONLY, keep: `services/unmerge_coordinator.py#UnmergeCoordinator.reconcile`. No src or scripts call of .reconcile(; tests only.
- TEST_ONLY, keep: `services/unmerge_coordinator.py#UnmergeCoordinator._replay_prepared`. Named only in docstrings and tests.

## S4.4.3 Entity split and split undo

Record `a1ff5726-795b-4f66-aaaa-bc7395c0f1ea`. First review.

Audit codes with open findings: A02, A05, A06, A11, A12, A14, A15.

- **F01** (P2, A05) Claims of a split stay on the original for good when the new person is merged away before the scalar step finished. split_coordinator.py:1331-1410 reports pending and leaves it to the pass; scalar_state_service_reconcile.py _reconcile_split_op -> handle_split (scalar_state_service_repair.py:170-191) returns target_missing when N is gone. Live, both engines: after merge Z<-N, two runs of repair_incomplete_reconciliations + repair_orphaned_assertions leave the split in incomplete_split_op_ids and claim A2 with subject_uuid=O, HAS_AS ... #2010.
- **F02** (P2, A06) The new person made by a split has no entity_kind, so every person-only read and tool leaves it out. correlation_queries_split.py:306-318 (CREATE (n{labels}) SET ...) copies labels, group_id, namespace and scope but not o.entity_kind. Live on both engines: list_entities(kind='Person') omits the new person, the unfiltered list shows it with entity_kind null, get_entity_profile returns kind null, review_merge approve and keep_separate on (original,new) are refused not_found, review_split same_person on it is refused n ... #2011.
- **F03** (A02) review_split accepts execute="yes" over MCP as a real execute. execute="yes" performed a split; the tool framework coerces it to True before the exact-true check. REST refuses a string.
- **F04** (A14) After a split, current values of the new person still read with the original's name. Two claims displayed as 'Dan': after splitting off 'Zebulon' the two current Views read 'Dan — owned = 5' and 'Dan — owned = 9'. The entity profile is right. Not seen in the two recall answers tried.
- **F05** (A15) A split refused because another operation holds the entity does not say which one. review_split prints "could not be prepared in the journal" while the REST result names the blocking operation; _detail_clause drops the error key.
- **F06** (A15) Undo preview succeeds although the undo will be refused after an erase. After erasing a picked episode the undo is refused "The graph changed..., fence_reason=source_rederive_pending". The preview path (split_coordinator.py:_collect_undo_inputs) has no fence check; preview was not run in that state.

Wiring:

- MCP review_split decision=split: LIVE; Neo4j ran, FalkorDB ran.
- MCP review_split decision=undo: LIVE; Neo4j ran, FalkorDB ran.
- REST /api/internal/backend/request_entity_split: LIVE; Neo4j ran, FalkorDB ran. string execute refused invalid_argument; agent key 403
- REST /api/internal/backend/request_entity_split_undo: LIVE; Neo4j ran, FalkorDB ran. agent key 403 run; a successful undo ran only over MCP
- Remote client BackendClient.request_entity_split(_undo): LIVE; Neo4j read, FalkorDB read.
- Saga recovery (startup live mode): OPT_IN; Neo4j ran, FalkorDB ran. Dispatcher run directly. MENHIR_SAGA_RECONCILE_STARTUP_MODE defaults to observe, so a crashed split waits and keeps its two entities locked until recovery is run.
- Scheduled scalar consolidation: LIVE; Neo4j ran, FalkorDB ran. repair call run directly, not through the scheduler
- Unmerge guards: LIVE; Neo4j ran, FalkorDB ran. SPLIT_SINCE_MERGE seen live; clears after the undo

Unwired code: 

- TEST_ONLY, undecided: `domain/entity_split.py#without_split_audit_entry`. grep over src and tests: only the definition and three calls in tests/test_entity_split.py. The undo statement removes the audit entry in Cypher.
- TEST_ONLY, undecided: `services/split_coordinator.py#SplitCoordinator.reconcile`. grep for .reconcile( over src and scripts finds no caller; tests/test_split_coordinator.py:1123 calls it. Production recovery goes through the dispatcher and replay_prepared_row.

## S4.4.4 Merge proposals, split suggestions and operator review

Record `d7d17865-71fb-457d-ab2a-17981763d06b`. First review.

Audit codes with open findings: A04, A06, A08, A09, A11, A12, A13, A15.

- **F01** (P2, A09) With default settings merge proposals are recorded but can never be listed or answered. merge_coordinator._declined writes a merge_proposal row; merge_proposal_service._resolve_visible_persons keeps only entity_kind == 'person', and ingest stores entity_kind only when entity types are on (graphiti_client_add_episode.py:457). Live on both engines with default settings: automatic pass AUTO_MERGE_PROPOSED, row in pending_actions, list_merge_proposals returns total 0 with truncated false, review_inbox says ... #2012.
- **F02** (A04) A second approval of the same merge cancels the first and is refused itself, so nothing is merged. src/menhir/services/merge_coordinator.py:447-450 and 634. live test: in 6 of 8 rounds one answer was APPROVAL_SUPERSEDED, the other PREPARE_FAILED, and both nodes stayed. The PREPARE_FAILED text names no cause.
- **F03** (A06) Approving one merge silently drops other open proposals that name the absorbed person. Proposals A-B and B-C: after approving A<-B the list no longer has C; the row (C, B) stays in the table pointing at a merged-away uuid.
- **F04** (A08) A pair blocked by an ancestor's keep_separate is listed but can never be approved, and the refusal does not name the blocking pair. N split from O and merged into Z: O/Z is listed, approve says only KEPT_SEPARATE, clear finds nothing. _drop_decided checks the direct pair only and _refused passes on only op_id.
- **F05** (A11) No test pins that a role fact starting in the future is not split evidence. src/menhir/services/split_suggestion_service.py:176. mut/live test: the mutant passes all 327 tests.

Wiring:

- MCP review_merge approve|keep_separate|clear: CONDITIONAL; Neo4j ran, FalkorDB ran. Works only for entities with entity_kind=person, so only with MENHIR_ENTITY_TYPES=on
- MCP review_split same_person|clear: CONDITIONAL; Neo4j ran, FalkorDB ran. needs person kinds
- MCP review_inbox, two sections: CONDITIONAL; Neo4j ran, FalkorDB ran.
- REST list_merge_proposals, list_split_suggestions: CONDITIONAL; Neo4j ran, FalkorDB ran.
- REST decide_merge_proposal, decide_split_suggestion: CONDITIONAL; Neo4j read, FalkorDB read. run through MCP only
- Remote client methods for the four operations: CONDITIONAL; Neo4j read, FalkorDB read.
- Producer: merge_proposal rows: LIVE; Neo4j ran, FalkorDB ran. no reader in the default configuration (finding)
- Producer: p and r on MENTIONS surfaces: OPT_IN; Neo4j ran, FalkorDB ran. surfaces were seeded, not written by ingest
- Consumer: keep_separate: LIVE; Neo4j ran, FalkorDB ran.

Unwired code: none found.

