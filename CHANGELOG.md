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

## 2026-12-06 - Recall without a namespace returns the default silo's totals (#1183)

- `src/menhir/services/recall_pipeline.py`: the observation, authority and history lanes run when
  recall names no namespace, reading the default silo where namespace-less writes land (lane reads
  pass `stamped_namespace(None)`). Other silos' scalar Views stay out of that ranked list, so it
  never holds a second, conflicting total, and stale-fact suppression runs against the default
  silo. The count note follows the same rule. Self-tier labeling still needs a namespace. These
  lanes now also run on unpinned recall that omits the namespace, which adds their reads there.
- `tests/test_counting_recall_authority_only.py`: a namespace-less recall searches assertions and
  reads the slot's View in the default silo only, ranks no other silo's scalar View, and plans
  suppression against the default silo; `tests/test_count_unavailable_hint.py` expects the count
  note there.
- `README.md`: totals without a namespace come from the default namespace; pass the hook's
  workspace as `namespace=` for its totals.

## 2026-12-06 - The A0 recall baseline answers its museum count question with a counted total (#1185)

- `tests/view_baselines/corpus.py`: the corpus subject "me" is the namespace's canonical self, so
  first-person questions resolve to it and the subject gate admits its slots.
- `tests/view_baselines/test_stored_view_baselines_live.py`, `test_recall_baselines_live.py`:
  `populate()` takes a `mode` override. The recall harness rebuilds its namespace with count
  matching on, as live recall reads it, and embeds the planted assertions before the graph is
  exported. The frozen-graph test fails if the fixture holds no embedded assertions.
- `tests/view_baselines/test_recall_baselines_live.py`, `tests/e2e/_harness/providers.py`: the
  recall harness passes the configured retrieval tuning, as the backend and `build_context` do (the
  default config has no similarity floor), and embeds through a provider whose shared slot weighs as
  much as one token (`EMBEDDING_ANCHOR = 0.05`; other users keep 1.0). Unrelated texts now fall below
  the 0.675 floor instead of scoring about 0.99.
- `tests/fixtures/view_baselines/`: regenerated. The stored and fold goldens differ only by the
  new "me" uuid (`stored_raw_properties.json` also reorders its hash-derived ids). The token
  embedder also serves ingest, so the fixed graph resolves entities differently (38 -> 40). Its
  assertion embed stamps carry a pinned provider port. The recall golden answers "How many museum
  visits have I made?" in a0-base-a with an advisory counted verdict, `museum_count` at least 7,
  and gives no other query a verdict; the frozen test now asserts both.
- `CHANGELOG-archive.md`: the oldest entry moved there to keep ten.

## 2026-12-06 - MCP writes accept an idempotency key for safe retries (#1186)

- `src/menhir/mcp/tools/ingest/add_memory.py`, `add_memory_and_track.py`: an optional
  `idempotency_key` (up to 256 characters, stripped) is forwarded to the write. A retry with the same
  key returns the first episode with "Already stored (same idempotency_key); nothing new was
  queued." and its processing state, plus repair guidance when that write failed; the tracking tool
  keeps the note on terminal states. The same key with any other text or option, or through the
  other tool, is refused with code `idempotency_conflict`, in process and over HTTP. Blank `diff` and
  `turn_evidence_uuid` count as absent. TEMPORAL writes ignore (and do not validate) the key.
- `src/menhir/domain/ingest.py`, `src/menhir/services/ingest_intake.py`: the conflict message is a
  shared constant, so the tools recognize the HTTP 400 form by its text.
- `docs/agent-usage.md`: when to pass the key.

## 2026-12-06 - Claude Code hooks honor the client's namespace pin (#1187)

- `src/menhir/core/tenancy.py`: `pinned_namespace_for(client_name, settings)` resolves a pin
  without a request session; `pinned_namespace` uses it.
- `src/menhir/cli/hook.py`: the recall and post-compact hooks read todos, reminders, context and
  flagged pins from the pinned namespace of `MENHIR_CLIENT_NAME` when `MENHIR_CLIENT_NAMESPACES`
  pins it, else from `--workspace`, which still selects the flagged pins' bootstrap scope.
- `src/menhir/cli/turn_capture.py`: captured turns are written to the pin, overriding
  `--workspace` and `MENHIR_TURN_NAMESPACE`.
- `docs/post-install.md`: the pin rule. `tests/test_hook_namespace_pin.py` covers both hooks and
  capture, pinned and unpinned.

## 2026-12-06 - Falkor commits Views atomically with certification receipts and bounds write plans (#1174)

