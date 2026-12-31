# Section audit: S3.2 (scoring, reranking, graph adjacency, stale count leads)

Reviewed at `e4e185bb670fe5234d7e06be39e208ace1139cae` on 2026-12-30. Four units, all 18 audit codes.

Result: no open P1 or P2. 28 open P3 findings and 3 unconfirmed observations.

All old findings are closed: fixed, rejected, or only partly left. Where part is left, the remainder has a new ID.

One reviewer read all four units. The orchestrator then checked the findings and a sample of the closed ones against the code. Nothing was run on a live database.

Two findings need the owner's decision because they change ranking: S3.2.2 on a minimum relevance, and S3.2.3 on memories removed after adjacency is computed.

## S3.2.1 Relevance scoring and retrieval trace record

Record `8b8d013f-35a4-47a4-b7d0-afed2d6188e2`, replaces `e159da76-9a7d-49d2-bd1c-25e866d3d7cb`. Confidence 78/100.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10.

Audit codes with findings: A01, A02, A09, A10, A11, A12, A13, A15, X03.

- **F01** (A12) Two trace fields are never filled. content_rank and content_cosine are declared in domain/recall.py and retrieval_trace_models.py and copied by scoring_service.py, but nothing sets them since the content lane was removed, so they are always None. *Fix:* Delete both fields and the copies. (confirmed from code)
- **F02** (A11) The later tie-break steps are untested. Tests cover ties up to the retrieval score. The kind-name, name, content and uuid steps, a tie across score kinds, and infinite ages have no test. *Fix:* Add one parametrized ordering test and one infinite-input test. (confirmed from code)
- **F03** (A02) An infinite age scores as brand new. _safe_float turns every non-finite value into 0.0, so last_accessed_days_ago=+inf gets recency 1.0 and adjacency +inf gets 0.0. No production caller produces these values. *Fix:* Treat a +inf age as recency 0.0, or refuse non-finite inputs in CandidateData. (reproduced offline)
- **F04** (A09) Several tuning knobs cannot be set by anyone. RetrievalTuningConfig is built only from settings and by the bare default. The oracle, warden, contradiction, intent-lens, freshness-gate, spread and said-time switches, the oracle weights and the facet knobs are not passed by settings, so they are fixed in production, yet comments call them per-request or Recall Lab knobs. *Fix:* Reword the comments to say the default is fixed, and delete the knobs nothing needs. The facet knobs belong to #348. (confirmed from code)
- **F05** (A15) A trace does not show candidates dropped outside scoring. Rows removed by the time fence, by the counted-value rule or because CandidateData could not be built are not in the trace, and a row the warden refuses is traced as a ranked survivor. A reader cannot tell 'never found' from 'found and removed'. *Fix:* Record a dropped_by reason at each of those places. (confirmed from code)
- **F06** (A15) Trace rank and score are the formula's, not the returned ones. CandidateTrace.rank and final_score are taken before the rerank and frontier reorder, so with the default ranking they disagree with the returned results. The class docstring does not say so. *Fix:* Say it in the docstring, or add a returned rank. (confirmed from code)
- **F07** (A13) A comment calls the default settings 'all-off'. backend_runtime_data_ops_recall.py says that with no MENHIR_FRONTIER_* set recall takes the plain scoring path, but oracle ranking and the warden gate are on by default. MENHIR_FRONTIER_SHADOW also forces a trace, with an extra search, on every recall, which the comment does not say. *Fix:* Correct the comment and state the cost on the setting. (confirmed from code)
- **F08** (A12) Names of removed lanes remain. CandidateSource.CONTENT_VECTOR, FACT_EDGE and STRUCTURE and RetrievalScoreKind.FACT_EDGE_RRF are used only in the tables of retrieval_tuning.py and recall_policies.py. FACT_EDGE and STRUCTURE are exempt from the similarity floor, so a stray row with that source would skip it. No stored traces were found that need the names. *Fix:* Delete the four names and their table entries. (confirmed from code)
- Accepted (A06): Frozen trace types hold ordinary lists and dicts. They are copied when the trace is built and nothing changes them afterwards.

Not established:
- Nothing was run on a live Neo4j or FalkorDB for this review.
- recall_pipeline_run.py lines 410-1290 (building the candidates) were not read, so whether a duplicate uuid can reach scoring in production was not traced; scoring handles one.

## S3.2.2 Pinned cross-encoder rerank

Record `7fe13d9d-e24b-4e2d-bf98-e736cbd7516e`, replaces `217e7737-7945-4d2e-9d46-25cec3f2d278`. Confidence 76/100.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11.

Audit codes with findings: A01, A02, A04, A10, A11, A12, A13, A15.

