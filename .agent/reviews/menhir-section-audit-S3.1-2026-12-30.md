# Section audit: S3.1 (entity search, facets, source memories, waiting memories, keyword ranking)

Reviewed at `96f592415ef5a903a9de39734241349ebe90f36f` on 2026-12-30. Five units, all 18 audit codes.

Result: no open P1 or P2. 37 open P3 findings and 3 unconfirmed observations. One P2 was found and is fixed: memories still being processed were picked by any shared word and put ahead of ranked results (PR #1889).

Old findings: fixed or rejected ones are closed by the new records. Where only part of an old finding is left, the old ID is closed and the remainder has a new ID.

Nothing was run on a live database for S3.1.1, S3.1.2, S3.1.4 and S3.1.6. S3.1.5 was run on Neo4j and FalkorDB.

## S3.1.1 Entity hybrid search (BM25 + cosine)

Record `7fef3e22-fc54-4a09-bba2-5be9cd4009c2`, replaces `66ab5232-ee29-4559-b6eb-cf3e57663100`. Confidence 85/100.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13.

Changed after the lane read them, reviewed in PR #1889: `src/menhir/domain/retrieval_tuning.py`, `src/menhir/infrastructure/episode_lifecycle_self.py`, `src/menhir/services/recall_pipeline_run.py`, `src/menhir/services/recall_service.py`.

Audit codes with findings: A02, A06, A08, A09, A10, A11, A14, A15.

- **F01** (A06) Sharpness counts retired, GONE and superseded entities. count_similar_by_cosine (src/menhir/infrastructure/graphiti_client_search.py) relies on the admission read, which does not test freshness or memory_retired, so rows recall would hide still count as neighbours. *Fix:* Test freshness and memory_retired in the count's admission. (confirmed from code)
- **F02** (A09) Raw search() skips the admission checks and has no caller. GraphitiClient.search (src/menhir/infrastructure/graphiti_client_search.py) returns Graphiti's results without the admission read. No production caller was found. *Fix:* Delete it. (confirmed from code)
- **F03** (A15) Every count failure is logged as 'cosine index unavailable'. count_similar_by_cosine (src/menhir/infrastructure/graphiti_client_search.py) logs the same cause for a timeout, a breaker refusal and a dimension mismatch. *Fix:* Name the cause that was detected. (confirmed from code)
- **F04** (A14) Code-index rows take candidate slots before they are refused. File, folder and symbol rows are :Entity with the default silo's group_id. The entity keyword lane (src/menhir/infrastructure/graphiti_keyword_search.py) ranks them, and the admission read refuses them only after the cut, so an unscoped or default recall can start from fewer memories. On a production copy with 43,718 code rows and 16,426 memories, code rows took 16 of 1000 places in the fused top 50 for unscoped recall (worst search 8%) and 50 of 2000 for default (worst 18%); named namespaces are not affected. A project-heavy database with few memories is hit harder: offline, a one-word query with embeddings down returned no memory. *Fix:* Add non_structural_memory_cypher to the entity lane's required conditions, after checking that entity resolution on ingest wants the same. This changes ranking and needs the owner's approval. (offline repro, measured on a production copy)
- **F05** (A08) A lost keyword lane is not reported. When the fused search fails and the isolated BM25 lane fails too, _search_scored_isolated (src/menhir/infrastructure/graphiti_client_search.py) returns a plain list. Recall adds no note, and single-lane scores fall under the 0.15 floor from rank 7. *Fix:* Record the failed lane and add a note, as for a lost cosine lane. (offline repro)
- **F06** (A10) A failed vector lane leaves the keyword search running. Graphiti's gather does not cancel the sibling, so the first keyword search keeps one of four slots while src/menhir/infrastructure/graphiti_client_search.py starts a second. *Fix:* Cancel siblings in the fork, or run both lanes through _run_lanes. (confirmed from code)
- **F07** (A08) The isolated vector lane embeds a different text for a multi-line query. The fused search replaces newlines with spaces before embedding; search_ranked_by_method (src/menhir/infrastructure/graphiti_client_search.py) embeds the raw query. The retry misses the cache, pays again and can rank differently. *Fix:* Apply the same replacement in the lane. (offline repro)
- **F08** (A15) A rejected embedding key is logged at INFO. Any OpenAI or HTTP error attributed to the embed breaker counts as a provider outage (src/menhir/infrastructure/graphiti_client_search.py), including a 400 or 401 that never opens the breaker. *Fix:* Log at WARNING with the error class when the error does not trip the breaker. (confirmed from code)
- **F09** (A08) Correlation treats a keyword-only search as a complete one. scan_node (src/menhir/services/correlation_service_checks.py) ignores KeywordOnlyEntityHits, so during an embedding outage a memory is marked checked with no semantic comparison. *Fix:* Count such scans as partial. (confirmed from code)

Not established:
- Nothing was run on a live Neo4j or FalkorDB for this review; engine agreement rests on reading the queries.
- graphiti_request_log.py (watched) was not read.
- Unconfirmed (X02): default correlation misses rows stored with group_id 'default'. namespace_to_group_ids('default') is [''], while recall reads both spellings. Current writers store ''. Whether any release wrote such entities was not established.
- Unconfirmed (X01): assertion search returns too few rows. Rows with an unreadable valid_at are dropped after LIMIT (src/menhir/infrastructure/memory_queries_candidate.py).
- Unconfirmed (A15): a blank query with trace on pays for an embedding. The fused search returns nothing for a blank query, but the trace call embeds it (src/menhir/services/recall_pipeline_run.py, src/menhir/infrastructure/graphiti_client_search.py).

## S3.1.2 Facet candidate lane and rank fusion (opt-in shadow slice)

Record `1a8df0ad-f060-4f7a-8515-fcd01c5116b8`, replaces `95db00ee-1d97-4703-a692-22ae39b6b1dc`. Confidence 68/100.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12.

Changed after the lane read them, reviewed in PR #1889: `src/menhir/core/backend_runtime_data_ops_recall.py`, `src/menhir/domain/retrieval_tuning.py`, `src/menhir/services/recall_pipeline_run.py`, `tests/test_hybrid_retrieval.py`.

Audit codes with findings: A01, A02, A03, A06, A10, A11, A13, A14, X01, X03.

- **F01** (A01) No setting can turn the facet lane on. enable_facet_candidates, enable_facet_shadow and facet_weight have no environment variable, REST field or MCP argument, and Recall Lab, the only surface that set them, was removed. The findings below are therefore in code no deployment can reach. Whether to keep the lane is #348. *Fix:* Decide #348. (confirmed from code)
- **F02** (A10) Active plus shadow can run the facet query twice. The shadow pass reuses the active trace but queries again for candidates added to the pool afterwards (src/menhir/services/recall_pipeline_run.py). *Fix:* Accept, or query the full pool once. (confirmed from code)
- **F03** (A11) Missing facet tests. No test covers ties at score zero, weak topical keys, a match that lowers a score, date suffixes and offsets, or pool members recall later refuses. *Fix:* Add them with the fixes. (confirmed from code)
- **F04** (A14) Weak keys admit unrelated memories and ties fall to uuid order. 'actor' and 'belief_bucket' count as topical in MemoryFacetIndex.candidates (src/menhir/domain/facets.py), so a first-person query matches every first-person memory at score 0 and the lane's rank is the uuid order. *Fix:* Drop rows without convergence or evidence overlap, or stop those keys from admitting. (offline repro)
- **F05** (A02) A facet match can lower a hit's score. Matched rows take the fused score and unmatched ones keep the raw score (src/menhir/services/recall_pipeline_run.py); the top base hit fell below an unmatched neighbour. *Fix:* Use the larger of the two scores. (offline repro)
- **F06** (A06) Memories recall later refuses still take facet ranks. The lane runs before _memory_admitted (src/menhir/services/recall_pipeline_run.py). Only ranks shift; no content is shown. *Fix:* Admit pool members before the lane. (confirmed from code)
- **F07** (X03) Facet times are compared as text. _time_compatible (src/menhir/domain/facets.py) compares raw strings, so a same-day fact, a space instead of 'T', or an offset compares wrongly. FacetInputs.superseded, invalid_at and expired_at are never read. *Fix:* Parse both sides with parse_iso8601; use or delete the fields. (offline repro)
- **F08** (A13) Facet comments describe surfaces that no longer exist. src/menhir/domain/retrieval_tuning.py names Recall Lab and an opt-in; src/menhir/domain/facet_candidate_source.py says there is no recall wiring. *Fix:* Say 'in-process only'. (confirmed from code)
- **F09** (A02) project ignores anchors without a project. src/menhir/infrastructure/facet_graph_reader.py drops empty anchor projects before checking that all agree. *Fix:* Require every anchor to agree. (confirmed from code)

Not established:
- The facet query was not run on FalkorDB, so engine agreement is unproven here.
- recall_pipeline_run.py and several watched files were read only in part.
- Whether archolith-bench uses the lane was not checked.

## S3.1.4 Source-memory episode lane and recall_memories compact bounding

Record `ab16ddd3-5d70-4d24-8a6d-50bf340f2f7f`, replaces `b34d20f0-651f-4202-9123-9a2b8db803e8`. Confidence 85/100.

Old findings closed: F01, F02, F03, F04, F06, F07, F08, F09, F10, F11, F12, F13, F14. Still open unchanged: F05.

Changed after the lane read them, reviewed in PR #1889: `src/menhir/core/backend_client_ops_recall.py`, `src/menhir/core/backend_runtime_data_ops_recall.py`, `src/menhir/domain/episode_nodes.py`, `src/menhir/domain/recall.py`, `src/menhir/domain/retrieval_tuning.py`, `src/menhir/mcp/tools/recall/recall_memories.py`, `src/menhir/services/recall_pipeline_run.py`, `tests/test_s3_r2_defensive_reads.py`, `tests/test_source_memory_source_filter.py`.

Audit codes with findings: A06, A08, A11, A13.

- **b34d20f0/F05** (A08) Session neighbours leave out FAILED memories that the search admits. Both engines exclude FAILED in the neighbour read (src/menhir/infrastructure/memory_queries_episode_search.py, src/menhir/infrastructure/falkor/queries.py), while the search admits it on purpose (#662). The docstring says the predicates are the same. *Fix:* Admit FAILED, or state the reason in the docstring. (confirmed from code)
- **F01** (A06) Session neighbours are ordered by load time, not by when they were said. The neighbour read orders by created_at first, the search and display by reference_time first (src/menhir/infrastructure/memory_queries_episode_search.py). For history loaded out of order, the 'adjacent' turn is the wrong one. *Fix:* Order by reference_time first. (confirmed from code)
- **F02** (A08) The FalkorDB mixed-dimension fallback does not round scores. _cosine_similarity_py (src/menhir/infrastructure/memory_queries_episode_search.py) returns an unrounded value, while both engines round to 6 decimals so that near-ties fall to the newer row. The fact search fallback (src/menhir/infrastructure/memory_queries_candidate.py) uses the same helper and is the reachable case. A near-tie can swap, or change at the limit. *Fix:* Round to 6 decimals in _cosine_similarity_py. (offline repro of the ordering)
- **F03** (A13) The recall_memories description leaves out the extra neighbours. It says at most 5 source memories; session neighbours come on top of that (src/menhir/mcp/tools/recall/recall_memories.py). *Fix:* Add half a sentence. (confirmed from code)
- **F04** (A11) No test takes the neighbour flag through REST or MCP. is_session_neighbor is tested only in the lane builder and the compact helper. *Fix:* Extend one route test and one tool test. (confirmed from code)

Not established:
- Nothing was run on a live Neo4j or FalkorDB for this review; the mixed-dimension fallback was not reached on a real FalkorDB.
- query_privacy.py, structural_memory.py, embedding_identity.py and memory_queries_core.py (watched) were not opened.
- Latency and answer quality were not measured.

## S3.1.5 Still-processing note, observation dedup and node admission

Record `de996040-3ffc-488a-87d1-a5d3fcdd7f01`, replaces `7d64c8bb-cd77-4b18-b8e6-924e44fcc89b`. Confidence 85/100.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13.

Changed after the lane read them, reviewed in PR #1889: `src/menhir/core/backend_runtime_data_ops_recall.py`, `src/menhir/domain/episode_nodes.py`, `src/menhir/domain/retrieval_tuning.py`, `src/menhir/infrastructure/episode_lifecycle_core.py`, `src/menhir/infrastructure/episode_lifecycle_processing.py`, `src/menhir/infrastructure/episode_lifecycle_self.py`, `src/menhir/mcp/tools/recall/recall_context_memories.py`, `src/menhir/mcp/tools/recall/recall_memories.py`, `src/menhir/services/recall_pipeline_run.py`, `src/menhir/services/recall_support_pending.py`, `tests/infrastructure/test_cf75_batched_recall_round_trips.py`, `tests/infrastructure/test_recall_visibility_engine_parity.py`, `tests/services/test_cf206_pending_wait_error_split.py`, `tests/test_pending_episode_namespace_isolation.py`, `tests/test_pending_episode_queue_fence.py`, `tests/test_recall_pending_note.py`, `tests/test_recall_service.py`, `tests/test_s3_r2_defensive_reads.py`.

Audit codes with findings: none.

No open findings.

Not established:
- The cost of the count while many memories are waiting on a large graph was not measured. With none waiting, on a copy of a production database, each query took about 2-3 ms, or about 40 ms for the default namespace.
- How each lane labels a future-dated assertion was not traced to the end.

## S3.1.6 Keyword search and ranking

Record `7df97e05-47a9-423e-accd-bd03dba93836`, first review. Confidence 82/100.

Changed after the lane read them, reviewed in PR #1889: `src/menhir/infrastructure/schema.py`, `src/menhir/services/recall_pipeline_run.py`.

Audit codes with findings: A02, A04, A05, A06, A08, A09, A10, A11, A13, A15, X01.

- **F01** (A02) A stop word beside punctuation does not select an entity. For 'IT policy' the filter (src/menhir/infrastructure/graphiti_keyword_search.py) tests 'it' only between spaces or at a field's ends, so 'IT Security' is found and 'IT-Security' or 'Helpdesk (IT)' is not, unless another word selects the row. Both databases agree. changelog.d/2026-12-29-keyword-ranking-real-text.md says filler words also find rows. *Fix:* Correct the changelog and comment, or select with CONTAINS and let rank drop the false hits. (offline repro)
- **F02** (A05) A failed row count fails the search although a usable set is in memory. KeywordStatistics.get (src/menhir/infrastructure/keyword_statistics.py) reads the row count first, with no time limit and no fallback. *Fix:* Limit the read and serve the held set when it fails. (offline repro)
- **F03** (A05) With no set, every search starts another full build after a failure. The pause after a failure applies only when a set exists (src/menhir/infrastructure/keyword_statistics.py). *Fix:* Raise at once during the pause. (offline repro)
- **F04** (A10) A stale small lane can hold a search for 60 s per page. Up to 5000 rows the search waits for the rebuild and uses the old set only when it fails (src/menhir/infrastructure/keyword_statistics.py). *Fix:* Wait briefly, then serve the old set. (offline repro)
- **F05** (A04) A search after close() starts a new build. There is no closed state, and the final gather has no time limit (src/menhir/infrastructure/keyword_statistics.py). It needs a search during shutdown. *Fix:* Add a closed flag and a limit. (offline repro)
- **F06** (A05) If the entity warm-up fails, the fact lane is not warmed. warm (src/menhir/infrastructure/keyword_statistics.py) stops at the first error. *Fix:* Try each lane, then raise the first error. (confirmed from code)
- Accepted (X02): Scores show how common a word is in other namespaces (accepted). Counts cover the whole database, as Neo4j's own index does. No text or uuid is exposed, and src/menhir/domain/namespace.py says namespaces are not a privacy boundary.
- **F07** (X01) Counts of erased words can stay for a while. Only a word hash and a number remain, in memory, until a search finds the set stale. Erased rows themselves are not returned. The invariant now says so. *Fix:* Optionally drop the sets when an erase completes. (offline repro)
- **F08** (A10) Every candidate's text is read and ranked, and stop words more than double that. The candidate query has no limit (src/menhir/infrastructure/graphiti_keyword_search.py). Ranking alone took 0.27 s for 14,000 synthetic entities and 1.29 s for 68,000, against 0.13 s and 0.55 s without stop words. The changelog's search times predate stop words. *Fix:* Measure on a real copy and update the changelog. (offline benchmark)
- **F09** (A10) Fast growth rebuilds the counts again and again. A change of more than 1% makes the set stale with no minimum interval (src/menhir/infrastructure/keyword_statistics.py). *Fix:* Apply a minimum age to that rule too. (confirmed from code)
- **F10** (A04) A cancelled search frees its slot while its ranking still runs. Eight rankings ran at once with a limit of four (src/menhir/infrastructure/graphiti_keyword_search.py). *Fix:* Hold the slot until the thread ends. (offline repro)
- **F11** (A15) A failing telemetry count fails the search when a sink is installed. Nothing in src installs a sink (src/menhir/infrastructure/graphiti_keyword_search.py). *Fix:* Catch the error and record an unknown total. (offline repro)
- **F12** (A11) Keyword search test gaps. Not covered: lower-casing of characters above U+FFFF on the live databases, the real warm and close operations, a stop word beside punctuation, a failing row count, a search after close(), and long texts in the live score comparison. *Fix:* Extend the tests with the fixes. (confirmed from code)
- **F13** (A13) Full-text indexes are still built, and comments say they are used. No Menhir query reads them (src/menhir/infrastructure/schema.py, falkor_schema.py), but comments there, in view_models_core.py and in graphiti_candidate_capture.py say so. *Fix:* Correct the comments; decide separately whether to drop the indexes. (confirmed from code)
- **F14** (A06) Small inaccuracies with damaged or shared uuids, and late fact filters. Rows with a shared, null or empty uuid can be missing from the word counts (src/menhir/infrastructure/keyword_statistics.py); a duplicated uuid returns whichever row the database gives first; the fact lane applies endpoint filters after reading all facts of the group (src/menhir/infrastructure/graphiti_keyword_search.py). *Fix:* Move the endpoint filter into the first match; accept the rest. (offline repro for the counts, otherwise from code)

Not established:
- The live keyword parity test was not run for this review; engine agreement rests on reading the queries.
- Database time, transfer and query plans were not measured.
- Which settings turn a candidate capture on was not traced.

## Unwired code

Checked at `c78c3c98a8`. Nothing was removed. The records below replace the ones named above; the findings are unchanged and keep their IDs.

### S3.1.1

Record `6ef6224e-6902-4429-8504-1465492c7b65`, replaces `7fef3e22-fc54-4a09-bba2-5be9cd4009c2`.

- TEST_ONLY, remove: `infrastructure/graphiti_client_search.py#SearchMixin.search`. Searched src, scripts and tests for calls on the client. Only tests/test_degraded_startup.py calls it; recall uses search_scored and search_ranked_by_method. It returns results without the admission checks, so a new caller would bypass them. See finding F02.
- TEST_ONLY, remove: `infrastructure/memory_queries_candidate.py#CandidateHydrationMixin.fetch_assertion_candidate_metadata`. The only references in src are pass-through wrappers: the graph adapter, the backend interface and the Neo4j and FalkorDB backends. No service, route or tool calls the adapter method; only tests do. Recall builds observation candidates from the rows search_assertion_embeddings returns, so this second read is not needed. Remove the wrappers with it.

### S3.1.2

Record `1a20f001-fe19-4dce-977e-0cf52b2ea4c7`, replaces `1a8df0ad-f060-4f7a-8515-fcd01c5116b8`.

- UNWIRED, undecided: `domain/facets.py#MemoryFacetSet`, `domain/facets.py#FacetedMemory`, `domain/facets.py#FacetedQuery`, `domain/facets.py#MemoryFacetIndex`, `domain/facets.py#MeetPointWeights`, `domain/facets.py#MeetPointExplanation`, `domain/facets.py#MeetPointReranker`, `domain/facet_candidate_source.py#FacetInputs`, `domain/facet_candidate_source.py#FacetGraphReader`, `domain/facet_candidate_source.py#FacetCandidateSource`, `domain/facet_derivation.py#derive_facets`, `infrastructure/facet_graph_reader.py#Neo4jFacetGraphReader`, `services/hybrid_retrieval.py#HybridCandidate`, `services/hybrid_retrieval.py#FusionLane`, `services/hybrid_retrieval.py#weighted_rrf_multi`. Part of the facet lane. Its only production route is recall's facet pass, behind enable_facet_candidates and enable_facet_shadow. Both default to False, and no setting, environment variable, REST field or MCP argument sets them. Besides tests, only scripts/_measure_facet_generator.py uses the lane. Issue #348 decides whether the whole facet lane is kept or removed.

### S3.1.4

Record `45aafe53-b110-4bc0-941d-d699cdc4e185`, replaces `ab16ddd3-5d70-4d24-8a6d-50bf340f2f7f`.

Nothing found.

### S3.1.5

Record `16c340e0-ab43-4bde-981f-e9eb4bab2c42`, replaces `de996040-3ffc-488a-87d1-a5d3fcdd7f01`.

Nothing found.

### S3.1.6

Record `58a4f463-9b07-4c44-b00e-a9d4694ea702`, replaces `7df97e05-47a9-423e-accd-bd03dba93836`.

- TEST_ONLY, keep: `infrastructure/search_step_records.py#set_search_step_sink`. Only tests install a sink. No setting, environment variable or endpoint does, so production records no search steps. The tests that compare search on Neo4j and FalkorDB step by step depend on it.
