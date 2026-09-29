---
artifact_schema: 1
artifact_uuid: d3897959-0134-4b18-b8f5-85fd0235de8f
artifact_type: plan
artifact_status: IMPLEMENTED
---

# Core documentary source persistence

## Why and scope
Persist the validated documentary source foundation without fabricating TurnEvidence or enabling recall. Build a small internal Neo4j repository using the existing transaction adapter, with explicit activation only. No public backend/API or source claims yet.

## Design
Source bytes are stored once as a Neo4j byte-array property for this bounded initial adapter (16MiB default limit, explicit positive host setting). This uses the canonical database instead of inventing an unmanaged filesystem blob store. Add DocumentSourceState, immutable DocumentSourceRevision, DocumentSourceReceiptIdentity and DocumentRepresentationPayload labels with core-owned additive uniqueness constraints. All identities include explicit namespace. Current source metadata and immutable revision snapshots include schema version1; unfamiliar versions fail closed. Typed source identity/hash/media/size/head fields remain queryable; canonical JSON holds the frozen nested DTO snapshot. Payload records store canonical UTF-8 JSON bytes of ordered page strings and immutable representation metadata; reads verify source bytes and representation digests.

Create validates a revision1 SourceRecord with no representations and deterministic core source ID. Source write + receipt identity reservation + first revision are one execute_write transaction. Append receipt/representation takes expected_revision and locks the source state; idempotent identical replay is allowed, conflicts refuse, genuine additions preserve old snapshots and increment head once. Representation identity binds namespace/source/parser/version/settings/normalizer. No overwrite/deletion operation. Scoped reads return a chosen immutable revision; verification binds citations to exact source bytes and representation pages. Missing or wrong-namespace source returns None; incompatible/corrupt stored data raises.

## Alternatives and risks
An independent extension database or arbitrary file paths violate ownership. Inline binary storage is bounded and suitable for the minimal proof; larger production corpora need a core blob adapter with explicit operational policy. New labels are not Entity/Episodic and carry no finalized/authority/recall stamps. Source storage does not admit claims or dirty projections because this slice creates no claim/projection dependency; that atomic boundary must be implemented before wiring dependent claims. Activation is explicit in disposable tests only, not default runtime bootstrap.

## Acceptance
Live disposable-Neo4j tests cover replay, receipt preservation, immutable historical revisions, namespace refusal, conflicting payload/receipt rejection, parser-version identity changes, stale expected_revision, restart/reopen reads, exact source/quote verification and rollback. Offline tests cover malformed values/size limits before I/O. Core owns transactions and persistence; extension modules remain unchanged. No production DB, push, deployment or separate PI repo.

## Representation compatibility boundary
Schema-v1 snapshots and payloads remain PDF-specific. The additive [multi-format foundation](menhir-document-multiformat-foundation.md) defines a separate version-2 envelope; no automatic reinterpretation or migration occurs here. Unknown representation schemas refuse verification, while authorized original-byte reads validate source state/hash independently of representation decoding. Explicit v2 persistence integration and source-to-evidence tests must precede any general ingestion support claim.


## Acceptance result (2026-09-29)
Accepted internal slice after orchestrator review and corrections. The final focused set passed
52 tests, zero skipped: repository, independent atomicity/corruption checks, source domain and
projection registry. Ruff F/ASYNC and whitespace checks passed. A separate disposable Neo4j
roundtrip stored and reopened all six frozen PDFs, 676 page texts and 36 primary exact citations;
S004/S009 supplemental transcription spans were not checked. This used an explicit 64MiB test
limit and did not rewrite frozen source receipts, representations or benchmark labels.
Artifact validation: 240 records with 26 unchanged unrelated findings, none on these new plans.
No full-suite/hosted-CI, production activation, admission, public facade or v2 persistence claim.
