---
artifact_schema: 1
artifact_uuid: d3897959-0134-4b18-b8f5-85fd0235de8f
artifact_type: plan
artifact_status: IMPLEMENTING
---

# Core documentary source persistence

## Why and scope
Persist the validated documentary source foundation without fabricating TurnEvidence or enabling recall. Build a small internal Neo4j repository using the existing transaction adapter, with explicit activation only. No public backend/API or source claims yet.

## Design
Source bytes are stored once as a Neo4j byte-array property for this bounded initial adapter (16MiB default limit, explicit positive host setting). This uses the canonical database instead of inventing an unmanaged filesystem blob store. Add DocumentSourceState, immutable DocumentSourceRevision, DocumentSourceReceiptIdentity and DocumentRepresentationPayload labels with core-owned additive uniqueness constraints. All identities include explicit namespace. Current source metadata and immutable revision snapshots include schema version1; unfamiliar versions fail closed. Typed source identity/hash/media/size/head fields remain queryable; canonical JSON holds the frozen nested DTO snapshot. Payload records store normalized page strings and immutable representation metadata; reads verify source bytes and representation digests.

Create validates a revision1 SourceRecord with no representations and deterministic core source ID. Source write + receipt identity reservation + first revision are one execute_write transaction. Append receipt/representation takes expected_revision and locks the source state; idempotent identical replay is allowed, conflicts refuse, genuine additions preserve old snapshots and increment head once. Representation identity binds namespace/source/parser/version/settings/normalizer. No overwrite/deletion operation. Scoped reads return a chosen immutable revision; verification binds citations to exact source bytes and representation pages. Missing or wrong-namespace source returns None; incompatible/corrupt stored data raises.

## Alternatives and risks
An independent extension database or arbitrary file paths violate ownership. Inline binary storage is bounded and suitable for the minimal proof; larger production corpora need a core blob adapter with explicit operational policy. New labels are not Entity/Episodic and carry no finalized/authority/recall stamps. Source storage does not admit claims or dirty projections because this slice creates no claim/projection dependency; that atomic boundary must be implemented before wiring dependent claims. Activation is explicit in disposable tests only, not default runtime bootstrap.

## Acceptance
Live disposable-Neo4j tests cover replay, receipt preservation, immutable historical revisions, namespace refusal, conflicting payload/receipt rejection, parser-version identity changes, stale expected_revision, restart/reopen reads, exact source/quote verification and rollback. Offline tests cover malformed values/size limits before I/O. Core owns transactions and persistence; extension modules remain unchanged. No production DB, push, deployment or separate PI repo.