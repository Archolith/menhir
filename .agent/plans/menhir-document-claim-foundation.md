---
artifact_schema: 1
artifact_uuid: 0830e732-cad5-4b84-ae2c-7ed8cb34430b
artifact_type: plan
artifact_status: IMPLEMENTING
---

# Reusable documentary claim value and schema foundation

## Scope and ownership
The source/conversion slice is accepted. Continue the approved claim stage with pure
values and host-registered payload validation. Core owns immutable envelopes and
verification; extension owns vocabulary/schema semantics. No PI repository, production
ingestion, grant issuance, authority escalation, independent store or new temporal engine.
This implements prerequisites; it does not advertise public claim writes or read authority.

## Design
Use recursively immutable JSON mappings and sequences, copied from caller input, with
strict canonical encoding and explicit depth/size limits. Unknown payload kind/version
fails closed. Host-supplied validators are trusted executable configuration, never a
wire argument. Validation returns no replacement payload or inferred semantics. Registration
is instance-local, immutable and additive through the existing ExtensionRegistration;
duplicate kind/version bindings within an extension and invalid versions refuse before
runtime construction. Each extension resolves only its own schemas. Preserve existing
projection registration, built-ins and empty defaults.

Source-independent money values preserve exact finite decimal strings and printed display,
category/role without any automatic aggregate-to-payment inference. Numeric comparison uses
Decimal directly (equivalent scales compare equal), never existing scalar identity strings:
that known issue remains an authoritative projection gate, not an excuse to fork its engine.
Currency is an explicit uppercase three-letter token; confirming it against a versioned
ISO registry is a host/profile obligation. Do not claim a live registry validation.

Follow this prerequisite with exact typed citation and SourceClaim envelopes, reviewed
association history, complete premise/grant binding, core transactions and existing lifecycle
invalidation. Public MemoryBackend/RuntimeProvider/BackendClient operations follow those
boundaries, never a parallel facade. Real benchmark acceptance still needs human gold signoff;
deterministic infrastructure work uses clearly labeled synthetic fixtures meanwhile.

## Acceptance and risks
Defensive deep copying, tuple/map immutability, duplicate/unknown schemas, registered validator
isolation, finite JSON numbers, type/size/depth rejection and exact Decimal values are tested.
Imports do not construct a runtime or perform I/O. Existing registration/bootstrap tests
remain the compatibility oracle. Root reviews code, performs all checks, and commits locally.
Do not enable any runtime source writes until concrete extension schemas and source-bound
admission are implemented. Callable validator trust is not derived from a serialized field.

## Citation prerequisite
Add a pure DocumentCitation value (span identity, representation identity, unit identity, typed locator, half-open Unicode offsets and exact quote). A common verifier delegates to the existing legacy-PDF, native and converted verifiers, requiring explicit namespace and exact representation identity. Legacy locators must match physical page plus any recorded printed label; derived page locators remain derived. No authorization, grant, acquisition or source mutation is inferred by citation verification. Preserve all old verifiers and test wrong representation, namespace, locator, offsets, text and OCR/failed-page refusal across all three evidence forms.

## Advisory claim envelope
Add a pure SourceClaim candidate envelope using DocumentCitation, TimeValue, frozen payloads,
ActorMention/EntityLink and typed review receipts. Preserve interpretation, source classification,
review, confidence and authority as independent fields. Candidate construction is not authority
or evidence admission. A separate pure verifier checks host-selected payload schemas, every
citation against supplied verified same-source evidence, and exact same-namespace source-statement
premises for inferences. The returned VerifiedSourceClaim carries frozen source/premise bindings.
Only advisory/no-grant claims are accepted in this prerequisite; no grant is invented. Future
non-advisory support must reuse existing core admission decisions and complete source-set binding.
Review entries are shaped/validated here but only an authenticated core operation may issue them;
no transition, link resolution, correction or persistence side effect is introduced. Unknown schema,
missing/foreign evidence, wrong premise interpretation and confidence promotion all refuse. Quote
integrity never establishes the truth of an allegation or completeness of the acquired corpus.
## Required scope decision before storage/query integration
The approved architecture promises queries within corpus_id, but frozen Phase 0 RecordsQuery scopes all matches to namespace and supplies no corpus membership/selection operation. Root prepared two concrete choices in the task output collection-scope-decision.md: explicit named collections (recommended; shared sources may belong to several) versus one collection per namespace for this release. User input is required to settle this conflicting result-set/completeness contract before storage/index/cursor/public query integration. Pure values, registered schemas, common citations and advisory claim verification proceed independently. Do not silently treat corpus as an authorization boundary or change source identity.


