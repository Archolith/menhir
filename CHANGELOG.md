## 2026-12-13 - Hosted repositories, remote binding hosts and one identity per structure name

- Operators can register a repository the server hosts: `host_repository(remote_url)` and
  `unhost_repository(remote_url)` (operator tier) and `list_hosted_repositories`. The registry is
  the Part 1 repository subset in the graph on both backends: `(:Repository {hosted})` with a
  `(:RepositoryAlias {kind:'remote', key})` keyed by `remote_key`, uniquely constrained. Hosting is
  idempotent; unhosting leaves existing projects alone.
- Identity bindings can now live on a remote host: `remote_host(label)` returns `remote:<label>`
  (label `[a-z0-9][a-z0-9.-]{0,63}`), which can never equal a server hostname. The host is threaded
  through `bind_project_identity`, `lookup_project_root_binding`, `active_project_id_for_root` and
  the backends' `write_project_structure`; every existing caller keeps the server host.
- `settle_remote_checkout` binds a client checkout without reading the filesystem or running git:
  only a hosted repository, a new `(host, root)` is minted, a binding naming another repository is
  refused and never rebound. Nothing calls it yet; applying observations is the next phase.
- Behaviour change for every structure write, local included: a structure name belongs to one
  active identity. A write is refused with `StructureNameOwned` when another project id whose
  binding is still `bound` already owns the name; a superseded owner (after `identity_action=new`)
  may be replaced.
- Concurrency fix: on Neo4j two different identities publishing the same unclaimed structure name
  at once could both commit a project entity (each locked only its own identity). A name-bearing
  write now first takes an exclusive `(:StructureNameLock {name})` (unique constraint
  `structure_name_lock_unique`, created by the schema bootstrap), then the identity guard, so the
  loser is refused with `StructureNameOwned`. Lock order is name, then identity.
- Tests: `test_p3a_remote_identity.py` (offline) and `test_p3a_remote_identity_online.py` (CI
  online job), `test_hosted_repository_registry*.py`; tool inventory lists gained the three tools.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - A linked Git worktree can be ingested as its own project

- `ingest_project` (and the structure watcher) now accept a live linked worktree as a project of its
  own. The first ingest returns `needs_decision`, like any new directory; an operator
  `identity_action=new` gives it its own identity bound to that directory. Nothing adopts or touches
  the primary checkout's project, and a worktree whose folder name matches an already-recorded
  project still needs a distinct `name`.
- Submodules, stale or unresolvable worktrees and directories missing on the host are still refused.
  A write whose directory changed kind since the scan started is refused.
- `normalize_repository` moved to `domain/repository_identity.py` as `remote_key` (same behaviour;
  the old name remains an alias).

## 2026-12-13 - One file-selection ruleset for local ingest and client scans

- `ProjectScanner.scan` now selects files exactly as the client observation scan does, so
  `ingest_project` and `menhir sync --observation` index the same files and report the same
  `omitted_files`. Inside a Git work tree that does not ignore the directory (linked worktrees
  included) the candidates are tracked files plus untracked files Git does not ignore
  (`git ls-files`); elsewhere the walk applies the root's own `.gitignore`. Both modes omit
  secret-named files (`.env`, keys), symlinks and junctions, reserved, `:` and case-colliding
  names, and files over 2 MB, and count them. Git mode needs the git executable; without it
  the scan uses the walk with the root `.gitignore`. Other git failures (timeout, non-zero
  exit, unreadable index, unmerged entries) refuse the scan. Behaviour change for local ingest: secret-named and oversize files and
  in-root file symlinks are no longer indexed, untracked files in a repository now are, and a
  parent repository's ignore rules apply to a subdirectory scanned on its own.
- `scan_observation` is the shared scan plus client-only refusals (transfer limits, missing
  parser). `snapshot/observation_scan._Selector`, the tracked-files helper and the "no tracked
  files" refusal are gone. A `go.mod` is read through the scan reader and only when selected.
  Scanner schema version 14 invalidates stored fingerprints so projects re-scan.
- `tests/test_scan_selection_parity.py` asserts both paths produce equal results; it replaces
  `test_local_scanning_is_untouched_by_this_work`.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Preview and stage project structure from a local scanner

- Added a standalone scanner and `menhir sync . --check --observation` for offline review.
  Use `--send-observation PROJECT_KEY` to send structural metadata to an enabled MCP receiver.
  A validation receipt leaves the graph unchanged. Plain sync still uploads source archives.
- The observation is lossless for the scan: it carries signatures, first docstring lines,
  descriptions, decorators, overloads, every edge and all coverage lists, and
  `observation_to_scan` rebuilds the `ProjectScanResult` so remote and local ingest write the
  same graph. Validation enforces safety bounds and refuses the whole observation instead of
  dropping rows. No file contents or source bodies are sent. A signature ends where the
  declaration's body begins (tree-sitter languages cut at the body node, whitespace collapsed,
  160 characters at most); a declaration with no body keeps its first source line. Scanner
  schema version 13 invalidates stored fingerprints so projects re-scan.
- Local `ingest_project` continues to use the shared scanner directly.

## 2026-12-13 - Test suite speedups: shared source corpus, timing lane by file, shared Neo4j driver

- `tests/_census_corpus.py`: `src/menhir/**/*.py` is read and parsed once per
  process (once per xdist worker, no on-disk cache) and shared by the census
  tests that used to re-walk and re-parse it. Assertions unchanged.
