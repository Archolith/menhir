# ADR 0023 — Built-in OAuth with Exact Rights per Client, for One Owner and Their Agents

- **Status:** ACCEPTED retrospectively (2026-12-18). Records the owner's Phase 0 go-ahead for an
  embedded authorization server (2026-07-09), the exact-rights change in PR #28 (2026-08-30)
  and the keyless-restriction decision of 2026-11-15.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `docs/security-posture.md` §3–6,
  `.agent/archive/plans/menhir-embedded-oauth-as-plan.md`,
  [ADR 0004](0004-single-runtime-owner-and-backend-first-access.md),
  [ADR 0017](0017-namespaces-organize-not-isolate.md)

## Context

Menhir is used by one owner through several agents: hosted chat clients (ChatGPT, Claude),
local coding agents and managed workspace agents. Each needs a different slice of the tool
surface, and a hosted client cannot be handed a static key. The MCP authorization spec allows
the authorization server to be hosted with the resource server, and the clients Menhir targets
support a same-origin authorization server with dynamic client registration.

ADR 0017 settled that namespaces organize memory and are not an access boundary. This ADR
records where the access boundary is instead: the verified client and its exact grant.

## Decision drivers

- Hosted clients need OAuth; a single owner should not have to run a separate identity provider.
- Each client should get exactly the tools it was reviewed for, not a tier's worth.
- One authentication mode must own a request; a weaker credential must not slip past a
  stronger one.
- A self-declared client name is a label, not an identity, and must not look like an
  enforced restriction.
- Single-user posture: backward compatibility for old auth paths is not required (recorded
  2026-07-09).

## Decision

1. **One resolved auth mode.** `resolve_auth_mode` picks exactly one of OAuth > per-client
   token > static key > loopback no-auth, with no mixed fallthrough (`docs/security-posture.md` §3).
2. **Menhir can be its own authorization server.** A narrow embedded AS (public clients, PKCE
   S256, bounded dynamic registration, consent, RSA-2048 signing key, refresh opt-in) is
   hand-rolled on joserfc. It is opt-in (`MENHIR_OAUTH_AS_ENABLED`, default off); Menhir also
   validates tokens from an external issuer as a plain resource server (§4–5).
3. **Rights are exact per client.** A digest-bound production client policy, keyed by verified
   `client_id`, gives each client its scopes, `maximum_tier`, and tool allowlist or profiles.
   Granted scopes must equal the policy's scopes exactly, the tier is capped, and an unknown
   client is refused (`api/client_policy.py`). Profiles group tools by purpose; the tier gate
   still applies, and tools newer than a policy's catalog are withheld
   (`mcp/tool_profiles.py`).
4. **Tiers remain the coarse floor.** `readonly < agent < operator`, from the `menhir:read`,
   `menhir:write` and `menhir:admin` scopes, still gate every route and tool.
5. **The client policy is not a namespace boundary.** A policy entry may not set `namespace`;
   namespace pinning is `MENHIR_CLIENT_NAMESPACES`, and per ADR 0017 it organizes rather than
   isolates.
6. **Restrictions need a verified identity.** Owner decision 2026-11-15: if per-client
   restrictions (`MENHIR_CLIENT_NAMESPACES` / `MENHIR_CLIENT_TOOLS`) are configured while the
   server is keyless, it refuses to start with a fix-it message, because a keyless client name
   is self-declared ("Labels are cooperative", `api/auth_dispatch.py`). Not yet built (#1446).
7. **Local stdio is the owner.** The stdio bridge binds operator tier explicitly; its real
   boundary is filesystem access to the stores (§6). Keyless local agents see a reduced tool
   profile by default (#439).

## Considered alternatives

### Require an external identity provider

Not chosen for the single-owner case: it adds a service the owner must run, while the spec and
the target clients accept a co-hosted AS. External issuers remain supported.

### Use a library AS (Authlib) or FastMCP's OAuth provider

Rejected at the Phase 0 gate in favour of a narrow hand-rolled profile on joserfc.

### Grant by tier only

Rejected by PR #28: a tier gives a client every tool at that level, including tools it was
never reviewed for.

### Warn, or silently switch modes, when restrictions are set on a keyless server

Rejected 2026-11-15: a warning leaves a restriction that looks enforced but is not.

## Consequences

- Adding a client means editing the policy file and its configured digest, not code (PR #761
  moved the managed clients into the policy's `registration`).
- Adding a tool to a profile bumps `CATALOG_VERSION`; older policies do not receive it.
- Multi-host scaling of the embedded AS needs an explicit shared consent secret.
- This is not multi-tenant access control; it assumes one owner and their agents.

## Open owner decisions

- The keyless-restriction refusal (item 6) is decided (first comment on #637) but not built.
  At `2f852f81` a keyless server starts with restrictions set, and the CF-32 identity refusal
  skips keyless requests, so pins and allowlists there are labels only. Tracked in #1446.

## Evidence in the repository

- `docs/security-posture.md` §3–6
- `src/menhir/api/auth_mode.py`, `src/menhir/api/auth_dispatch.py`
- `src/menhir/api/oauth.py`, `src/menhir/api/oauth_as_*.py`, `src/menhir/api/oauth_authorize*.py`,
  `src/menhir/api/oauth_token.py`
- `src/menhir/api/client_policy.py`, `src/menhir/access_contract.py`
- `src/menhir/mcp/tool_profiles.py`
- `.agent/archive/plans/menhir-embedded-oauth-as-plan.md`

## Non-goals

This ADR does not make Menhir a general-purpose identity provider, support confidential clients
or client secrets, or turn namespaces into an access boundary.
