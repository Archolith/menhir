# ADR 0026 — Graphiti as a Soft Fork with Native Hooks

- **Status:** ACCEPTED retrospectively (2026-12-18). Records how Menhir already depends on and
  changes Graphiti. The move to Graphiti 1.x is open and is recorded under Open owner decisions,
  not decided here.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `.agent/architecture.md` (runtime stack), `scripts/bump.py`,
  `tests/test_graphiti_fork_contract.py`, [ADR 0011](0011-deterministic-versioned-replayable-ingestion.md),
  [ADR 0021](0021-one-logical-default-silo.md),
  [ADR 0027](0027-falkordblite-opt-in-embedded-graph-backend.md), #258

## Context

Graphiti does entity and fact extraction, resolution and search for Menhir. Menhir needs to
steer that work in places upstream Graphiti offers no hook: who the self entity is, which
candidates a node may merge with, how edges expire, when a publish is fenced, how large an LLM
request may get, and how search ranks full text.

The first fixes were made on the Menhir side. PR #205 stripped merge lineage from prompts inside
`graphiti_llm_adapter.py`, and project memory records a `graphiti_model_patches.py` module that
patched Graphiti functions at import. On 2026-09-30 the owner ruled that Graphiti behavior
changes belong in the fork, not in Menhir (recorded in project memory). Neither the patch module
nor the #205 filter is on `main` today.

## Decision drivers

- Menhir policy must run at the point Graphiti decides, not by rewriting its inputs or outputs
  afterwards.
- A patched library hides the real behavior from anyone reading Graphiti's code; a hook is
  visible in both places.
- Replay and receipts (ADR 0011) need the exact Graphiti code that ran to be known and fixed.
- Upstream changes must stay adoptable without losing Menhir's hooks.

## Decision

1. **Menhir depends on the Archolith soft fork of `getzep/graphiti`.** It is published to PyPI
   as `archolith-graphiti-core` and still imports as `graphiti_core`. `pyproject.toml` pins it
   with `==`, and `uv.lock` plus `.agent/architecture.md` record the wheel's SHA-256 and the
   fork commit.
2. **Graphiti behavior changes go into the fork, natively.** Each is merged on the fork's single
   `menhir/main` branch, released from a tag to PyPI, and adopted by bumping Menhir's pin with
   `scripts/bump.py fork`. Menhir does not monkeypatch `graphiti_core` or rewrite its prompts and
   requests to change its behavior.
3. **Menhir calls the fork through explicit seams.** On `main` these include
   `graphiti_core.identity_gate`, `graphiti_core.node_pre_resolution`,
   `graphiti_core.extraction_routing`, `graphiti_core.llm_client.request_guard`,
   `graphiti_core.ingestion.change_set`, `graphiti_core.fulltext_ranking` and
   `graphiti_core.nodes.set_entity_record_group_id_resolver`. Menhir's policy lives in its own
   modules (for example `infrastructure/graphiti_resolution_policy.py`) and is passed in.
4. **A mixed install fails loudly.** If another package overwrote the fork's shared
   `graphiti_core` files, the adapter raises an `ImportError` that names the pin and says to use
   a fresh virtual environment (`graphiti_llm_adapter.py`,
   `tests/test_graphiti_fork_contract.py`).
5. **The live pin is named only where the bump script edits it.** `scripts/bump.py`
   `FORK_VERSION_FILES` lists those files and counts, and `tests/test_bump.py
   test_fork_file_table_is_complete` fails on any other mention. ADRs and other docs describe
   the fork without the pin string.

Recorded practice on the fork side, from project memory and not checked in the fork repository
here: upstream syncs merge with a merge commit rather than a squash, so upstream history stays
traceable.

## Considered alternatives

- **Plain upstream Graphiti.** Not chosen. It has none of the seams above, so Menhir policy
  could not run where Graphiti decides.
- **Patch Graphiti from Menhir** (adapter rewrites, import-time monkeypatches). Tried first and
  rejected by the owner on 2026-09-30: the behavior lives in two places and breaks silently when
  Graphiti changes.
- **Move to upstream Graphiti 1.x now.** Not taken yet; see Open owner decisions.

## Consequences

- Every Graphiti change takes a fork release and a Menhir pin bump. That is slower than a local
  patch, but the code that runs is always the code in the fork at the pinned tag.
- The fork carries a merge cost on every upstream sync.
- A hook is a contract between two repositories: removing or renaming one needs a fork release
  and a Menhir change together.
