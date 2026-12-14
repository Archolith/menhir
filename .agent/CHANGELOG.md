# Changelog

Older entries: [`CHANGELOG-archive.md`](CHANGELOG-archive.md).

The legacy `user` extraction prompt work in the archive is marked "Superseded by `automatic-memory-v1` on 2026-09-06". `tests/test_canonical_self_contract_docs.py` checks for that phrase in this file.

## 2026-12-13 - Applying client observations to remote projects (P3b)

- `snapshot/observation_envelope.py`: `ObservationEnvelope` and `validate_envelope` — `host_label` (via `remote_host`), `root_path` (non-empty, at most 1024 chars, no control chars), `scan_started_at` (positive int, Unix ns) and optional `name` (default last component of `root_path`; `[A-Za-z0-9._-]{1,128}`, not `.` or `..`). `default_host_label` sanitizes the local hostname for the CLI.
- `mcp/tools/ingest/observation_staging.py`: `begin_project_observation` now requires `host_label`, `root_path`, `scan_started_at` and takes optional `name`; the validated envelope is stored on the upload record. New operator-tier `apply_project_observation` tool, taking `upload_id`: claims a sealed, validated upload, refuses a concurrent apply with `observation.apply_in_progress` and an unvalidated one with `observation.not_validated`, stores the verdict, drops the staged bytes, and is idempotent per upload (a repeat returns the stored outcome).
- `services/observation_apply.py`: `apply_observation` settles the remote checkout (hosted repositories only; a binding naming another repository is refused, never rebound) and writes the supplied scan without reading any checkout. Refusal codes: `observation.unhosted`, `observation.stale_order`, `observation.name_owned`, `observation.stale_scan`, `observation.frozen`, `observation.invalid`, plus `observation.not_validated` / `observation.apply_in_progress` from the tool.
- `infrastructure/structure_write_fence.py`: `last_observation_at` on the identity and `StaleObservation` — an observation whose `scan_started_at` is not after the stored value is refused, never-backwards; local ingest passes no observation time.
- `cli/sync.py`: `menhir sync --send-observation PROJECT_KEY` sends the envelope, accepts `--name` and `--host-label`, and applies after validation (no longer leaves the graph unchanged); it never falls back to a source archive.
- `services/remote_projects.py`: remote projects (identity host `remote:<label>`) are skipped by the structure watcher (status `remote`), the background symbol rescan and Beacon evidence capture, and refused by local ingest (`ingest_project`, document ingest and the direct structure write). The lookup fails closed (`RemoteProjectsUnknown`): ingest and the rescan refuse, and the watcher reports `remote_check_unavailable` and scans nothing.
- `scanner/src/menhir_scanner/__main__.py`: `--send-observation` sends the envelope (`--name`, `--host-label`) and applies, like `menhir sync`; `remote_host` moved to stdlib-only `domain/remote_host.py` so the scanner wheel can ship `observation_envelope`.
- `structure_write_fence.py`: name ownership now `collect`s owner ids, then matches rivals with `IN`; FalkorDB failed the inline-map form (`alias owner`) when no project entity matched. The observation record clause is wrapped in `WITH p ... WITH p` for FalkorDB.
- `apply_observation` retries a superseded scan generation (`observation.stale_scan`) up to 3 attempts in all and reports `attempts`, so a concurrent write cannot make an older push win by refusing a newer one.
- Tests: `tests/test_observation_apply.py`, `tests/test_remote_project_guards.py`, `tests/infrastructure/test_p3b_observation_order.py`, `tests/mcp/test_observation_apply_tool.py`; `.agent/mcp-tools.yaml` observation_staging ids gained `mcp.tool.apply_project_observation`.
- Staging fixes: `StagingReceiver.sweep` in-flight-apply guard used `type(x) is (int, float)` (always False); now `isinstance(started, (int, float))` and not bool, so an `applying` record under an hour old survives `terminal_retention_s`. `ApplyProjectObservationTool.endpoint` runs `decode_observation(blob)` via `asyncio.to_thread`. Tests: `tests/snapshot/test_receiver_and_bundler_guards.py`, `tests/mcp/test_observation_apply_tool.py`.

