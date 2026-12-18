# ADR 0016 — Scan Where the Checkout Lives

- **Status:** ACCEPTED (owner decision 2026-12-13). Shipped behind `MENHIR_SNAPSHOT_RECEIVE_MODE`
  (default off).
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `docs/hosted-repositories.md`, `docs/post-install.md`,
  `.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md`,
  `.agent/adr/0004-single-runtime-owner-and-backend-first-access.md`

## Context

A remote Menhir server cannot read a developer's local path, so `ingest_project` only works for
checkouts on the server. The September design uploaded a source archive for the server to parse.
That needs archive staging, extraction and a second traversal, sends source the server does not
need, and cannot see uncommitted edits the same way. The same design deferred client-produced
scans because they make completeness caller-controlled.

On 2026-12-13 the owner reversed that deferral.

## Decision drivers

- Code graphs for checkouts the server cannot reach.
- Send structure, not source.
- Keep authorization, validation, storage and publication on the server.
- A stale or malformed scan must not overwrite a newer one.

## Decision

1. **The client scans.** `menhir sync --send-observation` and the standalone `menhir-scanner` run
   the shared scanner library where the checkout lives and send a versioned structural
   observation over MCP. There is no fallback to a source archive.
2. **One file-selection ruleset** for local ingest and client scans, so both index the same files
   and omit the same secret-named, oversize and unsafe paths.
3. **The server decides.** It validates the staged upload, then `apply_project_observation`
   publishes it without reading the checkout. Only repositories an operator has hosted are
   accepted; the structure name must belong to the same identity.
4. **Never backwards.** An apply whose scan started no later than the last applied one is refused.
   Apply is idempotent per upload.
5. **Remote projects are observation-only.** The watcher, background rescan and local ingest skip
   or refuse them.
6. **Every publication is attributed** (who, source, auth kind, time) on the project identity.

## Considered alternatives

### Upload a source archive and parse on the server

Kept as the operator-tier `menhir sync`, no longer the path for client checkouts: it moves source
the server does not need and adds staging and a second traversal.

### One large MCP argument, a separate HTTPS endpoint, or Git transport

Rejected in the September design: no bounded memory or resumable retry, a second public ingress,
or Git-only machinery that does not solve project authorization.

## Consequences

- The client owns filesystem facts. A client can omit files or fabricate edges; hosting, name
  ownership, ordering and attribution limit the damage but cannot prove completeness.
- Under the shared static key the principal is self-declared, so per-principal quotas are fairness,
  not isolation.
- Not built from the plan's publication invariants: per-user private views and CI-verified shared
  promotion. An applied observation publishes the hosted project's structure directly.

## Evidence in the repository

- `src/menhir/snapshot/observation.py`, `src/menhir/snapshot/observation_envelope.py`,
  `src/menhir/snapshot/observation_scan.py`
- `src/menhir/services/observation_apply.py`, `src/menhir/services/remote_projects.py`
- `scanner/`
- `tests/test_observation_apply.py`, `tests/test_remote_project_guards.py`,
  `tests/infrastructure/test_p3b_observation_order.py`, `tests/mcp/test_observation_apply_tool.py`

## Non-goals

This ADR does not enable receive mode by default, add deltas or a client daemon, or decide CI
trust for shared promotion.
