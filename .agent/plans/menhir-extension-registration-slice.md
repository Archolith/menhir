---
artifact_schema: 1
artifact_uuid: 2697a38f-255a-4a15-8aeb-0e08c5f90bda
artifact_type: plan
artifact_status: IMPLEMENTED
---

# Menhir explicit extension registration slice

## Why and scope
The projection domain and ViewKind injection exist, but the canonical service builder does not accept extension registrations. This slice wires an explicit host-owned batch through build_memory_services to the real MemoryGraphAdapter/ViewRepository. It is the first integration slice of the approved PI abstraction plan, following the reviewed reference dataset.

## Design
Expose existing projection types and ViewKind through menhir.extensions. Add a frozen registration envelope for extension ID, projection definition, optional ViewKind and core API version0.1.0. Resolve and validate the whole batch before constructing runtime resources. Preserve built-in View kinds and the scalar projection; use instance-local immutable registration maps. MemoryGraphAdapter receives the resolved kinds through an optional keyword-only parameter. BuildArtifacts exposes the resolved definitions to future dispatch work.

Constructor-time registration is chosen over retrofitting an already constructed runtime: invalid batches cannot leave clients/resources behind. This deliberately implements only the registration subset of the Phase0 specification. Full source/grant/payload DTOs, the post-construction bootstrap_extensions name, generic dispatch/recovery, PDF extraction, API transport and a separate extension repository are not claimed implemented here.

## Alternatives
Global registry mutation breaks instance isolation. Automatic discovery expands the trust boundary. Passing raw repositories or transaction callbacks to consumers bypasses core ownership. None is needed for explicit trusted registration.

## Invariants and risks
Default startup and scalar behavior remain unchanged. Extensions cannot replace built-ins; collisions and incompatible versions fail before resources are constructed. Registration freezes collections, not arbitrary trusted executable ViewKind instances. No source authority is minted, no graph schema changes, and no remote executable registration is added. The scalar transaction materializer remains scalar-only. Real generic persistence is a later slice, not inferred from registration success.

## Validation
Direct registration/refusal tests; canonical builder to actual adapter/ViewRepository round-trip with external clients stubbed; adjacent ViewKind/domain/scalar/bootstrap tests; changed-path Ruff correctness checks; clean public import and installed-package smoke if available. No production or external LLM/Neo4j tests. Complete offline and graph-backed integration belong to CI.

## Documentation
Update architecture and changelog with registration seam and explicit dispatch/source limitations. Root owns verification and records exact commands/results. No orchestration wrapup workflow.


## Verification receipt
Implemented the bounded registration slice only. Public module, builder and adapter plumbing are complete; generic execution/source APIs remain deferred.

Using Python3.12.10 from the existing development venv with a task-local overlay of the declared archolith-graphiti-core0.30.2.post1:
- Baseline projection/domain/ViewKind tests:22 passed after repairing the task-local dependency environment (shared venv unchanged).
- New registration plus adjacent bootstrap/domain/ViewKind/scalar-definition tests:84 passed,3 online tests skipped.
- Existing service-builder caller tests:3 passed,72 deselected by explicit builder selection.
- Scalar reconciliation/materializer/lifecycle neighbor tests:12 passed.
- Changed-path Ruff F811,F821,ASYNC and new-file F checks:passed. git diff --check:passed.
- Built wheel and installed it to a task-local target; public import/evaluation smoke passed with network connections blocked, no runtime bootstrap/Graphiti import, and no source-tree shadowing.
- Repository artifact validation:235 records,26 pre-existing findings on untouched files; no new-plan finding. This is not a clean whole-corpus validation claim.
- Not run:complete offline suite, graph-backed/LLM tests and hosted CI. No production deployment, publication or push. CI remains required before merge/release.

Worker: Z.ai GLM5.3Flash through harness, session menhir-pi-registration-glm53-20260928 (resolved model verified). Root reviewed all changes, repaired initial test-double/validation/compatibility gaps and ran authoritative checks.