## 2026-12-13 - Remote binding hosts, hosted-repository registry, one identity per structure name (P3a)

- `infrastructure/project_identity_binding.py`: `remote_host(label)` (`remote:<label>`; cannot equal `socket.gethostname()`); `host=` on `bind_project_identity`, `binding_for_root`, `root_binding`. Backends: `write_project_structure(..., host=)`, `lookup_project_root_binding(root, host=)`, `active_project_id_for_root(root, host=)`, Falkor `bind_project_identity(host=)`. `refresh_indexed_binding` already carries the host in its `IdentityClaim`. All default to `binding_host()`.
- `infrastructure/hosted_repository_registry.py` (+ constraints in schema bootstrap, both backends) and MCP tools `host_repository`, `unhost_repository` (operator) and `list_hosted_repositories`.
- `services/project_identity_service.settle_remote_checkout` / `RemoteCheckoutRefused`: no filesystem, no git; hosted repositories only; existing binding with another `remote_key` is refused, never rebound. No caller yet (P3b).
- `structure_write_fence`: `_STRUCTURE_NAME_OWNERSHIP_CYPHER` appended to the publication guard (Neo4j `lock_structure_project(structure_name=)`, Falkor `publish_project`, native `refresh_indexed_binding`); `StructureNameOwned(StaleStructureScan)`. Document writes are not name-checked.
- Neo4j name race fix: `lock_structure_project(structure_name=)` first runs a separate `MERGE (:StructureNameLock {name}) SET held_at` statement (constraint `structure_name_lock_unique` in `HOSTED_REPOSITORY_CONSTRAINTS` / `PHASE_ONE_REQUIRED_CONSTRAINTS` / `PHASE_ONE_REQUIRED_INDEXES`), then the identity guard. Global lock order: name lock, then identity. Falkor unaffected (serial native writes; only the derived UNIQUE_NODES gains the label).

## 2026-12-13 - A live linked Git worktree is ingested as its own project (P2)

- `infrastructure/repo_topology.py`: `RootTopology.may_scan` admits `RootKind.WORKTREE` (live, resolvable `commondir`); `is_secondary_checkout` is now submodule-only. Stale or unresolvable worktrees (`UNRESOLVABLE`), submodules and missing roots are refused as before.
- `domain/project_identity.py`: `ensure_scan_root_owns_identity` no longer refuses a worktree and no longer needs `force_identity` for it. New `expected_kind`: a root whose topology kind differs from the kind captured at scan start is refused at write time. `scan_and_write_project`'s detached `_do_write` and `_background_symbol_rescan` (kind captured in `write_project_structure`) pass it.
- Identity is unchanged: a worktree is a new directory like any clone (`needs_decision` until an operator `identity_action=new`), nothing adopts or touches the primary's binding, and the fork rule still refuses a basename already recorded at another root unless a distinct `name` is given. No parent pointer is added.
- `domain/repository_identity.py`: `remote_key(url)` is the former `beacon_evidence.normalize_repository` (same behaviour; the old name stays an alias). Checkouts of one repository share a key and are found by `find_projects_by_repository`.
- Tests: `tests/infrastructure/test_worktree_projects.py`; the five worktree-refusal assertions in `test_cf257_scan_root_identity.py` now assert admission.

## 2026-12-09 - #1220 the dialect follows GraphBackend; clock switches render through it

