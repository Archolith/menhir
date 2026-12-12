## 2026-12-11 - Split the memory_graph_adapter god file into delegate mixins

- `src/menhir/infrastructure/memory_graph_adapter.py` (2,803 lines, 317 methods) is now a
  387-line `@dataclass` facade composing 17 delegate mixins
  (`memory_graph_adapter_<topic>.py`): episode intake/pending/links, memory queries,
  consolidation, episode reset, conflicts, structure, personal memory, counting,
  turn evidence, tool events, work artifacts, temporal/candidates, L4 artifacts,
  views, and merge. The facade keeps the dataclass fields (including
  `STRUCTURE_QUERY_TYPES`), backend wiring in `__post_init__`, the schema-bootstrap
  section, and `record_admission_audit` (its `_sleep` seam stays monkeypatchable
  on this module). Method bodies moved verbatim; signatures and imports unchanged.
- Census tests relocated to the owning mixins: `tests/test_auto_mutation_census.py`,
  `tests/test_memory_retire_census.py`,
  `tests/infrastructure/test_cf257_identity_transfer.py`;
  `test_graph_access_boundary.py` and `test_high_wave1_remediation.py` now scan/count
  over all `memory_graph_adapter*.py` modules; `test_merge_proposal_offloop_872.py`
  and `test_self_identity.py` exempt the adapter module family by prefix.
  `scripts/quality_ratchet_baseline.json` redistributed with rule totals unchanged
  (two new modules join the adapter's existing import-cycle component).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-11 - Structure publication uses the shared graph dialect (#1220)

- `src/menhir/infrastructure/structure_queries.py` — select the dialect for document publication and indexed-binding refresh while preserving the Falkor identity and scan-generation guards.
- `tests/test_structure_queries.py` — verify that the Falkor dialect selects guarded writes and rejects stale claims.
- `tests/infrastructure/test_graph_backend_sync_guards.py` — remove the three retired backend-type checks from the baseline.
- `CHANGELOG-archive.md` — move older entries out of the active changelog.

## 2026-12-11 - Graph backend preflight expands dotenv references (#1234)

- `src/menhir/config/graph_backend_config.py`: honor the runtime dotenv expansion and shell precedence when selecting a graph backend.
- `tests/test_cli_setup_backend_choice.py`: cover interpolated backend values and shell precedence.
- `.agent/workflows/operations_runbook.md`, `.agent/workflows/backend-first-mcp.md`: document how startup selects the backend.

## 2026-12-09 - Engine-switch ratchet for shared code (#1220)

- `tests/infrastructure/test_graph_backend_sync_guards.py`: `_ENGINE_SWITCH_BASELINE` freezes today's ad-hoc engine
  switches per module (AST census: `isinstance(x, FalkorLiteRepository)`, the private `_is_falkor*` probe helpers,
  and `native` parameters; the engine-owning modules are exempt). New or grown entries fail with a pointer to
  `dialect_for(repo)` / `GraphBackend.dialect`; removed ones fail until the baseline is lowered. Tests only.

## 2026-12-09 - FalkorDB: retention pattern comprehensions no longer sit inside list-predicate lambdas (#1229)

- FalkorDB evaluates a pattern comprehension inside `any/all/none(x IN list WHERE ...)` without binding `x`, so the
  retention-source pattern matched graph-wide: one flagged source episode anywhere made every candidate look
  retention-protected. Fixed with the per-node projection shape (`UNWIND nodes AS x WITH n, x, (<guard x>) AS r WITH n,
  collect(r)`, then fold the list) in `nominate_retire_candidates_falkor` (retire nomination found nothing) and in the
  native branch of `retire_memory` (probe and write refused every retire as `retention_protected`). Neo4j rendering is
  unchanged.
- `tests/infrastructure/test_retire_lambda_pattern_parity.py`: both-engine parity for nomination and `retire_memory`
  (single memories and episode pairs, with an unrelated flagged source in the graph).
- `tests/infrastructure/test_pattern_comprehension_lambda_guard.py`: offline guard that renders the FalkorDB builders
  and fails when a pattern comprehension names a lambda variable inside the lambda body.

## 2026-12-09 - Engine argument of the shared Cypher fragment helpers is required (#1220)

- `view_live_provenance_cypher`, `memory_retired_cypher`, `default_recall_visibility_cypher` (its `native=None`
  inference from `incoming_evidence` is gone), `destructive_retention_allowed_cypher`,
  `source_retention_protected_cypher`, `mutable_eligibility_cypher`, `memory_recency_cypher` and
  `view_provenance_live_field` take a keyword-only `native: bool` with no default. Neo4j rendering is unchanged.
- Fixes five operations that sent Neo4j-only Cypher to FalkorDB: `flag_memory`, `View list_views`,
  `fetch_relevant_pending_episodes` (retired predicate), `promote_memory` and `record_stale_anchor_verification`
  (literal `datetime()` replaced by `dialect.now`).
- `tests/infrastructure/test_engine_argument_guard.py`: AST guard (every helper call passes `native=`; no new
  defaulted `native` parameters, explicit allowlist that can only shrink). `tests/test_cypher_helper_rendering_stable.py`
  pins the Neo4j rendering by digest. `tests/infrastructure/test_recall_visibility_engine_parity.py`: both-engine parity.
- `_SHARED_CODE_BASELINE`: `datetime(` lowered in `memory_queries.py` (23 -> 22) and `tool_event_repository.py` (1 -> 0).

## 2026-12-07 - CI Neo4j services publish no fixed host port

- `.github/workflows/tests.yml` and `.forgejo/workflows/tests.yml`: `online-tests` and `stdio-e2e` publish the
  service's 7687 on a Docker-chosen host port (`ports: - 7687`) instead of `7688:7687` / `7690:7687`. A first step
  writes `TEST_NEO4J_URI` to `$GITHUB_ENV`: on GitHub `bolt://127.0.0.1:<job.services.neo4j.ports['7687']>`, on
  Forgejo `bolt://neo4j:7687` (service name on the job network, as before). Two runs on one Forgejo runner host
  collided on 7688 (PR #1212's online-tests failed to start while main's run held it).

## 2026-12-07 - The project index writer refuses the real path under pytest

- `src/menhir/services/scheduler_tasks.py`: `_write_project_index` logs a warning and returns when
  `PYTEST_CURRENT_TEST` is set and the target is the real `~/.claude/hooks/project-index.json`
  (`_REAL_PROJECT_INDEX_PATH`). A backstop for the conftest fixture: the hook index was found
  clobbered with a pytest-tmp "shop" entry again on 2026-12-07, from a checkout predating the fixture.
- `tests/test_project_index_isolation.py`: refusal under pytest, normal write outside pytest, other
  paths unaffected.

## 2026-12-07 - Bare entity mention completes READY as policy-empty

- `src/menhir/infrastructure/graphiti_extraction_policy.py`: a turn that is only a name (e.g. `Paul Frankl`) with one entity and no edge in both passes (or an empty repair) now completes READY labelled `bare_entity_mention` instead of a non-retryable relationless failure.

## 2026-12-06 - A replay-served chat answer leaves no usage row or spend (#469)

- `src/menhir/infrastructure/openai_calls.py`: `acreate_chat_completion` / `create_chat_completion` take an
  optional `on_send` hook, run once only when a provider call is about to be made (never for a served answer).
- `src/menhir/infrastructure/providers.py`: `OpenAIStyleChatBackend` announces its `llm_usage_events` call
  (and the report-only budget charge) from `on_send`, so an answer served by replay no longer shows up as
  paid spend. Paid and non-replay calls are unchanged. A verify-mode miss now leaves no started row.
- `src/menhir/infrastructure/sync_llm.py`: `make_sync_chat` announces usage from `on_send` the same way.
- `tests/test_replay_served_usage.py` (new): served, migrate-miss, no-context, failure and verify-miss cases,
  plus served and no-context `sync_chat` cases. `test_cf190_sync_llm_fail_fast.py`: its fake
  `create_chat_completion` now runs `on_send` like the real seam; no assertion changed.