- **F01** (A04) The hook waits for a rerank it has already given up on. After the 4 s rerank limit recall continues, but asyncio.run joins the worker thread before it returns, and the hook prints only after that. If model loading or scoring stalls, the whole hook output is late and the 8 s context limit does not hold. Reproduced with a 3 s scorer and a 0.2 s limit: asyncio.run took 3.02 s. With the real model on one 20-CPU desktop, load plus 50 long passages took about 1.4 s, so it needs a stalled or very slow machine. *Fix:* Run the hook's rerank in a daemon thread that cannot hold up the exit. (reproduced offline)
- **F02** (A15) Callers cannot see that reranking is off. While the model is downloading, after a failed pin, and after the third failed attempt (retries then stop until restart), recall uses the fallback order with no note. Only the server log says so. *Fix:* Show the rerank state (loaded, fetching, retrying, gave up and why) in the runtime status. (confirmed from code)
- **F03** (A12) evaluate_batch and RerankFailed are used only by tests. Recall calls score_batch and gives the executor a PrecomputedBatchOracle; nothing in src registers CrossEncoderRerankOracle with the executor. *Fix:* Delete both and their tests. (confirmed from code)
- **F04** (A13) Two comments still explain the code by Recall Lab. cross_encoder_rerank.py and core/bootstrap.py give a removed tool as the reason for the scoring queue and for clearing the model dir. The behaviour is still right. *Fix:* Reword both comments. (confirmed from code)
- **F05** (A11) Some rerank tests do not run the code they name. In test_c6_rerank_wiring.py the preload test calls asyncio.to_thread itself, another searches the source text for two strings, and the hook budget test compares two constants. The long-query test uses a tiny stand-in tokenizer; the pinned one is used only when MENHIR_TEST_RERANK_MODEL_DIR is set. *Fix:* Replace them with one test that runs the real startup path with a stub loader and checks the thread, and one that runs the hook timeout. (confirmed from code)
- **F06** (A02) Reranked results have no minimum relevance. Every reranked candidate with a finite score skips the similarity floor and none is dropped for a low score, so a query with no relevant memory can still return up to 7 results scored near 0. How often this happens was not measured. *Fix:* Needs the owner's decision: measure, then choose whether to add a cut-off. (confirmed from code)
- **F07** (A15) A repeated rerank failure is logged only once per process. warn_once remembers the full message for the life of the process, so a model that fails, recovers and fails the same way again is silent the second time, while messages that differ only in detail each add an entry. *Fix:* Key on the failure kind and limit by time. (confirmed from code)

Not established:
- The real model was run once on one 20-CPU desktop, on CPU only. No GPU, no download and no slower machine was tested.
- The pinned tokenizer's handling of a query over 512 tokens was not run.
- Not every overlap of a model fetch retry with a finishing fetch was modelled.
- Unconfirmed (A04): A stuck scoring call could block every later recall. Servers set no rerank time limit, and the scoring slot is held until the worker ends. No cause of a stuck ONNX call was found.
- Unconfirmed (A03): A failed GPU session could print to standard output. ONNX Runtime prints a message when it falls back to CPU while building a session, which in the hook would come before the JSON reply. It needs a GPU build whose CUDA setup raises; that was not reproduced.

## S3.2.3 Graph adjacency signal and recall reinforcement

Record `d3d836ab-fd97-492c-a2e3-72868ba84644`, replaces `c259973e-038d-4d78-832b-2e71a941f2f3`. Confidence 74/100.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11.

Audit codes with findings: A01, A07, A09, A11, A13.

- **F01** (A01) The shadow pass still lives in the adjacency module. _run_assertion_shadow belongs to S3.4 but is in recall_support_adjacency.py and calls the pipeline's private _resolve_intent. *Fix:* Move it to the S3.4 code and give it a public entry point. (confirmed from code)
- **F02** (A13) A docstring says the adjacency read drops unstamped links. adjacency_write_scope_cypher in namespace.py says so, but the read keeps an unstamped link whose two ends share a silo, on purpose. The namespace check after the last OPTIONAL MATCH in the read looks like a row filter but only limits that match. *Fix:* Correct the docstring and comment the check. Do not move or remove it. (confirmed from code)
- **F03** (A09) Memories removed later still affect their neighbours' ranking. Adjacency is computed before the time fence, so a memory then dropped as not yet valid or not yet known has already added weight to its neighbours and may have set the maximum. *Fix:* Needs the owner's decision because it changes ranking: compute adjacency after the fence. (confirmed from code)
- **F04** (A07) A failed adjacency read logs the full error message. The other failure paths in this file log only the class, status code and stack frames, because a database message can echo stored data. This one uses logger.exception. That a real driver message carries memory text was not shown. *Fix:* Use withheld_exc_info and the safe error code here too. (confirmed from code)
- **F05** (A11) The adjacency read's exclusions are tested only as text. Tests check that the query contains the retired, withheld, CANDIDATE, GONE, erase-marker and erase-fence clauses. None puts such a row in a database and checks that it stays out, and none covers an unstamped link inside one silo. *Fix:* Add one online test for both engines that seeds each excluded state. (confirmed from code)
- **F06** (A09) Links with an unreadable date are dropped without a count. Such a row is treated as invalid and skipped, but unlike other bad rows it is not counted or logged. *Fix:* Count it under its own reason. (reproduced offline)

