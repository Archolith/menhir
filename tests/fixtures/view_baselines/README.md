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

## NOT frozen: recall and ingested-graph output (stop condition)

`test_recall_baselines_live.py` ingests through the loopback `DeterministicProviderHandler` with rerank
pinned off and `update_access=False`. Within one process the output is identical (that gate is kept).
Across fresh ingests it is not: RELATES_TO `episodes` list order, memory order in the `build_context`
block and `token_estimate` differ, so no golden is written. Nothing is sorted or loosened to hide it.
Fixing it is a product change, out of scope here. The rerank-on variant only runs when
`MENHIR_A0_RERANK_MODEL_DIR` is set (never downloaded).