- The `timing` lane collects only the files in `tests/timing_files.txt`
  instead of the whole suite (`pytest -m timing $(cat ...)` in the offline,
  platform and online jobs of both workflows);
  `tests/test_timing_lane_files.py` fails if a `timing` test exists outside
  that list.
- `tests/conftest.py`: one Neo4j driver per worker (`_session_neo4j_repo`);
  the per-test `DETACH DELETE` is unchanged.
- Load flakes: `test_telemetry_stats::test_respects_since_hours` waits for the
  off-loop telemetry writer, the 402 breaker test's `add_episode_with_timeout`
  bound is 60 s instead of 5 s, and `test_large_prose_scans_quickly` (1 s wall
  bound) moved to the timing lane. No assertion changed.

## 2026-12-13 - CI: merge_group trigger and e2e_only dispatch

- `.github/workflows/tests.yml` (and the synced `.forgejo` copy) gains a
  `merge_group` trigger: every job that runs on a pull request runs on a
  merge-queue entry (`pr_scope.sh` already treats any non-PR event as a
  full run; `stdio-e2e` stays skipped as on a PR). merge_group runs are
  never cancelled (`cancel-in-progress` stays PR/push only).
- `workflow_dispatch` input `e2e_only` (boolean, default false): true runs
  only `stdio-e2e`; lint, quality-ratchet, offline-tests,
  offline-tests-platforms and online-tests are skipped. Empty on every
  other event, so push, pull_request, merge_group and schedule behave as
  before. `online-tests` has no `needs:`. `test_ci_pr_scope.py` covers
  merge_group.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Split recall_pipeline into core and topic modules

- `src/menhir/services/recall_pipeline.py` (2,549 lines) is now a
  facade re-exporting the full original surface (private names
  included) from `recall_pipeline_core.py` (constants, `_LaneSnapshot`,
  slot/lane helpers; logger name preserved), `_notes`, `_sources`,
  `_history` and `_run` (`run_recall` + `_run_recall`). Bodies moved
  verbatim. `_run_recall` is a single ~1,870-line function, so
  `recall_pipeline_run.py` stays near 1,970 lines; decomposing it needs
  body edits and is left for a separate change.
- Test seams retargeted to the owner module: `days_ago`,
  `_run_recall` and `_STALE_LEAD_ATTR_LIMIT` patches now target
  `recall_pipeline_run`; the cf106 and self-identity source scans read
  `recall_pipeline_run.py`; the memory-retire census keys point at
  `recall_pipeline_sources.py` / `recall_pipeline_history.py`.
  `scripts/quality_ratchet_baseline.json` redistributed with rule
  totals and import-cycle count unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Split settings_model into core and topic modules

- `src/menhir/config/settings_model.py` (1,261 lines) is now a facade
  holding the `MemorySettings` field declarations and
  `retrieval_tuning`, re-exporting the full original surface from
  `settings_model_core.py` (env-value parsers, reconcile/loopback
  constants) and composing two mixins: `settings_model_validation.py`
  (`__post_init__` bounds/cross-field checks) and `settings_model_env.py`
  (`from_env`), largest 557 lines. Bodies moved verbatim; field order,
  defaults, `__init__` signature, repr and `from_env()` output are
  identical to main under a cleared `MENHIR_*` environment.
- Env-var census (`tests/_feature_flag_contract.py`,
  `test_feature_flag_registry.py`, the e2e `validate_registry`) and the
  `test_gate_relaxations` source scans retargeted to the settings_model
  module set. `scripts/quality_ratchet_baseline.json` regenerated with
  rule totals unchanged.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-13 - Docs: describe the code layout after the god-file decomposition

- `.agent/work-sections.md`, `.agent/architecture.md`, `docs/your-data.md` and
  `.agent/workflows/troubleshoot_enrichment_stalls.md` now name each split
  facade together with its `<stem>_<topic>.py` submodule family (globs where
  they match exactly the facade and its own modules), and architecture.md
  explains the facade convention and that tests patch the owner submodule.
- Removed the leftover "(stacked)" markers from the split entries in
  `CHANGELOG.md` and `CHANGELOG-archive.md`.
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

## 2026-12-12 - Split mcp/contracts into core and topic modules

- `src/menhir/mcp/contracts.py` (973 lines) is now a facade
  re-exporting the full original surface from `contracts_core.py`
  (JSON helpers, `ToolScope`, tier allow; logger name preserved)
  and five modules (`_query_auth` — allowlist cache/proxy and the
  mutable add_memory rate-limit state with its mutators, `_scope`,
  `_resource`, `_metadata`, `_tool`), largest 390 lines. Bodies
  moved verbatim; module name set (68) and all signatures unchanged.
- Test seams retargeted from the facade to the resolving
  submodules (81 `monkeypatch.setattr(contracts, ...)` sites across
  20 files, plus `patch.object`/string-target forms in the
  cf118/precompute/destructive-audit tests, the cf89 sweep-cursor
  assignments and cf115 source scan); the REST-route bind fixture
  also patches the facade names `route_tools` resolves at call time.
  `scripts/quality_ratchet_baseline.json` redistributed with rule
  totals unchanged (import-cycle modules +2).
- `CHANGELOG-archive.md` — oldest entry moved out of the active changelog.

