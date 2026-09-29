---
artifact_schema: 1
artifact_uuid: c4bbefaa-05d8-4c75-905b-a16c4e1ee7b9
artifact_type: plan
artifact_status: IMPLEMENTED
---

# Documentary source identity and citation foundation

## Why and scope
The PI source contract has no executable core model yet. View persistence requires finalized evidence and must not fake documentary sources as scalar episodes. Implement immutable domain records and deterministic verification before graph/blob persistence. This is a dependency of source persistence, not a public source service or evidence admission path.

## Design
Add SourceRecord, AcquisitionReceipt, Representation, PageCoverage, PageStatus and Span with the frozen Phase0 field names. Validate explicit namespace using existing namespace rules; positive revisions/nonboolean integers, tuple collections, unique/consistent child identities, lowercase SHA256 digests, UTC instants and acquisition-time basis pairing. Coverage enumerates every physical page once in order; failed pages require an error; unsupported parser modes/algorithms fail closed. Unknown acquisition times remain unknown.

Core identity functions hash structured versioned JSON for namespace+source bytes identity and source/parser/version/settings/normalizer representation identity. Normalized representation encoding is canonical compact UTF8 JSON of the ordered page-text array, ensure_ascii=False; no text normalization is silently performed. A VerifiedRepresentation value verifies full original bytes hash/size, representation membership/source identity, page count and canonical text digest before exposing quote verification. Span verification binds representation ID, physical page, extracted page status, Unicode-code-point offsets and exact quote; failed/OCR-required pages cannot support spans.

## Acceptance
Mirrors share source/representation identity but retain separate receipt IDs; namespace/parser/settings changes change identities; tuple immutability and malformed values refuse; no future/unknown-time fabrication; valid non-ASCII spans pass, same quote/wrong page/offset/revision/representation fails; partial extraction never becomes full coverage. No network, database, parser invocation, automatic authority or inferred entity links.

## Alternatives and limits
Reusing TypedAssertion would fabricate required subject/date/episode fields. A parallel claim engine or raw extension transaction callback violates the approved boundary. These domain records will instead feed a core-owned source repository in a later slice. SourceClaim/time/review/grants, blob/graph persistence, backend transport and public menhir.sources are not introduced here. Root owns tests/review/docs/commit; GLM owns named domain/tests only.
## Acceptance receipt
GLM session menhir-pi-source-foundation-glm53-20260928 resolved to zai-coding-plan/glm-5.3-flash. Root reviewed both complete files, removed assumed extraction-success defaults, fixed digest newline validation, representation value membership and page lookup bounds, and added supplementary-Unicode/reconstruction tests. Source-domain plus projection-registry selection:25 passed. Internal-only model; no grant, admission, public source API or persistence claim in this slice.

Independent frozen-corpus exercise verified all6 original PDF hashes/bytes,676 pages and36 primary-representation spans through the new domain contract. Two supplemental visual-transcription spans were not exercised. The new canonical page-array digest was computed separately; frozen fixtures were not rewritten. This is citation-integrity evidence, not semantic benchmark acceptance.
