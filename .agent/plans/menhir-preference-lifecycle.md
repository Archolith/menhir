---
artifact_schema: 1
artifact_uuid: 416fa783-3612-43fa-90f4-484162f95dd8
artifact_type: plan
artifact_status: PROPOSED
---

# Preference lifecycle and review plan for #1747

## Why

Repeated reviews exposed the same problem at different boundaries. A quote, a
cluster, a pending proposal and a recalled entity can each refer to a different
instruction. Review must cover the entire transition between these objects.

## Scope

Cover direct intake, scanner observations, pending review and both recall surfaces
on Neo4j and Falkor. Preserve structured assertion approval and erasure handles.

## Proposed design

1. Bind explicit evidence to a complete user line and its exact instruction.
   Keep different instructions separate even if an embedding suggests a match.
   Send observations and qualifiers. Menhir resolves project identities.
2. Use the following transitions in both stores. The graph UUID remains stable.
   The initial revision is the UUID. A refreshed preference gets a new revision.
   List the current review handle as UUID@revision after a change. Check it at
   decision time under the same lock as the write.

| State | Input | Result |
|---|---|---|
| Absent | Initial submission | Held candidate |
| Pending | Initial replay | Preserve stored scope and text, report disagreement |
| Pending | Current refresh | Replace pending proposal and return its revision |
| Explicit pending | Inferred evidence | Preserve directive and target, update evidence |
| Pending | Stale refresh or decision | Refuse mutation, require reconciliation |
| Pending | Current approval | Persistent observation |
| Pending | Current rejection | Delete through existing rejection path |
| Approved or missing | Refresh | Skip without creating anything |
| Persistent | Correction | New observation supersedes prior scope on exact key |
| Retired or erased | Recall | Recompute from surviving evidence |

3. Fold live observations once per silo and exact instruction. Explicit scope wins.
   A direct source or twin wins over mentions. Ambiguous derived hits are context
   only. Apply the same result to ranked and recent reads.

## Alternatives considered

Changing graph UUIDs breaks erasure references. A second preference history store
would duplicate retention and deletion duties. Keep immutable accepted observations
on existing memory nodes and replace only unapproved proposals.

## Risks and invariants

Follow ADRs 0009, 0013, 0019 and 0025. Preserve existing fences and namespace
checks. A stale writer must reconcile before retrying. A failed receipt never
advances the scanner checkpoint. Legacy writers lacking a revision cannot replace
existing explicit instructions. Rejection suppression depends on the producer
retaining its push ledger. Deploy the server before the producer.

## Validation

Run the producer through the runtime contract with real request serialization.
Exercise changed qualifiers, unrelated quotes, conflicting receipts, stale review,
terminal refresh, ambiguous mentions and erased corrections. Run graph parity
on both engines. Finish when these transitions pass and no reproducible violation
of an invariant remains. Record unrelated improvements separately.

## Docs to update

Keep the plan index, candidate review output and scanner contract tests in sync.