- Upgrade `FalkorTxAdapter` and `FalkorProjectionLifecycleRepository.commit()` to compose staged View writes, snapshot re-checks, and the certification receipt into one atomic FalkorDBLite command, with fail-closed refusals for unsupported `ViewRepository._write_version` paths.
- Bound `FalkorWritePlan` and `compose_atomic_write` (`MAX_ATOMIC_WRITE_STEPS`, `MAX_ATOMIC_SNAPSHOT_READS`, `MAX_ATOMIC_SNAPSHOT_ROWS`) against unbounded `CALL {}` buffering (`FalkorDB#1482`).
- Route `examples/decision_timeline.py` through `build_graph_backend(graph).projection_lifecycle()` and `snapshot(..., order_by=("decision_id",))`, verified live on FalkorDBLite for create, supersede, stale-snapshot rollback, and certification-fence rollback.

## 2026-12-06 - Counts and current values work from user statements on a default install (#1110)

- `src/menhir/services/ingest_intake.py`: `add_memory(user_statement=...)` keys its evidence on the
  request (the idempotency key, else the new episode id), so a repeated identical statement is a
  separate observation instead of merging onto the first. Two racing first submits of one request
  still merge.
- `src/menhir/mcp/tools/ingest/add_memory.py`: the `user_statement` help tells agents to set it
  whenever the memory records something the user said, since counts and current values are built
  only from user statements.
- `src/menhir/cli/turn_capture.py` (new), `src/menhir/cli/hook.py`: a packaged turn-capture hook,
  `menhir hook run --event capture`, records prompts that pass the producer triage as role='user'
  evidence in the default namespace, straight to the graph. It prints nothing and never fails the
  turn. `install_hooks(capture_turns=True)` and `menhir hook install --capture-turns` register it
  beside the recall hook on `UserPromptSubmit`; uninstall removes it with the other Menhir hooks.
- `src/menhir/cli/setup.py`: `menhir setup --install-claude-hooks` asks before enabling capture;
  `--capture-turns/--no-capture-turns` skips the question, and non-interactive runs leave it off.
- `scripts/hooks/menhir_turn_evidence_common.py`, `turn_capture.py`: a new `occurrence` triage
  rule ("again", "failed", "broke", "crashed", "went down", "outage", "happened"). On 4,442 local
  prompts it adds 0.7% to the 17.8% the filter already keeps.
- `src/menhir/domain/count_anchor_hint.py`, `src/menhir/services/recall_pipeline.py`: a count
  question that recall answers without a counted total gets a `query_hint` saying so, joined with
  the anchored-count hint when both apply.
- `README.md`, `docs/post-install.md`: where counting evidence comes from, the capture opt-in and
  the five-minute delay.
- Review fixes: the agent-quoted evidence is written only after the episode exists, so a failed
  request leaves none and a retry is not counted twice. The count note appears only where a total
  could come back (counting and authority on, a namespace given) and no current value, stated or
  counted, came back, including on the empty and pending-only returns. The capture hook writes to
  its `--workspace`, gives up after 5 seconds, and a reinstall without a capture flag keeps the
  current choice. `MENHIR_TURN_NAMESPACE` is registered. The A0 recall golden gains the note on its
  five count questions, none of which gets a verdict from recall.
- Tests: `tests/test_agent_quoted_repeat_evidence.py`, `tests/test_turn_capture.py`,
  `tests/test_hook_capture_install.py`, `tests/test_count_unavailable_hint.py`, and E2E-22
  (`tests/e2e/test_e2e_22_repeated_user_statement_count.py`: three identical statements, one
  pass, a counted View of 3).

## 2026-12-04 - One write plan with Neo4j and Falkor adapters (#109)

- Add a backend-neutral write plan: stage blind writes, declare reads with `snapshot`, and commit once. Nothing is dispatched until commit, so there is nothing to undo.
- Neo4j runs the plan in a real transaction; Falkor re-asks each snapshot read inside the composed command and refuses the commit when the rows changed.
- Report a Falkor plan that committed nothing instead of returning success, and stop mistaking a write keyword inside a string literal for a write clause.

## 2026-12-04 - Falkor commits a source edit together with its queued projection fold (#109)

- Queue projection work inside the host's own write on FalkorDBLite by composing both into one native command, so an edit or erasure can never commit without its queued fold.
- Re-check the published definition version and refuse retained work inside that command, where a failed postcondition rolls back every write.
- Add the backend-neutral `execute_atomic_writes` entry point and use it for the decision timeline's put and erase. `execute_write` still refuses without running its callback.
- Verify the composition offline and the rollback on a live embedded store.