- `Neo4jBackend.cypher_engine = "neo4j"` and `FalkorBackend.cypher_engine = "falkor"` (ClassVar), so `dialect_for(backend)` is right when shared code holds a backend. `GraphBackend.dialect` returns `dialect_for(self)`; `test_graph_backend_sync_guards.py` checks every concrete backend (`dialect_for(backend).engine == backend.name`, same dialect as its store) and that a backend without the marker is detected.
- The hand-rolled `"$x" if native else "datetime()"` clocks now render through `dialect.now("<same param>")` and `now_params`: `episode_lifecycle._clock_expression`, `erasure_fence` (`_marker_cypher`, `_lock_and_bump`, `_release_memory_body`, the marker params), `memory_queries` (nine sites), `structure_queries._edge_clock_expression` and `_write_edges_batch`, `structure_write_fence.raise_fence`, `typed_assertion_models._record_cypher`. Rendered Cypher and bound parameters are unchanged on both engines. Kept as they were because the instant is shared or caller-set: `episode_lifecycle._native_params` (`episode_now` also derives the lease and cutoff instants), `memory_queries.requeue_failed_derived_rederive` (`now` also derives `cutoff`), `typed_assertion_write_repository` (sets `assertion_now` for every query).
- Census: `_SHARED_CODE_BASELINE` `datetime(` lowered in episode_lifecycle (17 to 16), erasure_fence (5 to 2), memory_queries (32 to 23), typed_assertion_models (3 to 2); structure_queries and structure_write_fence leave the list. The quality-ratchet cycle list loses four modules.

## 2026-12-09 - #1220 derived erasure renders its Cypher through the dialect

- `infrastructure/cypher_dialect.py`: `CypherDialect` gains `to_string_or_null(expr)`, `remove_keys(var, keys)` (a static key list) and `keep_only_keys(var, keep, prefix=, prefixed=)`, each with a Neo4j and a FalkorDB form, offline tests and live cases.
- `infrastructure/memory_queries.py`: the derived-erasure statements (`_derived_edge_body`, `_holder_scrub_fragment`, `_derived_entity_write`, the edge/entity CALL blocks and the target-absent statements) are builders cached per dialect. `_native_derived_cypher` (regex rewriting), the `//` comment stripping and the `NOT x IN` parenthesization in `_execute_erasure` are gone; the clock is `dialect.now("erasure_now")`, and every `isinstance(self.neo4j, FalkorLiteRepository)` test is `dialect_for(self.neo4j).native`. Neo4j text is unchanged apart from whitespace in the two key-removal `FOREACH` lines.

## 2026-12-09 - CI installs with uv; online tests run in parallel

- `.github/workflows/tests.yml` and `.forgejo/workflows/tests.yml`: every job installs with `uv pip install --system` (Beacon venvs with `uv pip install --python`), and an `actions/cache` step on `uv cache dir` replaces `setup-python`'s pip cache.
- `online-tests` runs three Neo4j services (`neo4j`, `neo4j2`, `neo4j3`, 384m heap, 128m page cache) and `pytest -n 3 --dist loadfile`; `timing` online tests run serially afterwards. `tests/conftest.py` `pytest_configure` points each xdist worker at its own Neo4j from `MENHIR_TEST_NEO4J_URIS` (`tests/_neo4j_worker_uri.py`, tested in `tests/test_neo4j_worker_uri.py`).

## 2026-12-03 - #726 Phase 1 measurement; #727 A0 boxes ticked

- `.agent/reports/menhir-726-phase1-measurement-2026-12-03.md` and the reproducible script `menhir-726-phase1-measure.py`, pinned to `495c9360`. `src` is 619 files and 184,768 physical lines, and the wheel ships all of it. Research and lab code is 24 files and 7,556 lines; 18 files (5,313 lines) are script- or test-only. The repeated-mechanism count includes 11 lease/claim mechanisms, 5 View write paths, 5 repair passes and 3 erasure inventories. The import graph reaches 561 of 619 modules. The timeline fold (`event_fold`/`windowed_fold`) has no production caller, and nothing creates `EVENT_HISTORY_ENTRY`.
- Roadmap: both remaining A0 boxes ticked. The M0 audit's timeline-producer row is corrected.

## 2026-12-02 - #576 M0 audit of projection, lifecycle, worker, repair, provenance and erasure paths

