# ADR 0027 — FalkorDBLite as an Opt-in Embedded Graph Backend

- **Status:** ACCEPTED (2026-12-18) for opt-in use on Linux and WSL2. Parity with Neo4j is not
  proven, so whether FalkorDBLite can become supported for production or the default is open and
  recorded under Open owner decisions, not decided here.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** #109, #1158, #1175, #1197, #1203, #1220, #258,
  `.agent/reference/menhir-falkordblite-compatibility.md`, `docs/post-install.md`,
  [ADR 0004](0004-single-runtime-owner-and-backend-first-access.md),
  [ADR 0022](0022-neo4j-for-meaning-sqlite-for-operations.md),
  [ADR 0026](0026-graphiti-soft-fork-with-native-hooks.md)

## Context

Neo4j is a separate service that a new user must install and run before Menhir starts. Issue
#109 asked whether FalkorDBLite, which embeds FalkorDB in the Python process's own Redis, could
give a zero-config local graph instead.

The compatibility work found real gaps. FalkorDB has no callback transaction with rollback
(`MULTI`/`EXEC` does not roll back), some Cypher differs from Neo4j 5, and there is no native
Windows wheel. Its 2026-11-04 decision blocked production enablement; the 2026-11-05 review
allowed one internal Linux path through the existing repository and Graphiti seams instead of
more standalone proofs. That path now runs queued ingestion, enrichment and recall on one shared
graph, and setup can choose it.

## Decision drivers

- A first run should not require a separate database service, where the platform allows it.
- Correctness must match Neo4j before the embedded engine is called supported; a fast path that
  loses writes is worse than an install step.
- One codebase: the engine difference should sit in a few named places, not in parallel copies
  of every query.
- Menhir should not take on maintenance of a database engine.

## Decision

1. **Neo4j 5 stays the default.** `resolve_effective_backend` falls back to `neo4j`
   (`config/graph_backend_config.py`). Native Windows and Linux below glibc 2.34 must use Neo4j;
   setup refuses Falkor there (`cli/cli_setup_falkor.py`). macOS is offered with a warning as
   untested.
2. **FalkorDBLite is opt-in.** It comes from the optional `falkor` extra with an exact
   `falkordblite` pin, is selected by `menhir setup --backend falkor` or
   `MENHIR_GRAPH_BACKEND=falkor`, and setup checks the installed version with
   `falkor_runtime_status`. Menhir
   ships no FalkorDB or Valkey binaries and builds no custom wheels; the licenses of what the
   extra pulls in are listed in `docs/post-install.md` (owner decision 2026-12-07, project
   memory).
3. **It runs inside Menhir through the same seams as Neo4j.** `FalkorLiteRepository`
   (`infrastructure/falkor.py`) owns one file and server and hands Graphiti's Falkor client the
   same graph. There is no separate adapter service and no Neo4j emulation layer.
4. **No silent transactions.** Arbitrary multi-statement callbacks are refused before they run.
   Work that must be atomic gets an operation-specific native command (document, binding and
   project publication, erasure, the projection queue).
5. **Dialect differences live in one module.** `infrastructure/cypher_dialect.py` renders each
   construct that differs (element identity, current instant, string checks, dynamic labels,
   dynamic keys), and `tests/infrastructure/test_cypher_dialect_live.py` checks each one on both
   engines.
6. **Menhir does not fork FalkorDB** (owner decision 2026-12-08, project memory). Gaps are
   worked around in the dialect module and reported upstream. Forking is reconsidered only if a
   gap is central to Menhir, refused upstream and has no equivalent.
7. **#109 closes on parity, not on availability** (owner decision 2026-12-08, project memory).
   It closes when FalkorDB matches Neo4j and the code structure keeps both engines in step; the
   routing and write-plan work in #1158 and #1175 is in scope. Closing it at "opt-in supported"
   was considered and rejected.

## Considered alternatives

- **Make FalkorDBLite the default now.** Not chosen: parity is unproven and native Windows has no
  wheel.
- **A separate adapter service, or emulating Neo4j over FalkorDB.** Rejected in the 2026-11-04
  compatibility review in favor of an internal backend reusing Graphiti's Falkor provider.
- **Fork FalkorDB to close the gaps.** Rejected 2026-12-08; see item 6.
- **Bundle custom runtime wheels or binaries.** Rejected 2026-12-07; see item 2.
- **Close #109 once opt-in works.** Rejected 2026-12-08; see item 7.

## Consequences

- Two engines must be tested. Every query that differs goes through the dialect module, and new
  graph work has to say how it runs on both or refuse on Falkor.
- Falkor users get explicit refusals where an operation has no native owner yet, rather than a
  partial write.
- Native Windows users keep the Neo4j install step.
- Graphiti code that is Neo4j-only (the stale-save expiry guard, #258) is a parity gap that has
  to be closed in the fork (ADR 0026).

## Open owner decisions

- **Parity with Neo4j is not proven.** #109 is open, and so are #1158 (typed backends that
  reject missing operations), #1175 (one shared write plan), #1197 (qualify Graphiti enrichment
  and fenced publication through the normal runtime), #1203 (one database path for runtime and
  setup) and #1220 (vector index dialect). The architecture notes still list scalar, erasure,
  recovery and query parity and cross-engine recovery as open. Whether and when Falkor becomes
  supported for production, or the default, is not decided.
- **Native Windows.** No FalkorDBLite wheel; it stays unqualified there.
- **Large atomic commands.** Project memory records an upstream FalkorDB report (#1482 in the
  FalkorDB repository, not checked here) of memory exhaustion on large single queries, which
  bears on the one-command atomic writes in item 4.
- **Stale references on `main`.** The runtime-stack paragraph in `.agent/architecture.md` still
  says the Falkor path "is not exposed by CLI/environment configuration", which setup and
  `MENHIR_GRAPH_BACKEND` now do. The `cypher_dialect.py` docstring cites #1220 and #1221, which
  are Forgejo numbers from before the move to GitHub; per #1245 they are #1216 and #1217. Both
  are corrected in #1447.

## Evidence in the repository

- `pyproject.toml` (`falkor` extra)
- `src/menhir/config/graph_backend_config.py` (`SETUP_BACKENDS`, default, `falkor_runtime_status`)
- `src/menhir/cli/cli_setup_falkor.py` (platform refusal)
- `src/menhir/infrastructure/falkor.py` (`FalkorLiteRepository`, callback refusal)
- `src/menhir/infrastructure/falkor_backend/`
- `src/menhir/infrastructure/cypher_dialect.py`
- `tests/infrastructure/test_cypher_dialect_live.py`,
  `tests/infrastructure/test_falkor_named_operation_parity.py`
- `.agent/reference/menhir-falkordblite-compatibility.md` (Decision, 2026-11-05 review)
- `.agent/architecture.md` (runtime stack)
- `docs/post-install.md` (backend choice, licenses)

## Non-goals

This ADR does not set a date for Falkor parity, pick which open issue lands first, or change the
default engine.
