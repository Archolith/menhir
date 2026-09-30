---
artifact_schema: 1
artifact_uuid: 9b9b97bf-babe-4e1b-9f8a-cf3e542c6145
artifact_type: plan
artifact_status: IMPLEMENTING
---

# Versioned multi-format documentary representations

## Why and scope
Original sources are format-neutral; physical pages are not. Preserve the existing PDF domain and schema-v1 repository while adding a pure versioned native representation contract. The bounded foundation includes immutable locators/text units, complete coverage accounting, deterministic serialization and exact quote verification. Native UTF-8 text/Markdown, static HTML and CSV/TSV adapters follow this contract. Conversion is an explicit injected boundary with immutable lineage; no installed converter or native Office support is implied.

## Proposed design and compatibility
Keep SourceRecord, AcquisitionReceipt, PageCoverage, Representation, Span and schema-v1 bytes/snapshots unchanged. Introduce a separate document_representation module whose canonical envelope explicitly declares representation_schema_version=2. Never decode v2 as page_texts or silently upgrade stored PDF payloads. Generic payload identity includes namespace, original source digest, actual parsed-byte digest, parser/version/settings, normalizer and envelope version. Parser output is pure data and confers no authority. Original source bytes remain retrievable without decoding any representation envelope.

Frozen ordered TextUnit values pair text with SourceLocator discriminators: pdf_page, text_range, html_block, table_cell, sheet_cell and image_region. Fields are kind-specific; no irrelevant fields allowed. Quote offsets are half-open Unicode code points within a selected unit. Coverage enumerates all known input units and explicit omissions; unsupported, failed, OCR-required and conversion-required states cannot be ready. Exact quote verification checks namespace, original/parsed byte hashes, payload digest, locator membership and successful unit coverage.

Native adapters preserve UTF-8/newline policy, frozen HTML block/table context and CSV logical-record/column identity including duplicate headers, blank cells and multiline values. Parser identifiers/versions/settings are explicit. PDF continues through the existing page specialization; a generic bridge must retain all page statuses. No browser or network fetch, graph writes, admission or claims in parsers.

ConversionRendition binds namespace/original source ID and digest to retained output bytes/digest and declared converter/version/settings/time/media, warnings and fidelity omissions. Missing converter returns conversion_required; unidentified converter or unassessed omissions cannot produce ready verified output. Derived copies do not create acquisition receipts or independent corroboration. Native spreadsheet parsing remains deferred; print-area coverage cannot establish complete-workbook coverage.

V2 persistence is a separate subsequent migration gate: explicit versioned payload decoding and atomic immutable source-revision association through this same core repository, preserving v1 reads. Until that gate and persisted source-to-evidence tests pass, describe adapters as internal parser contracts, not supported public ingestion. No general source facade is published by this foundation.

## Alternatives, risks and invariants
Universal PDF conversion loses cell/formula/hidden-sheet structure and cannot replace the native MVP gates. Mutating the v1 DTO silently would strand snapshots. A second source database would bypass core transaction ownership. Keep the additive pure contract until its semantics are verified; unknown envelope versions fail visibly. Preserve namespace ownership, original bytes, receipts and prior PDF hashes/quotes; no mutation of the six public PDF receipts or fifteen PI cases. Synthetic format fixtures prove contracts only.

## Validation
Independent adversarial checks cover Unicode/newlines, wrong unit/namespace/quote, malformed kind fields, immutable ordered units, inconsistent status/coverage, deterministic identity, canonical roundtrip and unknown versions. Adapter checks cover HTML paragraphs/tables, CSV duplicate headers/multiline/blank/final record, and explicit unsupported/conversion statuses. Conversion checks cover original/output tampering, missing output, missing converter, omissions and same-namespace lineage. Persisted v2 evidence and installed public consumer support remain explicit later gates.

## Docs to update
.agent/architecture.md, .agent/data_models.md, this plan and CHANGELOG.md. No endpoint changes.