- `.agent/reports/menhir-576-m0-projection-paths-audit-2026-12-02.md`: code-grounded audit (main `221622b8`), with load-bearing claims re-checked by hand. Findings: the built-in scalar lifecycle materializer is unwired (live scalar Views come from `ScalarStateService` and repair), there is no repair-handler registry or `EvidenceRef`, erasure discovers dependent Views by hard-coded Cypher and only scalar/timeline are rebuildable, `get_provenance` drops TurnEvidence MENTIONS, and `ErasureVeto` is unused. The scheduler has 19 core jobs, not 14.

## 2026-12-02 - Frozen View baselines (#727 A0, #576 M0)

- `tests/view_baselines/` and `tests/fixtures/view_baselines/` freeze today's exact output of every built-in View path (offline folds, stored Views on Neo4j, namespace erasure, zero-extension parity, unregistered projection work left pending) before A4/A6 move them onto the shared projection lifecycle. `MENHIR_UPDATE_VIEW_BASELINES=1` rewrites and fails by design.
- Recall and ingested-graph output are not frozen: under the deterministic provider they are stable within one process but not across fresh ingests (RELATES_TO `episodes` order, `build_context` memory order and `token_estimate`). A fixed-graph fixture (`recall_graph.json`, loaded instead of re-ingesting, clock pinned) removes the ingest variance, but recall still varies on it (`fetch_temporal_facts` has no ORDER BY), fixed by PR #1162 (#1161, which also fixes the uuid tie-breaks). `recall_results.json` is generated with that fix and frozen. `MENHIR_REBUILD_RECALL_GRAPH=1` now rebuilds the graph fixture, separately from `MENHIR_UPDATE_VIEW_BASELINES`; see the fixtures README.

## 2026-12-02 - Recall tie-breaks no longer depend on random uuids or Neo4j row order (#1161)

- `infrastructure/memory_queries.py`: `search_episode_embeddings` breaks cosine ties on `reference_time` (newest first), then `content`, `session_id`, `source`, then `uuid`; `fetch_temporal_facts` now has an `ORDER BY` (undated edges last) (it had none, so its row order was Neo4j's execution order and changed between loads of the same graph).
- `services/recall_policies.py`: `_build_temporal_facts` orders facts that share `created_at` by fact text and times before the newest-five cap.
- `services/recall_pipeline.py`: the source-memory display sort and `recall_history` break equal `reference_time` on content before uuid.
- `services/scoring_service.py`: equal `final_score` falls back to retrieval score within one score kind (scales differ across kinds), then name, content, uuid (it kept upstream arrival order). `SourceMemory` docstring updated.
- `tests/test_recall_deterministic_ties_1161.py`: swaps uuids and arrival order at each site, including `recall_history` and the retrieval-score tie-break; 9 of 16 fail on main. The fixed-graph recall test in #1160 passes its determinism gate with it (4 of 4 runs) and fails it without.

## 2026-12-02 - Client release workflow (#1156)

- Decided 2026-12-02: the client stays in the Menhir repo (`client/`) and is released as its own PyPI project on `client-v*` tags, not split into a standalone repo: the contract test against the server only works in the same tree, and one consumer does not justify a second repo. Revisit when it gets its own maintainers or cadence, a second-language client, or a stable API.
- Runbook: `docs/runbooks/release.md`, "Releasing the client".

## 2026-12-02 - #725 follow-ups #1145, #1146, #1154

- Decided 2026-12-02: the retained-work pass moves from scheduler start into a background lane job (not a startup time budget, which re-asks held items and can stall); a malformed retained row is quarantined and skipped (not skip-and-report); each host's pass report is stored in Neo4j and shown by `menhir projections list` and scheduler status.
- Runbook: `.agent/workflows/operations_runbook.md`, held projection work section.

## 2026-12-02 - #725 Phase 5: client package (core profile)

- `client/` holds `archolith-menhir-client` (D7: a separate package). Scope decided 2026-12-02: the `core` tool profile only; curate, operate and admin stay on MCP and the CLI.
- No PyPI publish yet: a release workflow for the client needs approval first.

