# View baselines (#727 A0)

Golden files that freeze today's stored-View output before the A4/A6 projection-lifecycle refactor.
Tests live in `tests/view_baselines/`. All goldens are normalized JSON (sorted keys, LF).

## Regenerating

    MENHIR_UPDATE_VIEW_BASELINES=1 python -m pytest tests/view_baselines [--run-online] -q

An update run rewrites the goldens and then FAILS by design. Rerun without the flag; it must pass with
no file change. A baseline diff in a PR must be explained in the PR description.
Online goldens need `MENHIR_TEST_NEO4J_URI` (disposable instance; the fixtures wipe it).

## What each golden freezes

- `fold_assertions`, `rebuild_scalar_state_{off,on,match}`, `rebuild_scalar_history_{off,on,match}`,
  `fold_timeline`: offline fold output for the shared corpus (`corpus.py`).
- `stored_scalar_state`, `stored_scalar_history`, `stored_counted`, `stored_raw_properties`,
  `stored_timeline_counter`, `stored_admission_audit`: live stored Views after planting the corpus.
- `erasure_after`: state after `erase_namespace` (target empty for all kinds; the other namespace
  byte-identical before and after).
- Zero-extension parity (`test_zero_extension_parity.py`): pinned KINDS map, empty `RuntimeExtensions`,
  the 14 scheduler jobs and no projection lanes; plus a live check that unregistered projection work
  stays pending and leaves built-in Views untouched.

## Counting-mode namespaces

`a0-base-a` counting on, `a0-base-b` counting off, `a0-count-match` count_match=True. Timeline episode
ids are namespace-prefixed so erasing one namespace cannot affect another.

## admission_audit decision: INCLUDED

One `record_admission_audit` call with the production kwargs from `ingest_intake.py` (denial,
namespace `agent-status`, no turn evidence) reproduces the production shape. Only the random
`verdict_id` is renumbered and `valid_at` (wall clock) is masked.

## Masked volatile fields

uuids become `<uuid:N>` by first appearance (corpus subject uuids are kept verbatim); `created_at`
style wall-clock keys become `<ts>`; admission_audit `valid_at`; scalar_history `view_sig` /
`sh_signature` and `history_signature` (digests of random assertion ids) become `<opaque>`.

## Recall on a FIXED graph (needs the #1161 fix)

`recall_graph.json` is a complete export of the graph after the ingest + `populate` step (all nodes with
labels and properties, uuids and embedding vectors included; all relationships; both namespaces),
written by `tests/view_baselines/graph_fixture.py` (`export_graph` / `load_graph`; round trip tested).
`test_recall_frozen_on_fixed_graph` loads it (schema bootstrap first, on the empty database) and never
ingests. `MENHIR_REBUILD_RECALL_GRAPH=1` ingests fresh, rewrites the graph fixture and fails by design;
a rebuild changes every uuid, so `recall_results.json` must then be regenerated with
`MENHIR_UPDATE_VIEW_BASELINES=1`, which on its own rewrites only that golden from the committed graph. Wall-clock reads on the recall path are pinned by `frozen_clock` (recency `days_ago`, the
expiry/authority `as_of`); `build_context` touches `last_accessed` with the Neo4j server clock, so the
graph is reloaded after each `build_context`. The golden does NOT cover ingest determinism, which is
tracked separately. Before the #1161 fix (PR #1162), the order of tied source-time evidence differed
between loads of this graph (`memory_queries.fetch_temporal_facts` had no ORDER BY and
`recall_policies._build_temporal_facts` sorted on a tied `created_at`). `recall_results.json` was
generated with that fix and reproduced in two fresh processes. The test stays `xfail(strict=True)`
until the fix is on main: it then XPASSes, the strict marker fails CI, and the marker is removed.

## NOT frozen (historical note): recall over a fresh ingest

`test_recall_baselines_live.py` ingests through the loopback `DeterministicProviderHandler` with rerank
pinned off and `update_access=False`. Within one process the output is identical (that gate is kept).
Across fresh ingests it is not: RELATES_TO `episodes` list order, memory order in the `build_context`
block and `token_estimate` differ, so no golden is written. Nothing is sorted or loosened to hide it.
Fixing it is a product change, out of scope here. The rerank-on variant only runs when
`MENHIR_A0_RERANK_MODEL_DIR` is set (never downloaded).
