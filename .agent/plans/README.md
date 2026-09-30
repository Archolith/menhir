# Current plan index

Status: current execution routing index, audited 2026-09-16.

This directory contains executable ownership: active plans, partially implemented plans with a
named residual, and owner decisions that still control whether work exists. Lower-priority work is
routed through the [backlog index](backlog/README.md). Useful non-executable material lives in the
[reference library](../reference/README.md); completed and superseded records live under
[`../archive/`](../archive/).

This index routes the current execution owners listed below exactly once.

## Active execution authority

| Document | Current ownership |
|---|---|
| [`menhir-local-main-safety-reconciliation-2026-09-28.md`](menhir-local-main-safety-reconciliation-2026-09-28.md) | Port the three missing local-main MVP safety fixes onto current GitHub main before RC selection. |
| [`menhir-post-v023-audit-remediation-2026-09-28.md`](menhir-post-v023-audit-remediation-2026-09-28.md) | Fix the release-to-main Astra audit findings before naming an MVP release candidate. |
| [`menhir-local-stdio-mvp-release-2026-09-16.md`](menhir-local-stdio-mvp-release-2026-09-16.md) | Gate B audit and pre-freeze Gate C E2Es complete; Phase D named-RC preparation, the fresh full-Oracle LongMemEval gate, frozen-RC rerun, and final release remain. Beacon is deferred. |
| Deployment control-plane architecture reset | Private `Archolith/menhir-deploy` repository. Only the repository-census Phase 0 is eligible to start; implementation remains blocked. |
| [`menhir-feature-flag-registry.md`](menhir-feature-flag-registry.md) | Define one declarative feature-flag inventory and CI-enforce consistency with settings and environment documentation. |
| [`menhir-core-promotion-restack-2026-08-31.md`](menhir-core-promotion-restack-2026-08-31.md) | Restack core-promotion PRs #11–#42 from the bottom branch, preserve tranche boundaries, and repair definition-scoped bounded recovery in tranches 5 and 9. |
| [`menhir-research-execution-ladder.md`](menhir-research-execution-ladder.md) | Dependency-ordered research → code → bench sequence. Read-side rungs are closed; Track W6 is the remaining write-side rung. |
| [`menhir-work-artifact-reconciliation-2026-08-11.md`](menhir-work-artifact-reconciliation-2026-08-11.md) | Add read-only corpus parity auditing, hash/Git-backed source reconciliation, bounded move detectors, and a separately approved live-graph repair. |
| [`menhir-conflict-detection-signal-2026-08-09.md`](menhir-conflict-detection-signal-2026-08-09.md) | Separate fused-retrieval score semantics from cosine conflict thresholds. |
| [`menhir-conflict-suggestion-remediation-2026-08-09.md`](menhir-conflict-suggestion-remediation-2026-08-09.md) | Repair replacement suggestions and dead resolved-status semantics. |
| [`menhir-intent-state-view-2026-08-08.md`](menhir-intent-state-view-2026-08-08.md) | Ingest-owned tentative/plan state and its materialized View. |
| [`menhir-namespace-contract-2026-08-09.md`](menhir-namespace-contract-2026-08-09.md) | Namespace enumeration, centralized validation, naming decision, and selective cleanup. |
| [`menhir-projection-realization-coverage-implementation.md`](menhir-projection-realization-coverage-implementation.md) | Projection parity and realization-observation coverage implementation. |
| [`menhir-unbounded-graph-writes-2026-08-09.md`](menhir-unbounded-graph-writes-2026-08-09.md) | Bound raw graph-write payload retention rather than only enrichment input. |
| [`menhir-view-evidence-lifecycle-2026-08-28.md`](menhir-view-evidence-lifecycle-2026-08-28.md) | Keep current View contributors alive under automatic lifecycle work, invalidate dependent Views on explicit erasure, and exclude stale/internal/orphaned Views from recall. |

## Partially implemented

| Document | Implemented | Remaining owner work |
|---|---|---|
| [`menhir-mcp-snapshot-ingest-2026-09-16.md`](menhir-mcp-snapshot-ingest-2026-09-16.md) | P0 code half and P1: wire contract, selection policy, bundler, `menhir sync --check`, 118 tests. | P0's transport measurement, which gates P2; then P2-P6. Every `SnapshotLimits` value is provisional until an owner sets it (open decision 1). |
| [`menhir-artifact-semantic-model.md`](menhir-artifact-semantic-model.md) | WorkArtifact model, migration, relationships, open questions, and MCP surface. | `CurrentPlanView`. |
| [`menhir-compositional-scalar-identity-2026-08-05.md`](menhir-compositional-scalar-identity-2026-08-05.md) | Phases 1–4 and bounded panels. | Preregistered larger-population evidence and any promotion decision. |
| [`menhir-deterministic-first-event-scalar-2026-07-30.md`](menhir-deterministic-first-event-scalar-2026-07-30.md) | Phase 1/2A and bounded smoke. | Population gates, frozen evaluation, and class-level promotion decisions. |
| [`typed-recall-packet-prototype.md`](typed-recall-packet-prototype.md) | Scalar/event inspection packet. | Admitted intent-state integration after the Intent State View exists. |

## Owner decision required

| Document | Decision |
|---|---|
| [`menhir-context-composition-production-integration.md`](menhir-context-composition-production-integration.md) | Decide whether Stages 2–4 remain wanted after Stage 1's negative result and the later independent fix of the motivating extraction failure. |

## Maintenance rule

Creating or moving a plan follows
[`../workflows/artifact_authoring.md`](../workflows/artifact_authoring.md) — it owns the field
definitions, the lifecycle vocabulary, and the move/copy/archive rules. Plans created after
reconciliation support is activated carry the metadata block it specifies; older plans are
grandfathered until the approved backfill. Promotion from `backlog/` and archival both keep the
artifact UUID.

A plan remains here only while it owns concrete execution or a named owner decision. Move a
lower-priority but still executable item to `backlog/`. Move durable non-executable knowledge to
`../reference/`. Add a disposition banner, repair live referrers, and archive a completed or
superseded owner under `../archive/`.

- [Menhir explicit extension registration slice](menhir-extension-registration-slice.md): host-owned bootstrap registration; generic execution remains deferred.

- [Generic projection dispatch and recovery slice](menhir-projection-dispatch-slice.md) - implemented internal coordinator and scalar compatibility; source/persistence adapters and fair recovery remain.

- [Definition-scoped projection recovery](menhir-scoped-projection-recovery.md) - implemented filter before queue limits; verified on disposable Neo4j.

- [Documentary source foundation](menhir-document-source-foundation.md) - implemented source identities and citation binding; 25 tests and primary corpus verification passed.

- [Core documentary source persistence](menhir-document-source-persistence.md) - implemented internal immutable source storage; 52 focused tests and six-source persisted citation proof passed.

- [Versioned multi-format source foundation](menhir-document-multiformat-foundation.md): verified native/converted storage and explicit PDF parsing with versioned compatibility; public ingestion remains gated.

- [Documentary claim foundation](menhir-document-claim-foundation.md): reusable exact values and host-bound payload schemas; claim persistence/admission remain pending.
