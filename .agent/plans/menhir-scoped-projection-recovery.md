---
artifact_schema: 1
artifact_uuid: 51e32f45-9a58-4f15-bd0f-812e0c9e7db9
artifact_type: plan
artifact_status: IMPLEMENTED
---

# Definition-scoped projection recovery

Continue the approved PI abstraction work after b9439b7b. Reuse the queue contract already specified in menhir-core-promotion-restack-2026-08-31.md; do not operate on that historic PR stack.

Add optional definition_id to ProjectionLifecycleRepository.pending. Validate before I/O; filter in Cypher before ordering and limit. Preserve global behavior when omitted, stable ordering and corruption checks. Scalar recovery requests its definition from the repository instead of post-filtering a globally bounded page. Generic recovery accepts an optional definition_id, validates that it is executable locally before querying, and forwards the scope. Unscoped generic recovery remains a diagnostic bounded batch reporting unsupported work.

Acceptance: global behavior unchanged, invalid scopes/limits rejected before I/O, scoped query includes predicate before LIMIT, scalar recovers behind more than limit foreign tokens, generic scope forwarding and unavailable-adapter refusal, no token generation advance or acknowledgment of foreign work. Update protocol/test doubles explicitly; no unsafe fallback to global reads for older adapters.

This removes foreign-definition starvation for scoped callers. It does not claim fairness within one definition, cursor pagination, autonomous scheduling or runtime activation. Those need explicit separate policies. Root owns independent tests, docs, review and commit; GLM edits named source/tests only. No live production/LLM writes, push, deployment or separate repository.
## Acceptance receipt
GLM session menhir-pi-scoped-recovery-glm53-20260928 verified zai-coding-plan/glm-5.3-flash. Root reviewed complete source/test diffs and added independent parameterized-scope and real-database starvation checks. Selected suite:100 passed,0 skipped, including eight online tests against disposable Neo4j5.26.26 at 127.0.0.1:17688 with no data mounts. Real rollback/concurrency/retirement lifecycle tests passed. No production database, external LLM, deployment, push or hosted CI. Within-definition fairness and automatic runtime wiring remain outside this slice.
