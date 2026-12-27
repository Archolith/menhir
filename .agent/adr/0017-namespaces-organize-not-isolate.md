# ADR 0017 — Namespaces Organize Memory; They Are Not Tenancy

- **Status:** ACCEPTED (owner decision 2026-11-15, restated 2026-11-26). Corrects the framing of
  [ADR 0005](0005-core-enforced-namespace-isolation.md); 0005's mechanics stand.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** [ADR 0005](0005-core-enforced-namespace-isolation.md), `src/menhir/domain/namespace.py`,
  `src/menhir/core/tenancy.py`, `README.md` ("Namespaces are not tenancy"),
  [#996](https://github.com/Archolith/menhir/pull/996)

## Context

ADR 0005 records how the namespace pin is enforced below every transport. Its title and wording
("isolation", "silo", `core/tenancy.py`) read as if a namespace were an access boundary between
users. That was never true of the deployment it describes, and on 2026-11-15 the owner decided it
should not be the model either.

A namespace is a label the caller chooses. Under a shared key or keyless loopback, a client name is
self-declared, so a pin keeps a cooperative client in its namespace but does not stop a determined
one. Code written against the old framing named helpers `tenant_scope_cypher`,
`canonical_tenant_cypher` and `core/tenancy.py`, which invites access rules built on them.

## Decision drivers

- Say what a namespace is for, so new code doesn't treat it as a security control.
- Keep scoped recall clean: another project's memory is noise in this project's answers.
- Leave room for real tenancy later without bending namespaces into it.

## Decision

1. **A namespace organizes memory by project or purpose.** Passing one scopes recall, context and
   listings to it. A scoped recall must not surface another namespace's content because that content
   is off-topic for the caller, not because the caller is forbidden to see it.
2. **Namespaces are not a privacy or access boundary.** Tenancy (who may read or write which
   memory, carried by a verified identity) is a separate concept that Menhir does not implement. Run
   a separate instance for each operator or trust domain.
3. **Cross-namespace leakage is still a bug.** It is fixed as a relevance defect, as in the
   2026-11-26 cleanup of cross-namespace links and facts.
4. **ADR 0005's mechanics stand.** The server-side pin, filters-force/targets-refuse, two-lookup
   UUID ownership and convergence of all transports on the same backend checks are unchanged. Read
   "isolation" and "tenant" in 0005 and in code names as "namespace scope".
5. **Existing names stay.** `tenant_*` helpers and `core/tenancy.py` keep their names; their
   docstrings and the README say what they mean. Do not build an access-control rule on them.

## Considered alternatives

### Treat the namespace as the tenant boundary

Rejected on 2026-11-15. A caller-chosen label is the wrong carrier for access control, and the
pin is only as strong as the client identity behind it.

### Rename the `tenant_*` helpers now

Not done. The docstrings and README note ([#996](https://github.com/Archolith/menhir/pull/996))
explain the names; a rename can ride along with real tenancy work.

## Consequences

- Sharing an instance with someone you do not trust needs a separate instance, not a namespace.
- A future tenancy model sits above namespaces rather than replacing them.
- Reviews should reject a change that relies on a namespace for privacy.

## Open owner decisions

- The shape of tenancy if it is built. The direction recorded on 2026-11-15 is access as grants
  (principal to namespace, read or write), with each existing `MENHIR_CLIENT_NAMESPACES` pin
  becoming a one-namespace grant. Not built.

## Evidence in the repository

- `src/menhir/domain/namespace.py` (module docstring: "Namespace is not tenancy")
- `src/menhir/core/tenancy.py` (module docstring: "Naming")
- `README.md`, section "Namespaces are not tenancy"
- `docs/security-posture.md`

## Non-goals

This ADR does not add tenancy, change the pin or its enforcement, or change what an omitted
namespace means on any route.