## 2026-12-04 - Paid ingest-migrate accepts embedded FalkorDBLite endpoints (#109)

- Extend the paid `ingest-migrate` to `falkor:<absolute .rdb path>` sources and targets, alongside Bolt.
- Preflight every captured timestamp against the embedded target's microsecond contract before any write or paid call.
- Require `--offline-snapshot` for embedded endpoints and refuse an RDB that aliases the manifest, sidecar, journal, or run store.
- Add offline CLI contract tests and a cross-engine paid-migration parity test on disposable Neo4j and FalkorDBLite.

## 2026-12-04 - Replay captured snapshots through Bolt or FalkorDBLite

- Support explicit FalkorDBLite RDB endpoints in snapshot export and provider-free replay.
- Initialize a new embedded target with a stable approval identity or create a stamped source copy.
- Read embedded snapshots from private copies and preflight replay timestamps before applying.

## 2026-12-04 - Tighten replay and projection recovery on both graph engines

- Require a matching run journal before replay can apply to a populated target.
- Prepare replay targets without startup maintenance and release the run lease when startup fails.
- Require matching existing projection receipts before Falkor certifies completed work.
- Compare duplicate constraint groups and receipt conflicts on disposable Neo4j and FalkorDBLite.

## 2026-12-03 - Match Falkor projection and embedding health checks

- Refuse stale, quarantined, or inconsistent projection work before invoking a materializer.
- Count native Falkor vectors and legacy empty lists in embedding health checks.
- Apply the same legacy default-namespace rules to Falkor subject exports as to Neo4j.
- Compare projection fences, embedding health, symbol results, and subject exports on both graph engines.

## 2026-12-03 - Verify interrupted worker replay across graph engines

- Replay captured episodes from Neo4j to FalkorDBLite and back with provider calls disabled.
- Preserve capture authorization, order correlation veto inputs consistently, and compare replay graph output at the engines' common precision.
- Clean up reserved FalkorDBLite twins from interrupted publication and verify published twins during resume.

## 2026-12-03 - Preserve replay seed timestamps on both graph engines

- Normalize the queue timestamp, embedding receipt and admitted turns before retrying an interrupted worker replay seed.
- Check that both replay directions preserve native timestamp types and rebuild one pending queue row and admission link.

## 2026-12-03 - Share and verify replay evidence writes

- Route both graph engines through the same registered writers for loose turns and verbatim episodes.
- Verify that replay retries preserve one copy of the episode, evidence, and admission link.
- Carry verbatim replay across Neo4j and FalkorDBLite with native timestamps and projection readiness checks.

## 2026-12-03 - Persist Falkor snapshot store identity

- Bind snapshot approvals and replay identity checks to the embedded graph's persisted identity.
- Verify that reopening or copying a store preserves its identity and separate graphs get distinct identities.
- Normalize FalkorDBLite ISO-8601 instant strings in `ingest_replay.semantic_rows()` so `semantic_digest()` matches Neo4j `DateTime` values across engines.
- Implement the remaining 14 `GraphBackend` operations on `FalkorBackend` (replay carry-over/writes, structure & facet reads, symbol queries, embedding dimension health, constraint duplicate checks, secret scan paging, extraction candidate names, typed-assertion hydration, node namespaces, and artifact source owner lookup).

## 2026-12-03 - Match Falkor snapshot and repair receipt freshness

- Falkor snapshot coverage and embedding repair require the receipt timestamp to match the current vector, as Neo4j does.
- The dual-backend test checks current, replaced, undated, and malformed receipts through the snapshot and repair operations.

## 2026-12-03 - Keep backend refactor checks on the active query and artifact paths (#1159)

- Reuse the shared derived-view exclusion in Falkor erasure preview.
- Install the embedded FalkorDBLite dependency in the online CI job.
- Verify artifact domain rules at the shared repository, and retain coverage of injected Graphiti drivers and the structure pruning queries.

## 2026-12-03 - Embedded FalkorDBLite on GraphBackend (#1159)

- Wire the embedded store to the named graph operations and keep the standard runtime on Neo4j.
- Implement Falkor projection upgrade reporting, retained-work inspection, and version-checked operator resolution.
- Exercise both engines through named operations, erasure and retained projection work against disposable graphs.

## 2026-12-03 - Route application graph access through GraphBackend (#1158)

- Move graph operations, connection settings, and probes behind named backend methods. Keep Neo4j as the graph store.
- Keep Neo4j query and repository implementations in the Neo4j backend. Missing backend operations raise before touching the graph.
- Verify that application callers cannot bypass the backend and that runtime connections use the updated password after rotation.