Not established:
- Nothing was run on a live Neo4j or FalkorDB for this review; 59 tests that need a database were skipped.
- Whether a similarity-based RELATES_TO weight can be stored as 0, which is reported as a bad weight on each recall, was not checked.
- The FalkorDB version of complete_rehydration was not read.
- Unconfirmed (A10): The adjacency queries may not use an index. Neither the read's endpoints nor the reinforcement match names a label. The cost and the query plan were not measured.

## S3.2.4 Stale count-lead attribute relation

Record `73a4a21e-013e-4158-aca7-a86d1ac1e884`, replaces `ed2918f9-f1c2-4554-85b1-f4a88b04d87a`. Confidence 72/100.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11.

Audit codes with findings: A01, A04, A05, A07, A09, A11, A14, A15.

- **F01** (A05) A programming error in the newer-evidence check looks like a database failure. _newer_related catches every Exception, so a TypeError or KeyError is logged and makes every count lead advisory instead of failing visibly. *Fix:* Re-raise _PROGRAMMING_ERRORS, and let the enclosing lane do the same. (confirmed from code)
- **F02** (A14) Simple plural handling misses related names. stories becomes storie and glasses becomes glasse, so they never match story or glass. Words such as new, has and got count as nouns. The entry owns can never match. *Fix:* Handle -ies and -es, add the short filler words, and remove owns. (reproduced offline)
- **F03** (A09) An advisory count does not say why it is advisory. The verdict has no field for newer related evidence, and the audit log writes None both when the read failed and when the page was full. *Fix:* Add a reason to the verdict and separate the two causes in the audit log. (confirmed from code)
- **F04** (A11) The newer-evidence query is tested only as text. Tests check the query's wording for both engines; none stores assertions and runs it. *Fix:* Add one online test for both engines. (confirmed from code)
- **F05** (A01) The stale-lead switch can only be turned off by tests. stale_lead_demotion is fixed on and has no setting, but the field, the getattr and the off branch remain. *Fix:* Remove the switch, the branch and its test. (confirmed from code)
- **F06** (A09) Related evidence without a full timestamp is skipped silently. A newer related value whose date has no time, or is blank, cannot make a lead advisory and is not counted, while a lead with the same kind of date is made advisory. Whether stored data has such values was not checked. *Fix:* Log a count of skipped rows. (reproduced offline)
- **F07** (A07) Neighbouring reads log the full error message. The stale-lead read withholds the message because it can echo stored data, but the as-of, expiry, effective-tier and foundation reads in the same lane use logger.exception. That a real driver message carries memory text was not shown. *Fix:* Use withheld_exc_info in those handlers. (confirmed from code)

Not established:
- The newer-evidence query was read, not run, on either engine, and its cost was not measured.
- scalar_state_service.py and scalar_view_authority.py were not read.
- No test covers an ended count in a related slot making a lead advisory, which is intended.

## Unwired code

Checked at `c78c3c98a8`. Nothing was removed. The records below replace the ones named above; the findings are unchanged and keep their IDs.

### S3.2.1

Record `e8499fb1-97ae-4462-a0aa-75ee572a1a68`, replaces `8b8d013f-35a4-47a4-b7d0-afed2d6188e2`.

- UNWIRED, undecided: `domain/retrieval_trace_models.py#FacetShadowRow`, `domain/retrieval_trace_models.py#FacetShadowTrace`, `domain/retrieval_trace_models.py#FacetReaderUnavailableTrace`. Part of the facet lane. Its only production route is recall's facet pass, behind enable_facet_candidates and enable_facet_shadow. Both default to False, and no setting, environment variable, REST field or MCP argument sets them. Besides tests, only scripts/_measure_facet_generator.py uses the lane. Issue #348 decides whether the whole facet lane is kept or removed.

### S3.2.2

Record `1694cfd0-de71-4116-a11e-8274aafc1702`, replaces `7fe13d9d-e24b-4e2d-bf98-e736cbd7516e`.

Nothing found.

### S3.2.3

Record `233ba172-7c76-47be-8006-ca300b72fbf0`, replaces `d3d836ab-fd97-492c-a2e3-72868ba84644`.

- SUPERSEDED, remove: `infrastructure/consolidation_queries_maintenance.py#MaintenanceMixin.increment_edge_weight`. Recall reinforces edges with the batched increment_edge_weights. The only references to the single-edge version in src are the graph adapter wrapper, the repository interface and the FalkorDB override; nothing calls the wrapper. CF-75 replaced it with the batched version. Remove the wrapper, interface entry and FalkorDB override with it.

### S3.2.4

Record `cc57a1fa-c033-4554-9009-c54f735a90b7`, replaces `73a4a21e-013e-4158-aca7-a86d1ac1e884`.

Nothing found.
