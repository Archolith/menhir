# Default-off shipped features — activation ledger

**Purpose.** A single place to track features that are **code-complete and shipped but default-off**,
so activation is a deliberate decision, not a rediscovery. A plan being archived as "code-complete"
does NOT mean its feature is live. This ledger is the bridge between "built" and "on". Sections
below the active table are dated records of each decision; `src/menhir/config/feature_flags.py` is
the authority for current defaults.

The governing rollout decision is
[ADR 0007](adr/0007-evidence-gated-default-off-feature-activation.md).

**Rule of thumb.** Default-off-but-working stays out of production behavior until a per-deployment
flag is set (or a bench lift verdict flips the default). Enabling any of these is an owner decision.

**Maintenance.** When a new default-off feature ships, add a row. When one is activated by default
(flag flips to `True` or the gate is removed), move it to the "Activated" section with the date.
A feature with no supported way to turn it on goes in "Unwired features" instead, in the same PR that
adds, finds or unwires it (owner rule, 2026-12-31).

---

## Active default-off features

Anchor for the flags: `src/menhir/config/feature_flags.py`. Auth, deployment and benchmark switches
that are off by default (OAuth, client tokens, benchmark mode and similar) are configuration rather
than experiments and are not listed.

| Feature | Flag / env | Status | Source plan |
|---|---|---|---|
| Project observation staging | `MENHIR_SNAPSHOT_RECEIVE_MODE=receive` | Operator only. Enables both the legacy archive tools and the separate metadata tools. Stages and validates observations without publication. | [Remote project ingest](plans/menhir-mcp-snapshot-ingest-2026-09-16.md) |
| Shadow pass (observe-only oracle/warden trace) | `frontier_shadow` / `MENHIR_FRONTIER_SHADOW` | observe-only | oracle stack |
| Graphiti replay capture | `graphiti_replay_capture` / `MENHIR_GRAPHITI_REPLAY_CAPTURE` | off since 2026-12-01; evaluation support, changes how extraction scans candidates | #469, #1117 |
| Scalar evaluation receipts | `personal_memory_scalar_evaluation_receipts_enabled` / `MENHIR_PERSONAL_MEMORY_SCALAR_EVALUATION_RECEIPTS_ENABLED` | off since 2026-11-30; stamps turns the scalar lane has read, no extra model calls | #469, #1104 |
| Typed entity extraction | `entity_types_mode` / `MENHIR_ENTITY_TYPES` | `off` since 2026-12-09 | #1472 |
| Mention surfaces | `entity_mention_surfaces_mode` / `MENHIR_ENTITY_MENTION_SURFACES` | `off` since 2026-12-10 | #1472 |
| Fact ended-by (Neo4j only) | `fact_ended_by_mode` / `MENHIR_FACT_ENDED_BY` | `off` since 2026-12-10 | #1472 |
| Subject relation binding | `subject_relation_binding_mode` / `MENHIR_SUBJECT_RELATION_BINDING` | `off` since 2026-12-19; needs mention surfaces | #1472 |
| Identity match | `identity_match_mode` / `MENHIR_IDENTITY_MATCH` | `off` since 2026-12-20; needs typed entities and mention surfaces | #1472 |
| Entity profile recall | `entity_profile_recall_enabled` / `MENHIR_ENTITY_PROFILE_RECALL` | off since 2026-12-21; needs typed entities | #1472 |
| Same-session window around the top source memory | `frontier_source_memory_session_window` / `MENHIR_FRONTIER_SOURCE_MEMORY_SESSION_WINDOW` | `0` (off) since 2026-11-27 | #1057, #1061 |
| Verifier sync | `verifier_sync_enabled` / `MENHIR_VERIFIER_SYNC_ENABLED` | opt-in; see "Warden profiles" below | — |
| Consolidation audit | `personal_memory_consolidation_audit_enabled` / `MENHIR_PERSONAL_MEMORY_CONSOLIDATION_AUDIT_ENABLED` | opt-in diagnostics | — |
| Recall audit | `personal_memory_recall_audit_enabled` / `MENHIR_PERSONAL_MEMORY_RECALL_AUDIT_ENABLED` | opt-in diagnostics | — |
| Hiding a memory whose value was replaced, on a "now" question | `HIDE_REPLACED_MEMORIES` in `src/menhir/domain/scalar_view_suppression.py` (a constant, no env) | off since 2026-12-24 by owner decision, which reverses the default kept in #568; kept until a reader test decides whether to delete it | #1672 |
| Automatic deletion (TTL sweep, decay, orphan episodes) | `auto_delete_mode` / `MENHIR_AUTO_DELETE_MODE` | `off`; `propose` records `delete_proposal` rows; `on` deletes | — |

