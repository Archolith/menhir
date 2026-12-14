# Changelog

Older entries: [`CHANGELOG-archive.md`](CHANGELOG-archive.md).

The legacy `user` extraction prompt work in the archive is marked "Superseded by `automatic-memory-v1` on 2026-09-06". `tests/test_canonical_self_contract_docs.py` checks for that phrase in this file.

## 2026-12-14 - Client sync functional-test fixes

- Endpoint structure paths are `endpoint:{file}:{route}` (`structure_queries_project.py`, same as `snapshot_structure.py`); the `endpoints` read orders by `n.name, n.structure_path`. Old route-only nodes go with the complete-scan endpoint prune.
- Symbol reads that sort by `symbol_line` add `name`, then `structure_path` (`graph_structure_reads.query_context`, `neo4j_backend/entity_reads.query_symbols`, `falkor_backend/backend_reads`).
- `_STRUCTURE_NAME_OWNERSHIP_CYPHER` also gates a rename (`renamed_owners = 0`: no project entity for this `project_id` under another `structure_project`). On a refused statement `raise_if_structure_renamed` raises `StructureNameConflict` (a `StaleStructureScan`); `observation_apply` maps it to `observation.name_conflict`. Used by `lock_structure_project`, `refresh_indexed_binding` (native) and the Falkor publication statement.
- `query_structure` `projects` lines carry ` [last write: by= auth= source=]` from `last_write`.
## 2026-12-14 - Default namespace in scalar recall suppression (#1277)

- `typed_assertion_write_repository.py` matches both default spellings on stale and current assertions and their scalar view.
- `test_scalar_view_suppression_provenance_live.py` checks query scope and mixed-spelling suppression.

## 2026-12-13 - Agent-tier observation tools, held-bytes staging quotas, write attribution (P4)

- `mcp/tools/ingest/observation_staging.py`: `_ObservationTool.required_tier = "agent"`, scope `menhir:write` (all five tools). `api/routes_support_admin.py`: `apply_project_observation` moved to `_OP_TIER_AGENT`. Snapshot staging, `host_repository`, `unhost_repository` stay operator.
- `snapshot/receive.py` / `receive_records.py`: `StagingQuotas.max_staged_bytes_per_principal` (`principal_cap_bytes`: explicit value, else `min(512 MiB, disk_budget_bytes)`; explicit value above the budget raises `ValueError`). `_held_bytes`: RECEIVING = `declared_bytes`, otherwise on-disk blob size. Checked in the begin pre-check and in `_verify_reservation` (reserve, then verify, back out on violation). Code `ERR_PRINCIPAL_BYTES = snapshot.upload.staged_bytes_for_principal`. No lock file.
- `snapshot/receive.py` race fix: `_reclaim_orphans` removes a recordless dir only when the newest mtime of the dir and its entries is older than `ORPHAN_GRACE_S` (60 s, judged against `time.time()`, since mtimes are wall-clock and the injected clock may be fake); `_verify_reservation` reads via `_records_for_verify` / `_read_record_strict` (absent record.json skipped, present-but-unreadable retried then refused with `ERR_DISK_BUDGET`, reservation backed out). Tests: `tests/snapshot/test_staging_reservation_race.py`; the two existing orphan tests age their dir with `os.utime`.
- `infrastructure/structure_write_fence.py`: `WriteAttribution`, `record_cypher_for`; the record clause (`WITH p SET ... WITH p`, FalkorDB-safe) sets `last_write_by/source/auth/at` in the publication CAS statement. Plumbed through Neo4j and Falkor `write_project_structure` / `refresh_indexed_binding`, Falkor native publish and refresh, the scheduler watcher (`system:watcher`), the background rescan (`system:rescan`), local ingest (session id) and `observation_apply` (`observation:<upload_id>`, auth from `core/request_context.request_write_auth()` captured on the request).
- `cli/sync.py` `_remote_target(settings, observation=True)`: `menhir sync --send-observation` resolves `agent_key`, then `api_key`, then `operator_key`; plain `menhir sync` stays operator-only. Standalone `menhir_scanner/__main__.py` `_send` takes `MENHIR_AGENT_KEY`, falling back to `MENHIR_OPERATOR_KEY` (stdlib only); help text updated.
- `list_structure_projects` (both backends) returns `last_write`.
- `scanner/src/menhir_scanner/__main__.py` `_send`: success line now matches `cli/sync.py` (`Applied observation: <outcome> (project <id>, scan generation <n>)`, missing fields `unknown`, values escaped via `ascii`); `scanner/tests/wheel_smoke.py` assertions updated.
- `scanner/hatch_build.py`: the build hook raises for `version == "editable"` with a message pointing to `pip install ./scanner`; `scanner/README.md` says so. Wheel file list unchanged.
- `tests/test_cli_setup.py`: `test_check_and_diagnostics_load_the_env_file` registered no undo for `MENHIR_API_HOST`/`MENHIR_API_KEY` when absent, so the `.env` load leaked into later tests on the same worker; `_isolate_env_keys` (setenv then delenv) fixes it, with regression `test_env_file_scenario_leaves_no_environment_behind`.
- Static-key principals are self-declared: the per-principal cap is fairness, not isolation; attribution reports `self_declared`.
- Docs: `docs/hosted-repositories.md` ("Who published a project"), `docs/post-install.md`, `.agent/tasks-mcp.md`, `.agent/mcp-tools.yaml`.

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
