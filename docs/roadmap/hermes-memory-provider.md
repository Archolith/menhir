# Hermes Agent memory-provider adapter

Status: Phase 1 built; P0/P1 hardening on `feat/hermes-memory-provider` (2026-11-13).

## Why

- Make existing Menhir knowledge available inside Hermes without maintaining a second, divergent memory store.
- Give Hermes a narrow, recognizable read/write interface with a clear data-sharing boundary.

## Scope

- Ship a standalone, user-installable Hermes `MemoryProvider` under `integrations/hermes/menhir/`.
- Automatically inject bounded Menhir context for substantive prompts via `/api/context`.
- Offer `menhir_recall`, `menhir_status` and an opt-in `menhir_remember` proposal tool.
- Configure a fixed Menhir REST endpoint, write namespace, client name and credentials per Hermes profile.
- Read across every namespace the credential can see; write only into the profile's write namespace.
- Keep transcript mirroring, automatic extraction, turn evidence, graph operations, and deletion **out** of Phase 1.

## Proposed design

The Hermes `MemoryManager` discovers a directory plugin and invokes the `MemoryProvider` interface.
The provider sends a single prompt query to Menhir's existing `/api/context` endpoint before an
agent turn; Hermes receives a small, clearly marked historical-context block. Explicit recall
returns compact ranked results with provenance and temporal markers. The explicit writer, disabled
by default, stages the caller's chosen episode in a private profile-local file. A subsequent,
separately authored approval turn must match its random ID, session, namespace and supplied author
identity before the adapter sends it to Menhir as `source=hermes-agent`, `role=agent`, with a
deterministic idempotency key. Rejection and expiry never write. Neither Hermes transcripts nor
tool results are ingested automatically.

Read requests carry no namespace, so Menhir searches all of them; write requests always carry the
profile's write namespace (default `hermes`). The adapter enforces this split, not the server: the
credential could write elsewhere, and a server-side namespace pin on this client would override
both directions and narrow recall to the pinned namespace.

Configuration is local to the Hermes profile; all data egress uses an operator-configured endpoint.
Loopback HTTP is allowed, remote transport requires HTTPS, and credentials stay in Hermes' scoped
secret store. A failing backend does not stop the Hermes turn, but explicit tool calls report errors.
`/api/ready` provides connection status; repeat queries are cached for 45 seconds per session,
three failed automatic requests open a 30-second circuit breaker, and obviously credential-bearing
prompts are skipped before any remote request.

## Alternatives considered

- **Hermes MCP tool collection:** easy to wire but misses its native pre-turn recall lifecycle.
- **Automatic transcript mirror:** writes too much unreviewed content, loses speaker provenance,
  and would bypass Menhir's intentional evidence-admission controls.
- **Native provider (chosen):** supports pre-turn context and explicit, auditable write intent.

## Risks

- Context retrieval adds an HTTP request to a turn (bounded by a short timeout).
- Unscoped reads surface every namespace the credential can see in any Hermes chat, including
  shared or group chats; the only narrowing available is server-side.
- Menhir has no write-only-here permission, so the write namespace is an adapter guarantee only.
- Remote endpoint and token configuration are sensitive. No token is persisted in provider JSON.
- Phase 1 does not preserve complete transcripts or backfill Hermes' pre-existing memory files.
- Graph-backed live validation remains pending; the loopback HTTP contract test is not a live
  Menhir deployment.

## Invariants

- No automatic write or transcript sync, including on session end or compression.
- No automatic elevation to user-attested evidence; explicit episodes are agent-authored.
- No cross-profile mutable globals, no cross-namespace tool argument override, and no stale recall
  results reused across sessions.
- Every write carries the configured write namespace; no read carries one.
- The tool list is identical before and after `initialize()` (Hermes routes from the earlier one).
- Menhir REST response errors remain distinguishable from an empty result.

## Validation

- Offline provider tests with a fake Hermes SDK and mock HTTP transport: setup/profile isolation,
  automatic recall, empty/error cases, explicit recall/approval, safety limits, idempotency and no sync.
- Socket-level HTTP tests with authorization, namespace, staged user approval, write receipt and
  a resumed Hermes session.
- Static compilation; where possible test plugin registration against the Hermes SDK.
- Live verification is a separate opt-in step, requiring running Menhir and Hermes instances.

## Docs to update

- Provider-local README (install, configuration, privacy, validation).
- `docs/post-install.md` (link to supported optional integration).
- `.agent/architecture.md` (new external adapter surface).
- A `changelog.d/` fragment (new feature).