## 2026-12-02 - archolith-menhir-client releases on its own tags (#1156)

- `.github/workflows/publish-client.yml`: a `client-vX.Y.Z` tag publishes `client/` to PyPI as `archolith-menhir-client`. It uses the same exact-commit `tests.yml` gate as the server release, checks the tag against `client/pyproject.toml` and `menhir_client.__version__`, installs the wheel on its own and refuses it if it pulls in the server, Graphiti or the web stack, then publishes with trusted publishing and creates a GitHub release not marked Latest. `v*` tags and `publish-pypi.yml` are unchanged.
- `deploy/release_pipeline.py`: `pypi-state --project` (the server or the client; default the server) so a retried client release adopts the client files PyPI already has.
- `docs/runbooks/release.md`: client release steps and the one-time setup (PyPI trusted publisher, `client-v*` in the `release-tags` ruleset). `client/README.md`: install from PyPI; versioning.
- Tests: `tests/test_publish_client_workflow.py` (tags never cross, the test gate matches the server's, version checks, isolation smoke, token only in the publish job, pinned actions); `pypi-state` asks PyPI about the project it is given and refuses others.

## 2026-12-02 - Projection upgrades resolve held work in the background, quarantine bad rows and report per host (#1145, #1146, #1154)

- `src/menhir/services/projection_upgrade.py`: scheduler start only publishes (`publish_projection_definitions`). The retained-work policy runs in `RetainedWorkResolver`, a resumable pass that stops between items, keeps its place, runs in time slices checked after every item, retries an unreadable page up to five times, and ignores a second concurrent `run`. Without a policy the pass is one count query. `prepare_projection_definitions` remains as the blocking form for tools and tests. `ProjectionUpgradeReport` gains `state` (`running`, `stopped`, `done`) and `as_dict()`. (#1145)
- `src/menhir/services/maintenance_scheduler.py`: a lane with retained work runs `resolve_retained_projection:<id>` in 10-second slices every 5 seconds, before its reconcile job. The pass stops on shutdown or lease loss, and the job retires (`_JobState.retired`) once the pass is done; its last report stays in status. `core/runtime.py` builds the resolvers. (#1145)
- `ProjectionLifecycleRepository.retained_work` quarantines a malformed retained row, as scoped pending reads do, and continues past it; a quarantined hold no longer refuses writes to its target, and the next write replaces it. New reads: `retained_count`, `quarantined_work`, `preparation_reports`. (#1146)
- `record_preparation_report` stores each host's latest report per definition (`ProjectionPreparationReport`, a new unique `report_key` constraint), on publication and after every page of the pass. A `running` report never overwrites a `done` one at the same version; reports untouched for 30 days are removed. `attention` covers only passes at the current version. (#1154)
- `menhir projections list` shows each host's last pass per definition and an `attention` list (failed policy answers, `retained_read_failed`, `superseded_during_startup`); new `menhir projections quarantined --definition`. (#1146, #1154)
- `scripts/projection_stress/`: hosts publish, then run the pass in slices and record reports, as the runtime does; the report lists the quarantined bad row and the passes `list` flags.
- Tests: the resolver (budget, stop and resume, progress, no-policy count, an error retried next run), the lane job, startup wiring, `list` and `quarantined`, and on Neo4j a malformed held row quarantined, listed, skipped by the pass and healed by the next write.

## 2026-12-02 - archolith-menhir-client: a small async client for the core profile (#725)

- `client/` (new distribution, `archolith-menhir-client` 0.1.0): `MenhirClient` over httpx for recall, context, flagged reads, provenance, `add_memory`, `query_structure` and todos, through `/api/internal/backend/{operation}`. Imports nothing from Menhir. README states the 0.x compatibility policy.
- `tests/test_menhir_client_contract.py` (new): every client operation is dispatched by the server, accepts every argument the client sends and receives every argument it requires, with filled and empty calls; tiers stay readonly or agent; importing the client loads no server modules; online, the todo methods round-trip through the real HTTP runtime.
- `client/tests/`: paths, identity headers, bodies and errors against a mock transport.
- Review fixes: `recall` includes this session's memories and waits for pending ones (as the `recall_memories` tool does); any non-2xx, a redirect included, raises `MenhirError`, which now carries `code` and `request_id` and also covers network errors and non-JSON replies; `add_memory` raises on a failed write; `base_url` and `timeout_s` hold with a supplied `http_client`; defaults match the MCP tools; LICENSE and NOTICE ship in the wheel; the README states the pin, allowlist and token-auth limits. The contract test checks `query_structure` params against the structure query and maps every method to a `core` tool.

## 2026-12-02 - A stress harness for projection extensions (#725)

- `scripts/projection_stress/` (new): runs a strict ledger extension (three versions with different semantics) against a disposable Neo4j. It uses separate writer, host and sampler processes, and covers warmup, host kills and materializer chaos, a poison record, a rolling v1 to v2 upgrade under traffic, the `menhir projections` CLI, a drain, and a large retained backlog with a planted malformed row. Verification is exact: no lost or phantom writes, every View equals its fold at its version, and each generation has one receipt. `report.md` lists the gaps the run hit, each with a number. The harness refuses the shared ports and any non-empty DB that it did not create.
- `tests/test_projection_stress_ledger.py` (new): the fold semantics and upgrade policy the verifier relies on.
- `.gitignore`: `results/projection-stress/`.

## 2026-12-02 - `menhir projections`: list and resolve projection work held after an upgrade (#725)

- `src/menhir/cli/projection_ops.py` (new): `menhir projections list|held|migrate|retire`. Loads Menhir's `.env`, connects with the Neo4j settings and closes the connection on every path; needs no extension code. JSON output; exit 0 done, 1 refused, 2 usage error, 3 failed. `retire` is a dry run until `--apply`.
- `src/menhir/services/projection_operator.py` (new): `migrate` and `retire` act only on the exact generation (`--generation`) and the definition version (`--current-version`) the operator saw, both rechecked under the locks; a newer publication in between is refused. Every repository refusal is `ok: false`, never a traceback. `--by` is a printable name of at most 100 characters, recorded as `operator_<action>:<name>`.
- `ProjectionLifecycleRepository`: `resolve_retained_work_at_version`, `definition_current_version`, `retained_token`, `definition_summaries`. `migrate_retained_work` and `retire_retained_work` keep their signatures.
- `src/menhir/cli/saga_ops.py`: `menhir saga` loads Menhir's `.env` too.
- `.agent/workflows/operations_runbook.md`: a section on held projection work.
- `tests/test_projection_operator.py`: every refusal (stale generation, a version published after inspection or between the check and the lock, unpublished, corruption, bad `--by`), dry run, paging, exit codes, `.env` loading and connection close, and on Neo4j the whole path including a v3 publication after inspection.

## 2026-12-02 - Extensions publish at startup and resolve work left at an older version (#725)

- `src/menhir/extensions.py`: `ProjectionExtension` gains a required `semantic_hash` and an optional synchronous `on_retained_work(token) -> "migrate" | "retire" | None`.
- `src/menhir/services/projection_upgrade.py` (new): when the scheduler starts, each extension's definition is published, then its policy is applied to pending work retained at older versions, before any projection lane runs. `None`, no policy, a policy error or an answer that is not `"migrate"` or `"retire"` (of any type) leaves that item pending for review. When a newer version is published mid-run, the policy is not asked about the rest. A host older than the shared definition publishes and resolves nothing, so its lane idles. A changed hash without a version bump stops startup.
- `ProjectionLifecycleRepository.retained_work`: pages retained generations by work key, so held work cannot hide the rest. A malformed retained row stops that definition's scan at the row, on every start, until it is repaired.
- `src/menhir/core/runtime.py`: runs the preparation in a worker thread before the projection lanes are built.
- `examples/decision_timeline.py`, `examples/README.md`: the example declares its hash once, as `SEMANTIC_HASH`; authoring notes for upgrades, including keeping a previously published hash and that held work blocks writes to its target.
- `tests/test_projection_upgrade.py`: policy outcomes, paging past held work, older host, hash change, field validation (every async policy shape), wrong-type answers, a newer publication mid-run, an unreadable page, paging while work drains, and on Neo4j work left at v1 migrated, retired or held, then drained by the v2 worker. `tests/test_degraded_startup.py`: scheduler start prepares definitions before any worker exists, and a preparation failure stops it.

## 2026-12-02 - Extensions declare the contract version they were built for (#725 D4)

- `src/menhir/extensions.py`: `EXTENSION_API_VERSION = 1` and a required keyword field `ProjectionExtension.extension_api`. `RuntimeExtensions` refuses a missing, non-int or different value, so an incompatible extension fails at registration, before any graph or runtime resource exists. The number is separate from the package version and goes up only when the extension contract changes.
- `examples/decision_timeline.py`: declares `extension_api=EXTENSION_API_VERSION`. Extensions written for v0.3.22 must add the field.
- `tests/test_runtime_extension_registry.py`: a different version, `0`, `True`, a float and a string are refused; the field is required; `create_app` fails before the runtime connects or binds the process registry.