## Prerequisite acceptance
Payload and original extension/bootstrap selection: 111 passed. Monetary boundaries: 77 passed.
Citation plus existing source/native/converted/representation neighbors: 166 passed (including
33 new citation tests). Scoped Ruff F/ASYNC passed. Pure imports and registered synthetic money
validation passed with sockets denied and no runtime/Graphiti/pypdf imports; the common citation
adapter verifies all 36 frozen primary corpus quotes. This is not semantic gold acceptance.
Root corrected canonical mapping serialization, mutable registry attributes, default construction,
byte/depth limits, semver newline handling, malformed fixtures and the citation input guard.
The payload/citation/money GLM sessions ended; claim-envelope implementation is a later bounded
worker in this same plan. All models resolved to the requested GLM 5.3 Flash. The claim store and
query result-set contract await the collection-scope decision recorded above.

Collection decision resolved by the user on 2026-09-29: implement explicit named collections within each namespace; one source may belong to several. The prior pending-decision gate is closed. Keep source/receipt/representation/claim identities shared; namespace remains the security boundary. Implement explicit membership and collection-bound snapshot/query semantics through the canonical core.

## Named collection storage design
Implement DocumentCollection(collection_id, namespace, name, source_ids, created_at, revision)
with deterministic namespace/name identity, immutable sorted source membership and exact historical
snapshots. Names are preserved and immutable in this first contract; no rename or implicit collection
selection is introduced. Core DocumentCollectionRepository owns two additive labels (state and
revision), explicit activation, expected-revision locking, create/get and set_membership. Sources
remain in DocumentSourceRepository and can appear in several collection snapshots without copying
bytes, claims or acquisition receipts. A new membership verifies same-namespace source existence
inside the core transaction. Removal changes membership only, never deletes evidence. History and
current head bindings are verified; future/unknown schemas refuse, stale changed writes conflict,
exact desired-state replay returns verified current state. Bounded membership count/serialized
snapshot bytes prevent unbounded snapshots. This internal repository is not a new backend or public
query path. Future QuerySnapshot must bind this immutable membership revision plus the namespace
claim revision watermark; membership revision alone is not a complete claim-result snapshot.
## Claim serialization prerequisite
Add a strict pure version-1 JSON codec for SourceClaim and its nested values. Preserve exact
Unicode, time precision, Decimal confidence spelling, ordered citations/actors/reviews and nullable
fields. The codec reconstructs candidates only: it never creates VerifiedSourceClaim, selects a
schema callback, grants authority or performs I/O. Reject duplicate/unknown/missing keys at each
fixed shape, unknown versions, non-finite JSON, wrong scalar/array types and oversized/deep input.
A 2 MiB envelope limit and 64-container depth limit bound encoding/decoding; payload keeps its
existing independent 1 MiB/32-container budget. Direct round trips and hostile JSON tests precede
repository integration. No public wire/backend surface is added by this internal codec.

Advisory envelope acceptance: root reviewed the complete implementation, corrected two malformed
worker fixtures and made invalid enum containers reject as ValueError. 70 focused claim/citation
checks passed (37 claim checks, including seven independent boundary regressions). No persistence,
public operation, review issuance or authority elevation is claimed. Collection and codec work
remain separate slices in progress; the user's named many-collection decision is authoritative.

## Advisory claim persistence design
Use one core-owned immutable DocumentClaimRecord per namespace/claim ID and one
DocumentClaimNamespace watermark/coordination node. Initial create accepts only revision-1,
unreviewed, advisory/no-grant, unsuperseded candidates with no entity links. A host-supplied
extension-ID registry selects payload validation; serialized callbacks are impossible. In the
same core transaction, load original/native/converted evidence through DocumentSourceRepository
using its transaction-scoped adapter, pin the exact source revision, and load already-stored
same-namespace source-statement premises. Commit the canonical claim, extension binding, pinned
source revision and next namespace watermark atomically. Exact retries reverify stored evidence
and return the original immutable record without advancing the watermark; changed content conflicts.
Reads reverify original/rendition bytes and premise evidence. Missing/foreign IDs are opaque absence;
corrupt metadata, future schemas, broken evidence, or unavailable registered schema refuse. Bound
immediate dependencies at 64 by default; candidate bytes retain the codec budget. No extraction,
review mutation, projections, authority elevation, public facade or lifecycle engine in this slice.
A frozen StoredSourceClaim carries verified claim, extension_id and namespace_revision. get may
select an at_namespace_revision watermark; future watermarks refuse and records created later are
absent. Namespace watermark reads are pure (zero when no state). Future review/correction writers
must share the same sequence before collection query snapshots can claim complete stability.

