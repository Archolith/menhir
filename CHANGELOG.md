## 2026-12-14 - Section audits P5: S3.2 ownership mapping

- Section-audit registry: new units S3.2.1 (relevance scoring and retrieval trace record), S3.2.2 (pinned cross-encoder rerank), S3.2.3 (graph adjacency signal and recall reinforcement) and S3.2.4 (stale count-lead attribute relation). 7 paths left `baseline.json` (631 to 624). Mapping only: no source behaviour changes. Known gaps are recorded in the invariants: #1285 (the trace marks every candidate as surviving the floor under rerank) and #1286 (dead `_DEFAULT_RECENCY_LAMBDA`, `context_node_ids` supplied by no caller).
- Left in the baseline with the units watching them where relevant: the mixed recall coordinators (`recall_pipeline_run.py`, `recall_pipeline_core.py`, `recall_support_frontier.py`, `recall_policies.py`, `recall_service.py`, `recall_support.py`), `domain/recall.py`, `domain/retrieval_tuning.py` and `infrastructure/memory_queries_provenance.py`. `services/stale_labeling.py` and `domain/git_staleness.py` stay for S5.3 and `domain/oracles.py` for S3.3. `tests/infrastructure/test_reranker_rate_limit.py` is not listed: it tests the Graphiti LLM reranker, not the cross-encoder.

## 2026-12-14 - Section audits P5: S3.1 ownership mapping

- Section-audit registry: new units S3.1.1 (entity hybrid search, BM25 plus cosine), S3.1.2 (opt-in facet candidate lane and rank fusion), S3.1.4 (source-memory episode lane and `recall_memories` compact bounding) and S3.1.5 (pending-episode injection and observation dedup). 10 paths left `baseline.json` (641 to 631). Mapping only: no source behaviour changes. S3.1.3 (file_context structural-neighbor injection) is not created: its only planned file, `services/recall_support_rehydration.py`, is already owned by S1.3.1, and a unit must own at least one file.
- Left in the baseline with the units watching them where relevant: the mixed recall modules (`recall_pipeline_run.py`, `recall_pipeline_core.py`, `recall_pipeline_history.py`, `recall_pipeline_notes.py`, `recall_pipeline.py`, `recall_support_frontier.py`, `recall_service.py`, `recall_support.py`, `recall_policies.py`, `api/routes_recall.py`, `retrieval_tuning.py`, `memory_queries_candidate.py`, the Falkor and Neo4j `memory_reads.py`, `recall_visibility.py`, `structural_memory.py`), `structural_expansion.py`, `structure_temporal.py`, `structural_anchoring.py` (S5.3) and `count_anchor_hint.py` (S3.5). `facet_derivation.py` stays with S3.6.1. Known gaps are recorded in the invariants: #1281 (isolated-lane fallback maps the default silo to all groups; the facet query has no namespace filter).

## 2026-12-14 - Section audits P5: S2.1 ownership mapping

- Section-audit registry: new units S2.1.1 (row extraction, parsing, prompt and canonicalization), S2.1.2 (source-grounding guards, hedged/approximate abstention, temporal disposition), S2.1.3 (K-sample gate), S2.1.4 (perception coordinator and public facades), S2.1.5 (subject binding and assertion construction) and S2.1.6 (compositional scalar identity, unwired). 20 paths left `baseline.json` (661 to 641). Mapping only: no source behaviour changes.
- Left in the baseline with the units watching them where relevant: `domain/truth/assertion_spans.py` (admission-gate splitter, S4.1), `services/assertion_pipeline.py` (S3.4), `domain/count_anchor_hint.py` (S3.1), `services/occurrence_event_time.py` and `services/grounded_event_time.py` (S3.6) and `services/seam_types.py` (cross-cutting). `typed_scalar_persistence.py` stays with S2.2.3. S2.1.6 is research code with no production caller and records the grep. The other unwired research modules (`research_scalar_*`, `scalar_dependency_evidence*`, `typed_scalar_proposer_reviewer.py`) stay in the baseline until placement of unwired code is decided.

## 2026-12-14 - Section audits P5: S2.2 ownership mapping

- Section-audit registry: new units S2.2.1 (typed assertion model and store), S2.2.2 (scalar fold, history and fold algebra), S2.2.3 (ScalarState/History rebuild, reconcile and repair service), S2.2.4 (consolidation pass), S2.2.5 (counting consolidation), S2.2.6 (View write core and evidence provenance), S2.2.7 (scalar View write and read), S2.2.8 (View projection repair), S2.2.9 (generic projection framework and lifecycle) and S2.2.10 (projection and realization coverage, scalar projection adapter). 84 paths left `baseline.json` (745 to 661). Mapping only: no source behaviour changes.
- Left in the baseline with the units watching them: `infrastructure/consolidation_audit.py`, `extensions.py`, `cli/ingest_apply.py`, `turn_evidence_repository_core.py`, the mixed Falkor modules (`repairs_and_bindings.py`, `lifecycle_and_repairs.py`, `publication_and_counting.py`, `turn_evidence.py`, `fences_factories.py`, `factories.py`), `neo4j_backend/projections.py`, the `memory_graph_adapter_*` facades and the typed-scalar perception, timeline and snapshot modules. Known gaps are recorded in the invariants: #1276 (stale view-projection-repair header), #1277 (`suppressible_provenance` namespace spelling) and #1278 (fold-algebra, coverage and projection-evaluation code with no production caller).