## Foundation accepted (2026-09-29); adapter and persistence gates remain
The pure document_representation module now defines schema-v2 payloads, discriminated immutable
locators, document-ordered units, explicit omission reasons, exact native quote binding and a
ParserAdapter protocol. The PDF bridge preserves all page statuses and printed labels. It does
not introduce parsing implementations, conversion lineage or v2 persistence. Changed parsed bytes
are explicitly refused by native verification pending a verified conversion lineage path.
Independent corrections removed accidental alphabetical inventory ordering and allowed omission
reasons for unextracted material. Focused domain checks passed 91 tests; Ruff F/ASYNC passed.
All six frozen PDF sources bridged without reordering or text changes: 676 pages and 36 primary
quotes verified under v2. This proves compatibility, not new extraction or supported-format claims.
Next: bounded native UTF-8 text/Markdown, static HTML and CSV/TSV adapters, explicit conversion
failure/status seam, then the separately described v2 persistence and evidence gate.


## Native parser slice accepted (2026-09-29)
Internal NativeTextParser (TXT/Markdown), StaticHtmlParser and DelimitedTextParser (CSV/TSV)
now implement ParserAdapter over frozen UTF-8 bytes. Text preserves BOM/newline/code points.
HTML uses deterministic decoded-text-node and table-cell anchors, excludes templates/scripts,
and discloses non-text/attribute omissions; no rendering or complete-grid claim for spanned cells.
CSV retains header cells, duplicate/empty names, exact monetary strings, multiline cells and
logical record order. Zero-cell rows have explicit empty line-range units; header misalignment
is partial rather than fabricated data. Invalid input never returns a successful parsed prefix.
Known Office/image routes return conversion_required; PDF requires an injected parser and
otherwise returns failed. Unknown media returns unsupported_format. No converter was configured.

The final combined source/representation/parser selection passed 204 tests, zero skipped,
including five disposable-database original-byte-to-native-quote flows. These tests persist and
reopen original bytes; v2 payloads have canonical serialization roundtrips but are NOT yet stored
as source revisions. No general ingestion support label or public facade follows from this proof.
Five native smoke parses passed with network connections denied and without runtime/Graphiti
imports. Ruff F/ASYNC passed. Six existing frozen PDFs still retain their prior integrity evidence.

### Format boundary audit
Invariant: sources declared other than application/pdf cannot acquire schema-v1 physical-page
representations. Authority: SourceRecord.__post_init__; refusal: ValueError, translated to corruption
on persisted snapshot decode, with failed transactional additions rolled back. A bounded source
import census found the representation bridge, core repository and parser module as consumers;
the stale remote index was replaced by local source inspection. All supported construction,
dataclass replacement and repository decoding paths cross this constructor. A frozen caller-list
test would not add enforcement; direct model and real storage regression tests cover the shared
point. Manual database mutation/Python object.__new__ are outside supported writers; reads still
validate snapshots. Raw originals of any media remain retrievable. No production activation or
old deployed writers exist for this internal slice, so no backfill/deployment rollout was executed.
Deployed fleet enforcement is unproven and not claimed. The guard is immutable-model validation
inside the existing write transaction; stale/concurrent transaction behavior remains tested.

### Remaining gates
Keep this plan IMPLEMENTING: native payload persistence with explicit schema-v1/v2 compatibility,
verified immutable conversion rendition lineage and configured converter evidence, a real native
PDF adapter integration, source admission/grants, public backend facade and installed external
consumer proof remain. Synthetic format fixtures establish these internal contracts only. The real
public-record corpus remains six PDFs; no new public non-PDF acquisition is claimed.

## Native persistence and conversion contract wave (2026-09-29)
Architecture: retain SourceRecord.representations for PDF-v1 and add a separate typed
native_representations tuple with an empty default. This preserves existing positional callers
and the physical-page guard without a polymorphic decoder or a second backend. Original-only
and PDF-only snapshots keep the exact v1 JSON shape; snapshots containing native metadata use
explicit schema 2. Source state remains schema 1 so raw originals do not depend on representation
decoding. Native payload writes use the existing core transaction, state lock, revision snapshots
and payload label. No public/runtime facade is activated.

A disjoint pure-domain conversion contract records original and derived digests, explicit converter
identity/version/settings/time, output media, fidelity, warnings and omissions. Its identity binds
all receipt fields. Unknown converter metadata is recordable but cannot produce a verified value.
This wave does not install or execute a converter, persist converted evidence, or relax the native
quote verifier's refusal of derived inputs. Those remain later integration gates.

Acceptance (integration level):
- Native source model: reject foreign namespace/source/hash, mutable collections, wrong payload media
  and converted digests; preserve all PDF-v1 construction behavior.