Collection and codec acceptance: 171 focused checks passed with zero skips, including 38 collection
checks, 78 codec checks, 37 claim checks and 18 existing source repository checks. Independent tests
exercise simultaneous membership writers, injected post-snapshot rollback, missing historical
snapshots, limits before decoding, read/replay bounds, foreign sources, removed-source replay,
invalid Unicode and canonical-size growth. Root fixed worker fixture errors, read-limit ordering,
historical-gap detection and decode canonical verification. Scoped Ruff F/ASYNC passed. Disposable
Neo4j 5.26.26 used loopback-only connectivity and no volumes. This is internal infrastructure
acceptance, not public query/runtime or semantic gold acceptance.

## Precision-aware query matching prerequisite
Keep documentary date filtering separate from world/belief-time validity and reuse the existing
TimeValue calendar-bound calculations. A pure TimeFilter has inclusive precision-bearing endpoints;
classify_time_match returns definite, possible, unknown_time or excluded. A claim's entire possible
calendar extent inside the filter is definite; overlap is possible; no known extent is unknown_time;
no overlap is excluded. Null filters classify all observations as definite filter matches without
asserting factual certainty. UTC instants compare by their already-explicit UTC date because query
endpoints stop at day precision. Preserve original fields/labels and arbitrary fractional seconds.
No date normalization, fiscal calendar inference, lifecycle mutation or replacement temporal engine.
Test leap days, month/year boundaries, mixed-precision intervals, UTC day edges and year 1/9999.

Precision-query acceptance: 19 direct date-filter cases plus 70 existing TimeValue checks passed
(89 total). Leap days, midnight edges, arbitrary fractional seconds, month/year overlap, unknown
fiscal labels and calendar extremes are covered. Pure claim codec/collection/date-query imports
and matching passed with sockets denied and no Neo4j, Graphiti, pypdf or runtime imports.

Claim-store review refinement: persist an integrity checksum over canonical claim bytes plus the
namespace/claim ID, extension binding, pinned source revision and namespace watermark. Validate it
on read/replay so changing a pin to another otherwise valid revision or schema binding is detected.
This is accidental-corruption detection, not a signature or authentication against a database writer.
Root verification adds real same/different-claim races, post-record rollback, historical read
immutability, replay/head corruption, and valid-looking metadata substitution cases.

Advisory persistence acceptance: 196 focused checks passed with zero skips, including 38 direct
claim-store checks (13 independent root transaction/integrity cases), affected claim/codec tests
and source/collection repository neighbors. Scoped Ruff F/ASYNC passed. Root corrected the worker's
literal-newline fixture error, fabricated shaping fixture, synthetic schema/parser fixtures,
dependency-space counting, read/replay enforcement, pinned inventory reads, watermark validation,
unchecked late-merge fallback and read-order race. Root added content/metadata checksums and verified
same/different-claim races, post-record rollback, all-premise original-byte checks, conversion-byte
corruption, source-append stability and valid-looking pin substitution. The GLM worker is stopped.
This initial immutable store does not implement review/correction writers, collection query
snapshots, extraction or public backend integration; those remain subsequent approved work.

## Collection-scoped query input prerequisite
Add pure frozen RecordsQuery, MoneyFilter and ActorFilter values using the existing TimeFilter.
RecordsQuery requires collection_id, with optional payload kind/version, money, time, actor,
interpretation, source-classification and review-status filters; page_size defaults to 100 and
accepts 1..1000, cursor defaults null. Strict typed tuples preserve empty-versus-unset filters.
Reuse amount/currency validation from document_money through named shared helpers; do not define
another amount grammar or infer payment meaning. A bounded canonical query encoding/digest binds
namespace, collection, all filter fields and page_size while excluding the cursor. Semantically
set-like filter tuple ordering is sorted for the digest, with duplicate entries rejected. Preserve
original decimal spelling in the value; numeric comparisons continue using exact Decimal. This
pure contract does not authenticate cursors, execute queries or activate a new public facade.

## Bounded immutable claim inventory
Before collection query materialization, add a read-only namespace claim inventory pin. Capture a
namespace watermark, scan only bounded record identity/revision metadata, verify the complete
immutable prefix and return Python-sorted claim IDs. Later inserts cannot enter that prefix.
A second watermark read after metadata capture distinguishes legitimate concurrent insertion
from records ahead of a damaged head. Reject gaps, duplicates, invalid key/namespace/revision
bindings and capacity overflow rather than silently returning incomplete IDs. Claim payloads,
source bytes and current access still require normal per-record verification; inventory IDs are
not verified evidence or authorization. This schema-1 prefix relies on initial immutable claims;
future review/correction writers must version/extend the journal before sharing its watermark.


Query input/inventory verification: the first combined 184 affected checks passed, including actual
concurrent insertion during inventory capture and all 38 claim-store neighbors. Root corrected the
query worker's unset source-classification guard and surrogate fixture, and validated cursor Unicode
outside the hashed payload. Additional direct set-order identity regressions precede commit.