## 2026-12-14 - Section audits P5: S1.1 ownership mapping

- Section-audit registry: new units S1.1.1 (episode and document write intake with size bounds), S1.1.2 (TurnEvidence capture and episode admission), S1.1.3 (secret scrubbing, scanning and blocking), S1.1.4 (snapshot sync client), S1.1.5 (snapshot receive and staging) and S1.1.6 (snapshot extraction and promotion). 43 paths left `baseline.json` (788 to 745). Mapping only: no source behaviour changes.
- Left in the baseline with the units watching them: `core/ingest_guard.py` and `core/backend_runtime_data_ops_ingest.py` (generic filesystem containment, S5.1), `api/routes_support_context.py` (mixed models, S6.1), `cli/hook.py`, the mixed S7.1 evidence and graph-write modules, the admission-gate modules and the ADR 0011 offline migration tooling. Known gaps are recorded in the invariants: #1273 (turn evidence fetch ignores namespace), #1274 (`TurnEvidenceRequest` unbounded) and #1275 (`_belief_commit_context` has no production caller).

## 2026-12-14 - Section audits P5: S6.2 ownership mapping

- Section-audit registry: new units S6.2.1 (request authentication and credential tiers), S6.2.2 (client policy and per-client restrictions), S6.2.3 (embedded OAuth 2.1 authorization-server flows), S6.2.4 (OAuth token verification, keys and stores) and S6.2.5 (namespace pin and isolation). 45 paths left `baseline.json` (833 to 788). Mapping only: no source behaviour changes.
- `mcp/service_access.py`, `api/routes_handlers.py` and `operator_diagnostics.py` stay in the baseline (mixed identity/backend-URL content, S6.1 and S6.3); the units watch them. Known gaps are recorded in the invariants: #1268 (REST mint lacks the declared-client rule) and #1269 (unlisted backend operations default to readonly).

## 2026-12-14 - Section audits P5: S1.2 ownership mapping

- Section-audit registry: new units S1.2.1 (enrichment queue, claims, leases, operator tools), S1.2.2 (pipeline steps), S1.2.3 (failure classification, retry, budgets), S1.2.4 (combined-extraction policy), S1.2.5 (edge invalidation guard), S1.2.6 (canonical self binding) and S1.2.7 (protocol-2 publish fence). 49 paths left `baseline.json` (882 to 833). Mapping only: no source behaviour changes.
- `enrichment_steps_failure.py` and `episode_lifecycle_evidence.py` stay in the baseline: their dominant content (Graphiti dispatch with receipt; evidence-projection minting) does not match the planned unit.

## 2026-12-14 - Section audits P5: S2.3 ownership mapping

- Section-audit registry: S2.3.1 additionally owns `verifier_repository.py`; new units S2.3.2 (anchored-time resolution and placement), S2.3.3 (blind attach check), S2.3.4 (contract persistence and world-end stamp), S2.3.5 (experience counters and Metric write saga) and S2.3.6 (view-reachability probe). 25 paths left `baseline.json` (907 to 882). Mapping only: no source behaviour changes.
- Ownership rule recorded under S6.4 in `work-sections.md`: S6.4 owns the generic saga framework; a saga's domain-specific write and reconcile modules belong to the unit whose data they write.

## 2026-12-14 - Section audits P5: S3.6 ownership mapping

- Section-audit registry: S3.6.1 now owns `scalar_view_suppression.py`, `temporal_intent.py` and `temporal_lexicon.py` (invariants I8-I11, three more tests); new units S3.6.2 (authority lane gating and freshness demotion) and S3.6.3 (scalar View contributor drill-down). 7 paths left `baseline.json` (914 to 907). Mapping only: no source behaviour changes.
- Ownership decision order gains rule 6: a parent's Scope text in `work-sections.md` prevails over rule 1, and its Code anchors never assign ownership.

## 2026-12-14 - Section audits P5: S1.3 ownership mapping

- Section-audit registry: new units S1.3.1 (decay, compression, rehydration), S1.3.2 (retention flags, bootstrap pins, retire/restore), S1.3.3 (erasure coordination, namespace erase) and S1.3.4 (erasure fences, subjects, read veto). S1.3.5 additionally owns `memory_queries_rederive.py` and `memory_queries_derived.py`, and `tests/test_erasure_veto.py` moved to S1.3.4. 38 paths left `baseline.json` (952 to 914). Mapping only: no source behaviour changes.
- MCP tool modules are owned by the unit of the operation they expose (recorded in `work-sections.md` under S6.1 and as rule 5 of the plan's ownership decision order).