- Engine-specific fork code is held to the same rule. The stale-save expiry guard is still
  Neo4j-only in the fork (#258), which matters for ADR 0027.

## Open owner decisions

- **Moving to Graphiti 1.x.** A 2026-12-17 review (kept in the Archolith workspace, not in this
  repository) found that upstream `graphiti-core` 1.0.1 is a rewrite with none of the fork's
  seams and a new constructor, search and persistence API; Menhir would fail at import. The
  recorded plan is a slim fork re-ported onto 1.0.1 that carries only the seams Menhir needs and
  the Neo4j edge-save fixes, estimated at 15 to 25 engineer-days. Nothing of it is built. Which
  seams survive is not decided.
- **Order of releases.** Decided 2026-12-17 (project memory): the default-silo cutover ships
  first (Release A, ADR 0021) and may carry the `group_id` move to a named default group; the
  Graphiti 1.x switch (Release B) is code only. The `group_id` move must ship before or with
  Release B, because 1.0.1 rejects an empty `group_id`. The same review adds that the move must
  cover `NULL` as well as `""`, and that unscoped reads need explicit group lists. Whether the
  move rides with Release A is still open.
- **Stale wording.** `pyproject.toml` and `.agent/architecture.md` still describe the fork as
  based on Graphiti 0.31.2, while the pinned line is 0.32.1; project memory records an upstream
  v0.32.1 sync (fork PR #35, 2026-11-25; adopted in #988). Corrected in #1447.

## Evidence in the repository

- `pyproject.toml` (fork dependency and its comment)
- `.agent/architecture.md` (runtime stack: fork tag, commit and wheel hash)
- `scripts/bump.py` (`fork` command, `FORK_VERSION_FILES`, `FORK_WHEEL_HASH_FILES`)
- `tests/test_bump.py` (`test_fork_file_table_is_complete`)
- `tests/test_graphiti_fork_contract.py`
- `src/menhir/infrastructure/graphiti_llm_adapter.py` (mixed-install guard)
- `tests/infrastructure/test_merge_lineage_prompt_policy.py` (the Menhir-side filter stays gone)
- `src/menhir/infrastructure/graphiti_resolution_policy.py`
- `src/menhir/infrastructure/graphiti_client_construction.py`

## Non-goals

This ADR does not choose the 1.x seams, schedule Release B, or decide which graph engine Graphiti
runs on (ADR 0027).

## Amendment 2026-12-28: hooks that moved into Menhir, hooks that stayed

The decision above stands. Two seams that the decision lists as fork hooks no longer live in the
fork. The rest do. This section records where each one is checked in the code.

- **Full-text ranking is Menhir's.** The fork has no `graphiti_core.fulltext_ranking` module and
  Menhir imports none. The ranker is `infrastructure/graphiti_keyword_search.py`, which ranks the
  entity, fact, episode and community keyword lanes in Python after the database narrows the
  candidates. The replay seam that records and serves those rankings is
  `infrastructure/graphiti_fulltext_ranking.py` (`FulltextRanking`, `fulltext_ranking`,
  `ranked_fulltext_lane`), bound by `capture_candidates` in `graphiti_candidate_capture.py`.
  `tests/test_fulltext_ranking_search_path.py` covers the path.
- **Vector search is Menhir's too, through `SearchOperations`.** Graphiti routes its search
  primitives through the driver's `search_ops`. Both drivers Menhir builds override that property
  with one `MenhirSearchOperations` instance for the driver's life
  (`infrastructure/graphiti_vector_search.py`; `neo4j_backend/__init__.py` and `falkor.py`). It
  answers the two vector searches from a Neo4j vector index when that is usable and hands the rest,
  and every vector search it cannot answer from the index, to the stock base class. The four
  keyword lanes go to `graphiti_keyword_search`.
- **Hooks that remain in the fork.** `Graphiti(...)` still takes `single_episode_extraction_hook`,
  `identity_gate_hook`, `candidate_filter_hook`, `node_pre_resolution_hook`, `edge_expiry_hook`,
  `edge_invalidation_hook`, `preserved_edge_attributes` and `batch_edge_dedupe`.
  `add_episode(...)` still takes `publish_fence`, `new_episode_uuid`, `resolution_trace`,
  `uuid_seed`, `uuid_seed_preserve` and `prompt_attributes`. The two tuples
  `FORK_HOOK_PARAMETERS` and `FORK_PUBLISH_PARAMETERS` in
  `infrastructure/graphiti_client_core.py` are the list. Menhir also still imports
  `graphiti_core.identity_gate`, `graphiti_core.node_pre_resolution`,
  `graphiti_core.extraction_routing`, `graphiti_core.llm_client.request_guard`,
  `graphiti_core.ingestion.change_set` and `graphiti_core.nodes.set_entity_record_group_id_resolver`.
- **Start-up refuses a package without them.** Two guards, both in the fork's own contract:
  `graphiti_client_core.py` raises `ImportError` at import when the installed `graphiti_core` lacks
  `GraphitiRequestTooLargeError` (the mixed-install case), and `require_graphiti_fork_hooks` raises
  `RuntimeError` at client construction when `Graphiti.__init__` or `add_episode` lacks any name in
  the two tuples above. `import` of `menhir.infrastructure.graphiti_client` fails first;
  construction fails second. `tests/test_graphiti_fork_contract.py` covers the import guards and
  `tests/test_graphiti_fork_hook_check.py` covers the hook check.
- **Groups are explicit, and the empty string is a real group.** `''` is Graphiti's default group
  partition and is kept as sent: never widened to every group, never dropped
  (`domain/namespace.py`, `_GRAPHITI_DEFAULT_GROUP_ID`). An empty allowlist `[]` authorizes nothing
  and reads nothing. The fork's `search` refuses `group_ids=None`, so an unscoped read does not
  reach it: Menhir runs its own lane, `_unscoped_search` in
  `infrastructure/graphiti_client_search.py`, which calls Graphiti's `edge_search` and `node_search`
  directly with no group ids over every group. `_real_search` dispatches on the three cases, and
  `tests/test_search_unscoped_group_ids.py` plus `tests/test_search_group_ids_parity.py` cover them.