- Snapshot compatibility: exact old v1 shape, explicit v2 decoding, historical inventories, receipt
  appends after native writes, mixed PDF-v1/v2 inventories, unknown versions visible to readers.
- Transaction boundary: payload/snapshot/head atomic, expected-revision races, idempotent replay
  returns current head but validates persisted bytes, namespace denial changes nothing.
- Persisted evidence: synthetic TXT/Markdown/HTML/CSV/TSV originals and native payloads survive a
  fresh repository reread and exact quote validation; tampered bytes/metadata fail closed.
- Conversion receipt: immutable canonical serialization, both digests verified, pending unknown
  converter refused, lossy/unknown fidelity cannot claim complete-record eligibility.
Root owns independent adversarial tests, scoped lint, documentation and local commits. Workers are
terminal GLM 5.3 Flash sessions; no build/test/git ownership, no nested delegation or wrapups.

### Conversion receipt foundation accepted (2026-09-29)
The pure immutable receipt, deterministic identity, strict codec and verified original/derived byte
wrapper pass 30 focused domain checks. Root reviewed and corrected the coverage interpretation:
complete fidelity may carry warnings but then is not complete-record eligible; unknown fidelity
may have no known omission details; pending converter identity is never eligible or verifiable.
Every converter/time/media/coverage field is bound into identity. This is receipt integrity, not
proof of converter installation, execution or truthful fidelity. Native quote verification still
refuses converted inputs. Persisted conversion chains and converter evidence remain later gates.


### Native persistence accepted (2026-09-29)
The additive native inventory, strict v1/v2 snapshot decoding, VerifiedNativeRepresentation and
core-owned native payload writes/rereads are implemented. Both formats share storage primitives.
Original-only/PDF-only JSON retains its previous v1 shape; mixed PDF/native histories use v2.
Native payloads bind their actual introduction revision, not merely an in-range revision number.
The common introduction check covers verified reads and exact write replay. Initial create refuses
pre-populated inventories; native additions verify source membership, original bytes, payload media
and digest inside the existing state-locked transaction. Failed additions/replays roll back.

Root acceptance: 268 focused and affected-neighbor tests passed, zero skipped, including live
disposable-Neo4j checks for five native formats, races, immutable history, cross-namespace denial,
corruption, unknown schemas, replay and rollback. The final selection includes conversion/domain,
parser, source and PDF storage neighbors. Scoped Ruff F/ASYNC passed. Native source and conversion
construction passed with socket connections denied and no runtime/Graphiti import. Six frozen PDFs
still bridge with 676 pages in order and 36 exact primary quotes. This bridge is prior extraction
compatibility, not new PDF extraction or persisted real-corpus v2 evidence. The new persisted native
fixtures are synthetic. Artifact validation still reports the same 26 unrelated preexisting findings
among 240 records; this plan has no finding. Full-suite/exact-SHA CI has not run or been published.

Invariant verification: v2 verified reads/replays require the declared first-introduction snapshot
to contain exact metadata and the preceding snapshot to omit that identity. Authority is the shared
_check_native_introduction check; failures raise DocumentSourceCorruptionError and writes roll back.
Direct constructor/replace/source-decode paths share the source inventory validation; byte/media
verification is owned by VerifiedNativeRepresentation. Raw metadata reads are not evidence checks.
Bounded local import/call-site inspection replaced the known stale structural index. Current supported
writers are covered; arbitrary database edits remain outside the write contract and are checked on
verification. No legacy native records or production activation exist in this slice, so there is no
backfill or mixed-deployment enforcement claim.

Next gates: persist original-to-derived conversion receipts/bytes and bind converted quotations to
that lineage; obtain explicit converter configuration and fidelity evidence before execution. Then
real PDF adapter integration, source admission/grants, claims/projection invalidation, canonical
backend/public facade and installed external consumer proof. Keep this plan IMPLEMENTING. A separate
PI repository remains a later consumer/ownership decision, not a prerequisite for these core contracts.

## Supplied conversion persistence and citation wave (2026-09-29)
Accept explicitly supplied derived bytes and conversion receipts; do not execute a converter.
Add two typed SourceRecord inventories (conversion_renditions and converted_representations),
with snapshot schema 3. Keep exact v1/v2 serialization when these inventories are empty. An outer
ConvertedRepresentation identity binds receipt ID plus the inner parser representation identity,
so identical derived bytes under different converter receipts do not collapse lineage.