## Unwired features

Code that is built and tested, but that no setting, MCP tool, REST request or CLI command can turn on.
Being listed here is not a plan to remove it. Before removing or wiring in any of these, ask the owner.

This list comes from the audits of section 3 (recall), finished 2026-12-30, and section 4 (candidates,
conflicts, todos, work artifacts, merge and split), finished 2026-12-31. Other sections are added as their
audits confirm entries. Small unused helpers are not listed here: they are in the `unwired_code` field of
each unit's audit record, and `python -m scripts.section_audit report --format markdown` lists them all.
Paths are under `src/menhir/`.

| Feature | Where | What it would do | What is missing | Status |
|---|---|---|---|---|
| Facet candidates and facet shadow | `domain/facets.py`, `domain/facet_candidate_source.py`, `domain/facet_derivation.py`, `infrastructure/facet_graph_reader.py`, `services/hybrid_retrieval.py`; `enable_facet_candidates` and `enable_facet_shadow` in `domain/retrieval_tuning.py` | Finds and ranks memories by shared attributes such as file, symbol, project or operation | `Settings.retrieval_tuning()` never sets either option, so only Python code that passes its own `RetrievalTuningConfig` can use it (tests) | Kept, owner decision 2026-12-31. Not measured for a default (#348) |
| Retrieval exhaustion guard | `domain/exhaustion.py`, `ExhaustionWarden` in `domain/warden.py` | Lowers a memory that is recalled again and again in a session with no progress | Per-session retrieval counters do not exist | Undecided (#1289) |
| Self-reinforcement guards | `domain/self_reinforcement.py` (`resolve_touch`, `durable_heat_allowed`, `has_external_anchor`, `is_synthetic_only`, `within_meta_depth_budget`) | Stops recall from strengthening a memory only because it was recalled, or because agents repeated it | Nothing calls the guards. Other parts of the module are in use | Undecided |
| Evidence oracle | `EvidenceOracle` in `services/retrieval_oracles.py` | Scores how well a memory's source is anchored outside the agent | Left out of the default oracles on purpose, and its family has zero weight | Kept as a diagnostic |
| Date filters for facts | `matches_query`, `is_valid_at`, `was_known_at` in `domain/temporal.py` | Keeps only facts true, or known, at a given date | Recall uses its own date rules instead | Undecided |
| World-time ordering and labels | `order_by_world_time`, `world_time_key`, `format_temporal_provenance` in `domain/temporal.py` | Orders facts by when they happened and shows happened and learned dates separately | No caller; depends on the timeline plan | Undecided |
| Fact-level candidate lookup | `fetch_candidate_fact_edges` in `infrastructure/memory_queries_provenance.py` | Returns each fact's own id, so context could pick single facts rather than whole entities | The context composition plan it belongs to is archived | Undecided |
| Belief scorer | `BeliefScorer`, `currentness_bucket`, `build_intent_aware_packet` and `QueryIntent.CONFLICT` in `domain/belief.py` | Scores how far a memory can be believed and sorts memories by how current they are for the question | No caller in `src`; the module says it waits for a benchmark result | Undecided (#1292) |
| Truth attestations | `TruthAttestation`, `review_state_from_confidence` in `domain/truth/attestation.py` | Records who confirmed a claim and how strongly | No caller in `src` | Undecided (#1292) |
| Shared admission decision | `decide_admission` in `domain/admission.py`, `load_turn_evidence_admission_source` in `infrastructure/admission_source.py` | One shared rule for whether evidence lets a claim in | The write paths use their own gate instead | Undecided |
| Artifact questions, declarations and shape checks | `add_open_questions`, `answer_question` and `defer_question` in `infrastructure/base/work_artifact_base_questions.py`; `declare_from_frontmatter`, `record_shape` and `nonconforming_artifacts` in `infrastructure/base/work_artifact_base_declarations.py`; `validate_shape` in `domain/artifact_shape.py` | Stores a document's open questions, its declared links and whether it has the required sections | Nothing in `src` writes them, so the `list_artifact_questions` tool and the inbox section have nothing to show | Undecided (#677) |
| Institutional (L4) artifacts | `services/artifact_service.py`, `infrastructure/memory_graph_adapter_l4_artifacts.py` | Creates, promotes, supersedes and finds trusted artifacts such as decisions | No tool, route, command or job calls the service | Undecided (#677) |

## Decisions from the #168 campaign (#169 to #173)

What was decided for each option, and what it is now. "Then" links to the decision comment. Where the two
differ, the later change won.

| Option | Decided then | State now |
|---|---|---|
| **#169: who and when** | | |
| Canonical self (`MENHIR_CANONICAL_SELF_BINDING_MODE`) | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6296707246): on (`enforce`) | On, with a switch |
| Subject binding when the subject is ambiguous (#150) | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6296707246): always on | Always on |
| Grounding of event dates (#155, #209) | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6296707246): always on | Always on |
| Grounding of scalar values per kind (#89) | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6296707246): deferred; [2026-11-01](https://github.com/Archolith/menhir/issues/169#issuecomment-6563535478): ship 0.3.0 with five kinds ungrounded, as a documented limitation | Always on for those five kinds since 0.3.1 (#411), as English patterns |
| **#170: scalar, event and counting lanes** | | |
| Scalar state (`MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED`) | [2026-10-19](https://github.com/Archolith/menhir/issues/168#issuecomment-6279906825): opt-in | On since 2026-10-27, with a switch |
| Scalar View authority | [2026-10-19](https://github.com/Archolith/menhir/issues/168#issuecomment-6279906825): opt-in; [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6281259512): requires the lane (#338) | Follows the scalar lane since 2026-10-23; its own flag was retired 2026-10-27 |
| Scalar history (`MENHIR_PERSONAL_MEMORY_SCALAR_HISTORY_ENABLED`) | [2026-10-19](https://github.com/Archolith/menhir/issues/168#issuecomment-6279906825): opt-in, advisory only | On since 2026-10-28, with a switch; still advisory only |
| Event history and its authority | [2026-10-19](https://github.com/Archolith/menhir/issues/168#issuecomment-6279906825): opt-in | Archived 2026-10-28 |
| Agreement (2 of 3) and reconcile | [2026-10-19](https://github.com/Archolith/menhir/issues/168#issuecomment-6279906825): on, frozen (#335) | On; the reconcile flags were retired 2026-10-27 |
| Counter lane (`MENHIR_PERSONAL_MEMORY_CONSOLIDATION_ENABLED`) | [2026-10-19](https://github.com/Archolith/menhir/issues/168#issuecomment-6279906825): deferred | Removed 2026-10-28 |
| Counting (`MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED`) | [2026-10-19](https://github.com/Archolith/menhir/issues/168#issuecomment-6279906825): deferred | On since 2026-10-27, with a switch |
| Deterministic scalar router | [2026-10-19](https://github.com/Archolith/menhir/issues/168#issuecomment-6279906825): off | Removed 2026-10-27 |
| **#171: candidate sources** | | |
| Source memories | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6297672034): on | Always on since 2026-10-27 |
| Content vector, BM25 hybrid, fact edges | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6297672034): opt-in | Removed 2026-10-27 |
| Facet candidates and facet shadow | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6297672034): opt-in | Off and unwired; kept by owner decision 2026-12-31. See "Unwired features" |
| **#172: ranking and presentation** | | |
| Oracle ranking (weight 0.25) | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6296289985): always on (#346) | Sets the order only when the reranker is off or unavailable, since 2026-11-25 (#981, `MENHIR_RECALL_RANKING_STRATEGY=reranker_only`) |
| Intent lens | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6296289985): always on (#346) | Always on |
| Diversity gate | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6296289985): opt-in (#344) | Removed 2026-10-28 |
| Brief timeline | [2026-10-20](https://github.com/Archolith/menhir/issues/168#issuecomment-6296289985): removed (#213) | Replaced by the `recall_timeline` tool |
| **#173: guards** | | |
| Warden gate and contradiction interrupt | [2026-10-21](https://github.com/Archolith/menhir/issues/168#issuecomment-6306735778): on (#351) | Always on since 2026-10-27; the flags were retired |
| Belief gate | [2026-10-21](https://github.com/Archolith/menhir/issues/168#issuecomment-6306735778): opt-in, fix first (#350) | Removed 2026-10-29 |
| Evidence anchor | [2026-10-21](https://github.com/Archolith/menhir/issues/168#issuecomment-6306735778): opt-in, reimplement (#349) | Removed 2026-10-29 |
| Verifier sync (`MENHIR_VERIFIER_SYNC_ENABLED`) | [2026-10-21](https://github.com/Archolith/menhir/issues/168#issuecomment-6306735778): opt-in | Off |

[2026-10-29](https://github.com/Archolith/menhir/issues/168#issuecomment-6509528230), owner decision: defaults live in code and are the same for every install; there
is no separate policy for upgrades. How to turn a default off, and what happens to its stored data, is in
[`docs/default-features.md`](../docs/default-features.md). What was run before the release is in
[`docs/release-evidence.md`](../docs/release-evidence.md).

## Removed 2026-12-27: the web explorer

`MENHIR_EXPLORER_ENABLED` (off by default) and everything it served were removed: the graph pages, the
candidates page, Recall Lab, Extraction Lab pages, the benchmark-run viewer and the feature usage page.
Candidates are reviewed with `list_candidates` and `review_candidate`. The extraction and shadow-judge
lab code that `scripts/` imports stayed in `src/menhir/explorer/`.

Commit `a7f6ac97` on `main` still has it. To bring the explorer back, revert the removal; to read or
run it as it was, check out that commit.

## Removed 2026-10-28 and 2026-10-29 (#399)

The event-history lane, the diversity gate, the belief gate, source-memory pools, the evidence anchor
and others were removed. `RETIRED` in `feature_flags.py` records each one's date and reason. Some
older sections below still describe them as opt-in; those sections are dated records.

## Removed 2026-10-27

Eleven default-off experiments that were measured and lost, tied, or were deferred were removed
from `main`: BM25 hybrid, content vector, fact edges, similarity scale, oracle subset, View
collapse, scalar canonical self, the deterministic scalar shadow and router, and shadow context
composition. The code is on branch `archive/bucket1-features-2026-10-27`. Per-feature evidence,
removal commits and restore steps are in
[`archive/removed-features-2026-10-27.md`](archive/removed-features-2026-10-27.md).

## Warden profiles and context wiring (2026-10-05)

This section is a dated record. The Recall Lab it names was removed 2026-12-27. Since then the Warden gate and contradiction interrupt became always on
(2026-10-27), and the evidence anchor and belief gate were removed (2026-10-29).

Detailed execution status is a per-call opt-in (`include_warden_status`, false by default), available
without enabling the larger retrieval trace. It changes visibility only. Brief failed/unapplied or
incomplete-check notices remain in default output; configured guard settings never certify checked
results. Context diagnostics consume its normal token budget.
This receipt covers ranked Entity enforcement and labels pending bypasses; authority/source/TODO/
recent bootstrap sections are outside its contract. No new-install default or activation decision is
made by diagnostic tests. Ingest and paid usefulness qualification remain deferred.

Verifier sync remains opt-in. When an enabled trusted verifier detects drift, linked same-namespace
non-derived Entity beliefs retain a review flag through ranked recall, compact MCP, REST and context.
The advisory is independent of Warden gates: verify the source before asserting current truth.
It does not change scores, refuse prose, clear existing review markers, or certify new defaults.
Invalid/unavailable observations leave the register and successful-verification timestamp untouched.
Recall/context show linked register observations and absolute last-success timestamps alongside
separate latest-probe status/time. Pending means an incomplete attempt; legacy missing status is
unknown. Evidence adds no expiry cutoff or ranking effect. This is code-side coverage only: deployed
qualification, mixed-version/concurrent writers, ingest, and paid usefulness runs remain pending.

The Warden master switch and evidence-anchor guard are separate choices. The strict Recall Lab
arm D enables both and intentionally refuses agent-only or unanchored candidates. Arm E disables
the evidence-anchor guard while retaining scope and Oracle admission decisions; its results are
not proof of externally verified truth. For conversational qualification, compare that profile
with the Warden-off control, keeping ranking and sources fixed. Do not promote either profile
from the earlier all-refused result.

With both master Warden and contradiction interrupt enabled, ranked Entity candidates with an
existing conflict group and exact `unresolved` status are refused for current queries, or retained
with a conflict label for historical queries (subject to other guards). This metadata handoff does
not require the belief gate or alter ranking. Missing/unknown/resolved status supplies no new
contradiction signal; existing oracle/belief conflicts still apply independently. With contradiction
off, the existing scoring/context advisory remains. The offline panel covers these transitions;
corpus usefulness and default eligibility remain unqualified.

Runtime and direct-hook context builders carry the configured retrieval tuning into their recall
call, matching ordinary backend recall. Constructors used without tuning retain their prior
behavior. Warden settings remain opt-in. This gate covers the scored candidate set, not pending
fallbacks, the additive source-memory section, or every authority output. Missing scope remains
permissive, missing support is refused only by the enabled evidence-anchor guard, and existing
frontier errors can fall back to baseline results. This is not universal enforcement.

## Activated (moved on default-on)

Defaults switched on without a section of their own below:

| Feature | Flag / env | On since | Evidence recorded |
|---|---|---|---|
| Scalar history | `MENHIR_PERSONAL_MEMORY_SCALAR_HISTORY_ENABLED` | 2026-10-28, `125b6a623` (#399) | o500 A/B 457 vs 448; 3 flips had changed recall (+2/-1), the rest was answer and judge variance |
| Observation dedup | `MENHIR_PERSONAL_MEMORY_OBSERVATION_DEDUP_ENABLED` | 2026-10-28, `8c62673a8` (#399) | o500 A/B 457 vs 448; changed-recall flips +4/-0, mostly noise in the headline (the commit gives the same headline scores as the row above) |
| Approximate scalar claims | `MENHIR_PERSONAL_MEMORY_SCALAR_APPROXIMATE_ENABLED` | 2026-11-09, `97d93ab7f` ([#519](https://github.com/Archolith/menhir/issues/519), [PR #562](https://github.com/Archolith/menhir/pull/562)) | 26-item o500 hedge subset, 22 to 24 correct, no losses; one of the two gains is attributed to the feature |
| Change labels in recall | `MENHIR_RECALL_CHANGE_LABELS_ENABLED` | 2026-12-24, `d491c6c8e` (#1672) | [PR #1682](https://github.com/Archolith/menhir/pull/1682): 66 questions over two graphs, 9 of 10 changed values labelled; answer quality not measured |
| Background structure fill | `MENHIR_STRUCTURE_FILL_ENABLED` | 2026-12-26, `e65d3cb3f` (#1487) | [PR #1749](https://github.com/Archolith/menhir/pull/1749): one run, all of Linux 6.8 indexed from an empty graph in 110 minutes on 4 cores; 2,531 MB peak in the Menhir process, 4.3 GB graph |

### Graduated to default-on 2026-11-08: cross-encoder recall rerank (model downloads itself)

| Feature | Flag / env | Gate location | Evidence | Source plan |
|---|---|---|---|---|
| Cross-encoder recall rerank (ONNX MiniLM-L6 orders the first 50 candidates in place of the RRF floor; results capped at 7) | `recall_rerank_enabled` / `MENHIR_RECALL_RERANK_ENABLED` (default true; set false to opt out) + `_AUTO_DOWNLOAD`, `_MODEL_DIR`, `_DEVICE`, `_TOP_N`, `_MAX_RESULTS` | recall pipeline; the model comes from an explicit `MENHIR_RECALL_RERANK_MODEL_DIR` (fails startup if it cannot load) or a pinned background download at server start (recall keeps the floor until it loads; hooks use a cached copy only) | LME distractor graph 414 q: accuracy 0.850 -> 0.872 capped, +7.2% input tokens; base graph IR support Hit@3 0.250 -> 0.410, answer accuracy unchanged uncapped (0.818 / 0.814). Workspace `.agent/reviews/menhir-recall-rerank-ranking-stats-2026-11-08.md` | workspace `menhir-recall-cross-encoder-rerank-plan-2026-11-08.md` (owner decision 2026-11-08) |

### #168 freeze 2026-10-27: tested behavior becomes the default

Owner rule: a feature on in a bench run since 2026-10-13 is on by default, and its flag is removed,
except the three switches that guard LLM cost. Evidence per flag:
`.agent/reviews/menhir-168-freeze-feature-flag-review-2026-10-27.md`. Retired keys are
listed in `RETIRED` (`config/feature_flags.py`); component knobs stay as per-request or test seams.

| Feature | Flag / env | Now | Commit |
|---|---|---|---|
| Scalar state lane (scheduler) | `MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED` | default on, switch kept (LLM cost) | `cc931186` |
| Counting lane (scheduler) | `MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED` | default on, switch kept (LLM cost) | `cc931186` |
| Anchored time: resolver, blind attach check, world-end expiry | `MENHIR_ANCHORED_TIME_RESOLVER` (one switch); `_ATTACH`, `_EXPIRY` retired | default on, switch kept (LLM cost at ingest); `_MODEL`, `_ATTACH_MODEL`, `_TIMEOUT_S` unchanged | `cc931186` |
| Source-memory max chars | `MENHIR_FRONTIER_SOURCE_MEMORY_MAX_CHARS` | 2000 (was 600) | `cc931186` |
| Warden gate, contradiction interrupt, fact said-time, source memories, source-memory spread, count anchor hint, stale-lead demotion | retired | always on | `370fd94e` |
| Edge-invalidation statement order | retired | always on | `8ec03d26` |
| Scalar reconcile attribute/scope/subject, scalar View authority (follows the scalar lane), View freshness gate, sum grounding | retired | always on | `d022a7ed` |
| Counting recall authority-only, wording, extraction v2, related-count matching (stamp `+x3+m`) | retired | always on | `9ec4d08c` |
| Assistant turns stored only | retired | always on | `bdad118c` |

### Graduated to default-on 2026-09-30: source-memory recall lane

The on/off and spread flags named here were retired 2026-10-27; the lane is always on.

| Feature | Flag / env | Gate location | Evidence | Source plan |
|---|---|---|---|---|
| Source-memory recall lane (additive raw-episode section next to ranked results, never fused; ingest-side episode-content embedding + `scripts/backfill_episode_embeddings.py` backfill; per-session spread via `frontier_source_memory_spread`, default on since 2026-10-25: o500 changed 18/500 sections, fixed 3 / broke 0, PR #386) | `frontier_source_memories` / `MENHIR_FRONTIER_SOURCE_MEMORIES` (+ `_SOURCE_MEMORY_LIMIT`, `_SOURCE_MEMORY_MAX_CHARS`, `_SOURCE_MEMORY_SPREAD`; per-call `source_memory_limit` on REST/MCP/recall) | recall tuning (`enable_source_memories`) + ingest gate (`source_memories_enabled`). Recall Lab exposes it as opt-in arm tunings only — no default arms | AMA-Bench live A/B (505 q x 2: limit 10 fixed 104 / broke 52 vs off; non-state types improved; harness: archolith-bench PR #11, unmerged; arm settings not recorded in either repo) and LongMemEval oracle 500 q x 2 (0.340 -> 0.711 correct, knowledge-update 0.365 -> 0.782, every type improved, consistent fixed 183 / broke 4) | `menhir-source-memory-lane-plan.md` |

### Graduated to always-on 2026-10-20: Oracle ranking and intent lens (flags removed)

Since 2026-11-25 (#981) the reranker sets the final order when it is available, so the Oracle blend
decides the order only without it.

| Feature | Former flag / env | Gate location | Evidence | Source plan |
|---|---|---|---|---|
| Blend the oracle combiner order into survivors (weight 0.25) | `frontier_oracle_ranking` / `MENHIR_FRONTIER_ORACLE_RANKING` (retired) | always on; per-request `RetrievalTuningConfig.enable_oracle_ranking` remains for Recall Lab | LME copy graph 500 q x 3, server path: top-10 hit delta 0.000, MRR delta +0.0000 [-0.0004, +0.0004]; p50 +8.2%, p95 +10.7%; outage now order-neutral (tie-break fix) | #172 |
| **IntentOracle** temporal lens from query text | `frontier_intent_lens` / `MENHIR_FRONTIER_INTENT_LENS` (retired) | always on; per-request `enable_intent_lens` | with Oracle: MRR delta -0.0001 [-0.0004, +0.0001]; p50 +8.4%, p95 +16.1% | #172 |

Not yet measured (non-blocking, #345): AMA stale-before-current and answer-level quality.

### Graduated to default-on 2026-10-20: canonical-self binding (`enforce`)

| Feature | Flag / env | Gate location | Evidence | Source plan |
|---|---|---|---|---|
| Deterministic canonical-self binding | `canonical_self_binding_mode` / `MENHIR_CANONICAL_SELF_BINDING_MODE` (`off`/`observe`/`enforce`, default `enforce`; pin `off` to opt out) | atomic projection claim plus `_run_graphiti_combined_extraction`, after relationless repair and before graphiti candidate acquisition | 22-case corpus: 0 false-positive rewrites across off/observe/enforce. Held-out third-party panel (40 LongMemEval turns per mode, gpt-6-luna): no third-party fact attached to the user; 99/99 projection facts bound to the canonical self. Known cost: agent-written memories duplicate user facts on a separate "user" entity (#343); addressed by the two-tier default (2026-10-21, below). Eval: `scripts/canonical_self_attribution_eval.py` (#342) | `menhir-canonical-self-remediation-plan.md`; runbook `workflows/canonical-self-migration-runbook.md` (activation canary; existing forks stay until a consolidation tool exists) |

### Graduated to default-on 2026-10-21: two-tier self identity (`enforce`)

| Feature | Flag / env | Gate location | Evidence | Source plan |
|---|---|---|---|---|
| Two-tier self identity (episodes that cannot reach the anchored speaker marker bind the user to one inferred self per namespace instead of an ordinary "user" node; recall reads both tiers labelled; verbatim client copies of hook turns skip extraction) | `inferred_self_mode` / `MENHIR_INFERRED_SELF_MODE` (`off` / `observe` / `enforce`, default `enforce`; pin `off` to opt out) | `begin_extraction_receipt` / `_record_inferred_binding` in `graphiti_extraction_policy.py`; recall in `recall_pipeline.py` (backend) and `cli/bootstrap.py` (hook context); skip in `ingest_worker._try_verbatim_skip`; the re-enable sweep runs in lease recovery whatever the mode | offline and live tests; E2E-19 `two_tier_self` on the deterministic provider, now on shipped defaults; one manual pass on local `qwen3.6-35b-a3b` (2026-10-21): `two_tier_self` passed and, with the mode off, `canonical_self_binds` reproduced the #343 fork | workspace `menhir-two-tier-self-identity-plan-2026-10-21.md` (#343; owner decision 2026-10-21) |

### Graduated to default-on 2026-10-23: scalar View authority (inert until the scalar lane is on)

Hiding an older fact, the part described below as "may suppress", was turned off on 2026-12-24 (#1672). A View still leads or advises.

| Feature | Flag / env | Gate location | Evidence | Source plan |
|---|---|---|---|---|
| Scalar View authority (a current scalar_state View may suppress an older overlapping graph fact, only when all six authority gates pass) | `personal_memory_scalar_view_authority_enabled` / `MENHIR_PERSONAL_MEMORY_SCALAR_VIEW_AUTHORITY_ENABLED` (retired 2026-10-27: always on with the #168 freeze; opt out with `MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED=false`) | `scalar_view_authority_effective` in `config/authority_gates.py`: applied only while `personal_memory_scalar_state_enabled` is on (default on). Observation dedup is on by default; collapse and echo-drop were removed (2026-10-27, 2026-10-28) | canonical +0.795 lift on the frozen LME panel (scalar roadmap 2026-08-07); E2E-17 and E2E-18 cover authority on and the opt-out | `menhir-scalar-default-enablement-plan.md` (owner decision 2026-10-23, #168; `menhir-agent-memory-writer-plan-2026-10-23` P1b) |

### Graduated to default-on 2026-10-20: Warden gate with the contradiction guard

Both flags were retired 2026-10-27, so setting them to false no longer opts out.

| Feature | Flag / env | Gate location | Evidence | Source plan |
|---|---|---|---|---|
| Warden gate: drop REFUSED / label FLAGGED (scope + Oracle admission) | `frontier_warden_gate` / `MENHIR_FRONTIER_WARDEN_GATE` (default true; set false to opt out) | recall tuning; ranked Entity candidates only (see "Warden profiles" above) | LME copy graph 500 q x 3, server path: top-10 hit and MRR delta 0.0000 [0.0000, 0.0000]; p50 +0.3%, p95 +1.5%; 0 refused (LME has no scoped or agent-only rows) | R8 rails; #173 |
| Contradiction interrupt (Guard 7) | `frontier_contradiction_interrupt` / `MENHIR_FRONTIER_CONTRADICTION_INTERRUPT` (default true) | requires `frontier_warden_gate` | with the gate: hit and MRR delta 0.0000; p50 +0.2%, p95 -0.4%; offline panel 108 decisions (#228, #229) | `menhir-r8-control-rails-plan.md`; #173 |

The belief gate and the evidence anchor stayed opt-in at that point and were removed 2026-10-29.
Verifier sync is not a Warden and stays opt-in.

---

**Last reconciled:** 2026-12-26 against `src/menhir/config/feature_flags.py` at `6742bc3b4` (the active
table, the #168 decision table and the switches in "Activated"). Dated sections keep their original
text, with a note where a later change overrides it.
