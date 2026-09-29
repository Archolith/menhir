---
artifact_schema: 1
artifact_uuid: c4653739-c249-47ac-a2ce-f5a00c84b583
artifact_type: plan
artifact_status: IMPLEMENTED
---

# Generic projection dispatch and recovery slice

## Scope and design
Extract scalar commit coordination into an internal definition-aware dispatcher over ProjectionRegistry and a copied map of trusted core materializers. Reuse the existing lifecycle transaction/fencing owner. The scalar facade delegates commits while retaining target discovery, scalar derivation IDs, result shape and recovery behavior. Registration alone does not grant execution: unsupported definitions are rejected, never certified. Materializers remain core-internal capabilities, not extension registration fields or public exports.

Recovery dispatches bounded existing tokens without dirtying again; returns successes and per-token failures so one bad generation does not block the rest of its batch. Unknown definitions and unsupported versions remain pending. A bounded pending read is not an exhaustive drain or freshness proof; scheduling fairness and pagination are deferred. No backend/schema change or plugin transaction API in this slice.

## Acceptance matrix
- Dispatch: two registered definitions select distinct materializers; unknown/missing/version mismatch fail before commit.
- Identity: certificate definition/version/target/generation/presence match; deterministic IDs include definition version; scalar legacy ID preserved.
- Recovery: existing generation reused; failed and unsupported work stays pending; later supported work in the same batch still executes; fatal BaseException propagates.
- Validation: immutable configuration snapshot, invalid inputs rejected, operation ID validated before side effects.
- Integration: scalar facade uses shared coordinator; existing scalar tests and real materializer/lifecycle neighbors remain green.

## Verification and limits
Root reviews complete diff and runs focused offline tests plus relevant neighbors and Ruff. No live graph/LLM, CI, deployment or release claim. Generic domain-specific source loading and persisted View adapters, automatic builder dispatch wiring, fairness and consumer proof remain subsequent slices. User requested Z.ai GLM 5.3 Flash harness; worker edits named source/test files only; root owns docs, review, tests and commit.
## Acceptance receipt
The bounded internal dispatch slice is implemented. GLM session menhir-pi-dispatch-glm53-20260928 resolved to zai-coding-plan/glm-5.3-flash. Root reviewed all changes, fixed empty-message exception reporting and type validation, corrected test fixtures, and added independent repository-fence and retirement checks. No nested delegation or production writes.

Baseline: 27 passed, 7 live-graph tests skipped. Combined focused selection: 100 passed, 7 live-graph tests skipped. Selection includes generic and scalar reconciliation, live-assertion shape, real lifecycle repository with scripted transactions, scalar materializer, domain lifecycle/registry, and public registration tests. Real Neo4j atomicity remains a CI/live-graph boundary, not proven by scripted transactions. Full suite and hosted CI were not run; no push, merge, deployment or publication.

The scalar facade currently has no production callers in this checkout (bounded source search); this is reusable orchestration infrastructure, not an automatic runtime cutover. Batch prevalidation now rejects malformed/unsupported token batches before their first commit. Valid materialization failures still use fail-fast scalar behavior. Generic recovery remains one bounded batch; unsupported work can occupy a future first page, so pagination/fairness remains explicit follow-up work.
Final checks: changed-path Ruff F811,F821,ASYNC and new-file F passed; final generic tests rerun 20 passed after removing unused test setup; diff whitespace check passed. Artifact validation:236 records,26 pre-existing findings on untouched artifacts; the new plan has no finding.
