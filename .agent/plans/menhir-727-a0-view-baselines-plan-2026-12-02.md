---
artifact_schema: 1
artifact_uuid: 1399b6f8-49f9-4b6a-8a05-61ed2da8eca1
artifact_type: plan
artifact_status: PROPOSED
---

# Frozen View baselines before the shared projection lifecycle (#727 A0, #576 M0)

Date: 2026-12-02. Base: main `9c9f7a5e`. Branch: `test/727-a0-view-baselines`.
Issues: Archolith/menhir#727 (A0 open item "freeze comparable snapshots"), #576 (M0 "capture scalar
View and recall regression tests").

**Outcome (2026-12-02):** deliverables 1-5 implemented on `test/727-a0-view-baselines`. Deliverable 6
stopped at its determinism gate: recall and Graphiti-stage rows are identical within one process
but differ across fresh ingests (RELATES_TO `episodes` order, `build_context` memory order,
`token_estimate`), so no recall or graph golden is committed; the in-process gate is kept. Freezing
recall needs a fixed graph (load a frozen graph instead of re-ingesting) or uuid-independent
tie-breaks in the product. Follow-up done the same day: a fixed-graph fixture with the clock pinned
removes ingest variance, but recall still varies on it (`fetch_temporal_facts` has no ORDER BY). The
product fix is #1161 (PR #1162). `recall_results.json` is generated with it; `test_recall_frozen_on_fixed_graph`
stays `xfail(strict=True)` until the fix is on main, then the marker is removed.

## Why