Retain derived bytes in one additive DocumentConversionRendition label through the existing core
transaction, source lock and immutable snapshots. Converted text payloads reuse the existing
DocumentRepresentationPayload label at schema 3. Both renditions and converted representations
must bind their actual first-introduction revision on reads/replay. Cross-namespace or historical
absence cannot resolve future or foreign bytes. Original receipts are unchanged.

The pure verified converted value checks original/derived hashes, both source inventories, receipt
identity, parsed-byte identity, output media and payload digest. Shared exact-quote validation keeps
Unicode/locator rules identical; native verification continues refusing converted input. Conversion
omissions/warnings must propagate into payload coverage. Unknown fidelity is pending for citations;
known partial fidelity supports exact derived quotes but never a complete-record claim. These tests
use synthetic supplied renditions and make no converter installation/execution claim.

Integration acceptance: persisted source->rendition->representation->quote reread, changed converter
settings preserving old quotes, original receipt retention, same bytes/different receipt identity,
concurrent expected-revision writes, rollback, corruption and unknown-schema original access,
first-introduction tampering, namespace denial and partial spreadsheet/office omissions. Root owns
central checks and commits; the two GLM workers have disjoint source-file scopes.

Parallel PDF integration: an explicitly constructed internal PypdfDocumentParser will use the host's optional pypdf dependency, with its actual version in parser identity. No default router activation or packaging/dependency change. Verify with task-local pypdf 6.9.2 (matching the frozen corpus), real synthetic PDFs, page failure/OCR coverage, input/page/output bounds and existing frozen public originals. General non-text/layout omissions keep successful extraction partial; byte/page/output checks are not CPU or decompression isolation. Module import must not load pypdf or runtime. No production ingestion is authorized.

## Precision-preserving claim prerequisites (2026-09-29)
Continue independently of benchmark gold signoff with a reusable pure TimeValue and
IntervalEndpoint contract in domain/document_time.py. These values are shared source-claim
primitives, with no PI vocabulary, database, transport or grant issuance. Exact kinds are
day, instant, month, year, interval, unknown; exactly the matching fields are present and
basis is nonblank. Preserve original label and endpoint precision, never manufacture dates.
Validate calendar dates, explicit UTC instants and nonboolean years 1..9999. Reject intervals
whose endpoints are definitely reversed; mixed precision compares possible calendar ranges
for validation only, without storing invented endpoint dates. Equal/overlapping endpoint
ranges are allowed and never prove event order. Frozen reconstruction uses identical checks.
Root reviews code and boundary tests centrally. No claim persistence or benchmark acceptance
is asserted by this prerequisite. Follow with core claim/admission architecture only after
the source/conversion wave is accepted.

## Conversion and PDF acceptance (2026-09-29)
Root accepted the supplied conversion/PDF slice after correcting worker fixture errors,
first-introduction verification on converted reads/replays, native v2 serialization compatibility
and mismatched retry-byte acceptance. Combined affected selection: 354 passed, zero skipped;
the final additional retry regression and its conversion neighbors: 27 passed, zero skipped.
Scoped Ruff F/ASYNC passed. Actual synthetic native and converted PDF citations survive stored
rereads; changed converter settings preserve historical lineage and original receipts.
New pypdf extraction matches all 676 frozen pages and 36 primary quotes across six originals;
OCR-required counts by manifest order are 0,3,10,6,86,0. Supplemental visual transcriptions
were not checked. This is compatibility, not semantic gold or extraction benchmark acceptance.
No actual converter, production ingestion, public source facade or installed consumer proof.
Workers resolved to GLM 5.3 Flash and ended; root owns verification and local integration.


Time prerequisite accepted: 70 focused boundary checks pass with scoped Ruff F/ASYNC clean.
Root corrected a test expecting interval reversal for an impossible February 29, and removed
an unused import. Pure imports plus fiscal-period construction pass with sockets denied and
without pypdf/Graphiti/runtime imports. Worker used the verified GLM 5.3 Flash model and ended.
It reported static parsing despite the no-compile fence; root did not use that as acceptance.
No claim storage, extraction accuracy, query or time-range matching is claimed.