## Authenticated pagination cursor prerequisite
Implement a pure bounded HMAC-SHA256 cursor codec binding explicit namespace, complete query digest,
snapshot revision and offset. Host supplies the secret; tokens are authenticated, not encrypted or
access credentials. Canonical versioned JSON/base64url, strict sizes/types and constant-time signature
comparison reject tampering and ambiguous encodings. Future core execution must still resolve the
complete immutable snapshot, enforce offsets/retention and recheck current access on every page.
No public operation or automatic key configuration is activated by this prerequisite.

Final query-only regression selection: 46 passed, including cursor Unicode and all set-filter
ordering identities. Scoped Ruff F/ASYNC passed on all query-input/inventory changed Python files.

## Pure collection-scoped record matching
Add an internal classifier over already verified claims, explicit collection and RecordsQuery.
Require complete provenance closure inside the selected collection, including every premise source.
Preserve exact actor names and require active entity links; combined actor fields match one mention.
Combined money fields match one host-interpreted MoneyValue using exact Decimal equality. The core
host must later supply these typed facts from the registered payload version; this classifier never
knows PI keys. Unavailable money interpretation is unsupported, while an interpreted empty tuple
is a genuine nonmatch. Apply non-time filters before the existing precision-aware time classifier.
No page execution, totals, access grant, fuzzy matching, review writer or truth inference is added.
Acceptance covers cross-mention/value false matches, full premise closure, unsupported-vs-empty,
empty-vs-unset filters, decimal scale/context and all date categories using real verified fixtures.

Cursor acceptance: 135 cursor/query checks passed, including 89 cursor checks (six independent
root regressions) and 46 query-input checks. Root normalized expected-binding errors, rejected
floats during parsing, bounded encoded segments before decoding and handled signed deep-JSON
recursion. Independent tests prove signature checking precedes JSON parsing and that nonzero
base64 padding bits cannot produce accepted alternate tokens for identical signature bytes.
Scoped Ruff F/ASYNC passed. No public cursor, key management or snapshot-retention service activated.

Record-match acceptance: 136 focused checks passed (31 classifier cases, ten independent root
boundary regressions, 46 query-input cases, 30 claim-envelope cases and 19 time-query cases).
Root repaired two invalid fixture constructions, moved unavailable-money classification after known
scalar/actor exclusions, and made invalid result containers raise ValueError. Scoped Ruff F/ASYNC
passed. Complete provenance membership and same-mention/same-money comparisons are verified; this
is not public execution, snapshot materialization, coverage aggregation or current authorization.

## Reviewed link decision values
Add the first-class pure LinkDecision described by Phase 0 sections 4.10 and 10. One decision has
one opening link receipt and at most one terminal unlink receipt; relinking creates a new decision.
Its own revisions are 1 (linked) and 2 (unlinked). The opening receipt is a claim-targeted command,
so prior/resulting_revision refer to the claim association revision. The unlink receipt targets
this LinkDecision and therefore has its own 1->2 lineage. Do not falsely compare these distinct
aggregate counters as one monotonic review sequence. Explicit identity/mention/entity bindings and
unique review IDs are mandatory. Pure construction/transitions yield untrusted candidates only;
future authenticated core transactions must check current namespace entities/evidence, enforce one
active link per mention, and atomically advance claim association and decision revisions. No core
writer, entity merge or authority promotion is added here. Test different opening claim revisions,
wrong-target unlink, duplicated receipts, repeated unlink and preservation of immutable history.

## Shared review receipt serialization
Reuse the claim codec's exact ReviewEntry/decision-payload shape for standalone candidate receipts.
Factor only its bounded canonical JSON encoder/parser, keeping claim schema 1 unchanged. A separate
review_entry_schema_version=1 wrapper permits reuse by later link/review persistence without fake
claims or duplicated payload/time/actor codecs. Preserve UTF-8, exact values, deep immutable payloads,
2 MiB envelope/depth64 and nested payload budgets. Decoding remains untrusted candidate construction,
never authenticated issuance. Roundtrip every decision type and hostile keys/types/depth/Unicode,
then run all existing claim codec checks to guard compatibility.

Review-codec acceptance: 94 standalone receipt/existing claim codec checks passed (16 new receipt
checks and 78 existing codec checks), followed by all 38 claim-store transaction/integrity cases
against disposable Neo4j. Scoped Ruff F/ASYNC passed. The same bounded JSON and nested review shapes
now serve both envelopes without fake claims or a new authentication path.

Link-value acceptance: 99 link/claim/receipt checks passed (53 link cases, 30 claim cases and
16 standalone receipt cases). Root corrected three invalid test expectations/receipt fixtures and
added five independent invalid-container/target-substitution/receipt-roundtrip cases. IDs follow the
existing claim token rule, preserving exact valid tokens and refusing surrounding whitespace.
The completed GLM worker is stopped; these remain untrusted values, not a link mutation service.