A4 (#576 M2-M4) and A6 move scalar_state, scalar_history and counting onto the shared projection
lifecycle. A6's exit gate is "parity in tests/benchmarks". Today there is nothing to compare against:
behaviour tests assert properties, not the exact stored output. This plan records today's exact
output of every built-in View path on a fixed corpus, so a later refactor that changes any byte of a
stored View fails a test and has to justify the change.

**Test-only.** No file under `src/` changes. If a baseline cannot be produced without a source
change, stop and report.

## What exists (verified on `9c9f7a5e`)

- Built-in kinds: `ViewWriteRepositoryMixin.KINDS` at `src/menhir/infrastructure/view_write_repository.py:70-72`:
  `counter`, `timeline`, `admission_audit`, `scalar_state`, `scalar_history`.
- scalar_state / counted scalar_state / scalar_history are produced by
  `ScalarStateService.rebuild_scalar_state` (`services/scalar_state_service.py:258`) and
  `rebuild_scalar_history` (:411) from durable typed assertions via the pure
  `fold_assertions` (`domain/scalar_state_fold.py:220`). Counting is scalar_state with
  `basis="counted"` (`counting_enabled`, `count_match` on the service ctor, :194-205).
- Timeline: `fold_events_to_timeline` (`services/event_fold.py:23`), `embed=None` skips embeddings.
- Counter: `record_counter` (`infrastructure/scalar_view_repository.py:105`), written by
  `services/verifier_sync.py:213` through the adapter.
- Reads: `fetch_scalar_state` (`scalar_view_repository.py:149`), `fetch_scalar_history` (:520),
  `fetch_counter` / `fetch_timeline` / `list_views` (`view_query_repository.py:69/113/245`).
- Namespace erasure: `ErasureCoordinator.erase_namespace` (`services/erasure_coordinator.py:225`).
- Live pattern: `tests/test_scalar_view_supersession_live.py:29` (`MemoryGraphAdapter(neo4j=test_neo4j_repo)`,
  `bootstrap_phase_one()`, `activate_scalar_state()`); planting typed assertions without the LLM:
  `tests/test_counter_scalar_reconcile_live.py:34` `_plant_absolute_assertion`.
- Unknown-definition work is tested only against fakes (`tests/test_scalar_projection_reconciliation.py:190-206, 256-289`)
  and synthetic test Views (`tests/infrastructure/test_projection_lifecycle_repository.py:1036, 1177`).
  Nothing checks that real built-in Views are untouched while foreign work stays pending.
- Zero-extension parity: only `set(repo.KINDS) == set(ViewRepository.KINDS)`
  (`tests/infrastructure/test_view_kind_registration.py`). Nothing pins names to classes or the
  scheduler's job set with no extensions.
- Golden files today are hand-maintained (`tests/fixtures/ingest-stage-baseline.json`,
  `agent-boundary-baseline.json`); there is no regenerate convention.

## Deliverables

### 1. Shared corpus, normalizer and golden convention

- `tests/view_baselines/__init__.py` (empty) and `tests/view_baselines/corpus.py`: the fixed inputs.
  Fixed namespace names (`a0-base-a`, `a0-base-b`), fixed subject uuids, fixed `as_of` /
  `valid_at` datetimes (UTC), fixed episode ids. Corpus must cover, per namespace:
  - absolute scalar updates with a later supersession and an out-of-order (back-dated) assertion;
  - a retraction;
  - two scopes and two units on one attribute (distinct slots);
  - counted occurrences (increments plus one absolute reset) for counting on, off, and `count_match=True`;
  - a timeline of at least 4 typed `Event`s including two with equal timestamps;
  - one counter value.
- `tests/view_baselines/normalize.py`: `normalize(obj) -> obj` that
  - replaces volatile values with stable placeholders (`<uuid:N>` numbered by first appearance,
    `<ts>` for wall-clock timestamps written by `_now`), keeping caller-supplied fixed uuids and
    datetimes verbatim so `view_key` stays meaningful;
  - sorts dict keys and sorts lists only where order is not semantic (document which);
  - is unit-tested (`tests/view_baselines/test_normalize.py`) including idempotence.
- `tests/view_baselines/golden.py`: `assert_matches_golden(name, payload)`.
  Golden files live in `tests/fixtures/view_baselines/<name>.json` (UTF-8, `indent=2`, `sort_keys`,
  trailing newline). When `MENHIR_UPDATE_VIEW_BASELINES=1` it writes the file and then fails the
  test with "baseline rewritten; review the diff and rerun without the flag", so an update can never
  pass silently in CI. A missing golden file fails with the same instruction.
- `tests/fixtures/view_baselines/README.md`: what each file freezes, how to regenerate, and the rule:
  a baseline diff in a PR must be explained in the PR description.

### 2. Offline fold baselines - `tests/view_baselines/test_fold_baselines.py` (no marker, runs in offline CI)

- `fold_assertions` outputs for every corpus slot (counting off / on / `count_match`), serialized.
- `ScalarStateService.rebuild_scalar_state` and `rebuild_scalar_history` over an in-file fake
  `_AssertionSource` and a recording `_ViewSink` (protocols at `scalar_state_service.py:46-125`):
  golden = the exact sequence of `record_scalar_state` / `record_scalar_history` kwargs.
- `fold_events_to_timeline` with a recording sink, `embed=None`: golden = `record_timeline` kwargs.

### 3. Live stored-View baselines - `tests/view_baselines/test_stored_view_baselines_live.py` (`@pytest.mark.online`, no `needs_llm`)

Fixture as in `test_scalar_view_supersession_live.py:29`. Plant the corpus as typed assertions with
the `_plant_absolute_assertion` approach (copy the helper locally; do not import across test modules
unless it already is a shared helper). Then, through the real adapter/service rebuild entry points:

- golden `stored_scalar_state`: `fetch_scalar_state` for every slot plus `list_views(kind="scalar_state")` per namespace;
- golden `stored_scalar_history`: `fetch_scalar_history` per slot (enable `scalar_history_enabled`);
- golden `stored_counted`: counted slots with counting on and with `count_match=True` (separate namespaces or separate rebuilds; state which);
- golden `stored_timeline`, `stored_counter`: read back via `fetch_timeline` / `fetch_counter`;
- `admission_audit`: include only if a single typed `record_admission_audit` call reproduces the
  production payload shape from `ingest_intake.py:436`; otherwise record in the README why it is excluded.
- Rebuild idempotence: rebuilding a second time produces a byte-identical normalized snapshot.

### 4. Namespace erasure baseline (same live file)

Populate both namespaces, run `ErasureCoordinator.erase_namespace` on `a0-base-a` (construct it the
way `tests/test_erasure_coordinator_live.py` does), then golden `erasure_after`:
`list_views` per kind for both namespaces (A must be empty for every kind; B must equal its
pre-erasure snapshot exactly; assert both explicitly, not only via the golden).

### 5. Zero-extension parity and absent-extension work

- Offline, `tests/view_baselines/test_zero_extension_parity.py`:
  - `{name: type(kind).__name__ for name, kind in ViewRepository.KINDS.items()}` equals the five
    built-ins exactly, and `resolve_view_kinds(None)` (`infrastructure/view_kind_registry.py`) returns
    the same map;
  - with `RuntimeExtensions(())` (`src/menhir/extensions.py`) the maintenance scheduler
    (`services/maintenance_scheduler.py`, `_projection_lanes` :200, :281) builds no projection lanes
    and its job-name set equals a pinned list. Pin the list from current code; do not guess.
- Live, in the stored-View file: populate built-in Views, then queue projection work for an
  unregistered definition (`definition_id="a0.unknown"`) through the real lifecycle repository
  (pattern: `tests/infrastructure/test_projection_lifecycle_repository.py:1036`), run one maintenance
  pass / built-in drain with zero extensions, and assert:
  the unknown token is still pending (not certified, not retired, not quarantined) and the built-in
  View snapshot is byte-identical before and after.

### 6. Recall and ingested graph state - `tests/view_baselines/test_recall_baselines_live.py` (`@pytest.mark.online`, no `needs_llm`)

Recall is freezable without a live model. `DeterministicProviderHandler`
(`tests/e2e/_harness/providers.py:192`, fixture `deterministic_provider` :498,
env helper `local_provider_environment` :92) is a loopback OpenAI-compatible provider that answers
every Graphiti extraction schema plus chat and embeddings deterministically, so ingest reaches READY
and recall's query embeddings come from the same source with zero spend. Precedent for using it from
an ordinary online test outside `tests/e2e/`: `tests/test_replay_p4b_online.py:28-60`. The #469
replay work shows the embedder choke point (`infrastructure/graphiti_client.py` `_served`/`_cached`)
is the only provider seam on the query path.

- Ingest a small fixed corpus (about 8-12 turns: facts, a superseded fact, a scalar slot, a counted
  slot, two namespaces) through the real ingest path to READY under the deterministic provider.
- Golden `graph_semantic_rows`: `semantic_rows(graph, namespace)` from `src/menhir/cli/ingest_replay.py:73`
  per namespace (it already strips uuids/embeddings; reuse it, do not write a second normalizer for
  the Graphiti stage).
- Golden `recall_results`: for a fixed query list (6-10 queries, including as-of, history, a
  stale-fact query and a cross-namespace probe), the ordered results of the service-level recall
  entry point and `build_context` text. Keep content, order, authority verdicts and provenance
  pointers; round scores to 4 dp; normalize uuids. Pin recall tuning explicitly in the test
  (cross-encoder rerank off: `recall_rerank_model_dir=""` / `recall_rerank_enabled` per
  `config/settings_model.py:449-452, 803`), and freeze a second variant with rerank on only if a
  rerank model dir is configured (skip otherwise, never download).
- Determinism gate: the test runs the query list twice in one process and asserts identical output
  before comparing to the golden. If equal-score ties make order depend on random uuids, stop and
  report the tie sites; do not sort results to hide it.
- The E2E lane `tests/e2e/test_e2e_17_recall_authority.py` stays as is (CI only); these baselines
  are service-level and do not go through stdio.

## Fence

- Create only files under `tests/view_baselines/` and `tests/fixtures/view_baselines/`. Edit nothing else
  except `.agent/CHANGELOG.md` (one entry, orchestrator writes it).
- No `src/` change, no `conftest.py` change, no new marker, no new dependency.
- Do not modify existing tests.
- No real LLM, embedding or network call: sections 2-5 pass `name_embedding=None`; section 6 talks
  only to the in-process loopback `DeterministicProviderHandler`. Importing from
  `tests/e2e/_harness/providers.py` is allowed; running anything under `tests/e2e/` locally is not.

## Verification

- Offline: `python -m pytest tests/view_baselines -q` passes; running it twice gives no golden diff.
- Online (disposable Neo4j on ubuntu-server, per `IdeaProjects/.agent/workflows/remote-testing.md`):
  `MENHIR_TEST_NEO4J_URI=bolt://127.0.0.1:<port> python -m pytest tests/view_baselines --run-online -q`
  passes twice against a fresh container and once more after `docker restart` reuse.
- Flag check: with `MENHIR_UPDATE_VIEW_BASELINES=1` the suite rewrites and fails; without it, passes.
- Sensitivity check (manual, not committed): flip one fold input in `corpus.py` and confirm the
  relevant golden test fails with a readable diff, then revert.
- `ruff check --select F811,F821,ASYNC tests/view_baselines`.
- CI on the PR: offline suite plus the online lane.

## Exit

All deliverables merged; #727 A0 snapshot item and #576 M0 regression-capture item ticked with a link
to the PR; the README names the regeneration rule.
