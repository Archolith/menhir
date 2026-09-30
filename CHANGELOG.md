## 2026-09-29 - Bind collection query inputs and capture complete claim inventories

- `domain/document_records_query.py`, `domain/document_money.py`: immutable explicit-collection filters share exact money validation and bind canonical query identity.
- `infrastructure/document_claim_repository.py`: bounded, read-only complete claim-ID prefixes reject gaps and preserve historical membership under concurrent insertion.
- Query/inventory and affected money, time and claim-store checks: 184 passed; final query boundary checks: 46 passed; scoped Ruff passed.
- Architecture, data-model and claim-plan notes distinguish internal prerequisites from public execution, authorization and complete coverage snapshots.

## 2026-09-29 - Persist advisory claims with pinned evidence and atomic watermarks

- `infrastructure/document_claim_repository.py`: core-owned immutable claims reload stored evidence and premises, preserve exact source/extension bindings, and serialize namespace revisions.
- `tests/infrastructure/test_document_claim_repository.py`, `test_document_claim_atomicity.py`: 38 direct checks cover all evidence forms, races, rollback, historical pins, corruption and current byte verification; 196 affected checks passed overall.
- `.agent/architecture.md`, `.agent/data_models.md`, active claim plan: document storage boundaries and the remaining review/query/runtime integration.

## 2026-09-29 - Match documentary dates without inventing precision

- `domain/document_time.py`, `domain/document_time_query.py`: share calendar-bound comparisons and classify inclusive date-filter matches without changing source dates or fiscal labels.
- `tests/domain/test_document_time_query.py`: 19 direct cases plus 70 existing TimeValue checks passed; pure imports and matching also passed with network denied.
- `.agent/architecture.md`, `.agent/data_models.md`, active claim plan: distinguish filter precision from truth and world/belief-time validity.

## 2026-09-29 - Persist shared collection membership and encode claims strictly

- `domain/document_collection.py`, `infrastructure/document_collection_repository.py`: named collections share source identities; atomic membership revisions preserve history and evidence.
- `domain/document_claim_codec.py`: bounded versioned JSON preserves complete candidate claims without granting authority.
- Collection, codec, claim and source-storage checks: 171 passed, including real concurrency, injected rollback, foreign-source refusal and malformed stored/wire data.
- `.agent/architecture.md`, `.agent/data_models.md`, active claim plan: document accepted internal boundaries and remaining claim-store/query integration.

## 2026-09-29 - Verify advisory claims against exact documentary evidence

- `src/menhir/domain/document_claim.py`: immutable claims, actors and typed review receipts; registered schemas, exact citations and source-statement premises required for advisory verification.
- `tests/domain/test_document_claim.py`, `test_document_claim_boundaries.py`: claim and citation selection passed 70 checks, including independent duplicate-evidence, foreign-premise and immutability regressions.
- `.agent/architecture.md`, `.agent/data_models.md`, active claim plan: record the integrity-only boundary and the approved named collections with shared sources.

## 2026-09-29 - Register immutable payload schemas and share citation contracts

- `src/menhir/extensions.py`, `src/menhir/domain/document_payload.py`: optional host-bound payload schemas, deeply frozen JSON, bounded strict codecs and version refusal while preserving existing registration defaults.
- `src/menhir/domain/document_money.py`, `document_citation.py`: exact monetary values and common legacy/native/converted citation verification without authority promotion.
- Payload/extension tests: 111 passed; money tests: 77 passed; citation and affected domain tests: 166 passed. Frozen corpus primary citations: 36 verified with network denied.
- `.agent/architecture.md`, `.agent/data_models.md`, plan/index: record accepted prerequisites, pending advisory claim envelope and the collection-scope decision required before storage/query integration.

## 2026-09-29 - Preserve documentary date and reporting-period precision

- `src/menhir/domain/document_time.py`: reusable immutable date, UTC instant, month, year, interval and unknown values with required basis and preserved source wording.
- `tests/domain/test_document_time.py`: 70 passing checks cover calendar validity, shape exclusivity, partial dates, ambiguous intervals and reconstruction.
- `.agent/architecture.md`, `.agent/data_models.md`, active multiformat plan: record pure contract scope; claim persistence and timeline semantics remain separate work.

## 2026-09-29 - Verify persisted conversion lineage and explicit PDF parsing

- `src/menhir/domain/document_converted_source.py`, `document_source.py`, `document_representation.py`: immutable converted inventories, receipt-bound identity, coverage propagation and shared exact quotation checks.
- `src/menhir/infrastructure/document_source_repository.py`: store supplied derived bytes through core transactions, preserve v1/v2 compatibility, and check actual provenance history on reads/retries.
- `src/menhir/services/document_pdf_parser.py`: explicit optional pypdf adapter with physical pages, OCR/failure disclosure and conservative coverage.
- Converted-domain, conversion-storage, native-compatibility and PDF tests: 354 combined checks passed; final retry correction and neighbors 27 passed. Six frozen PDFs retain 676 exact pages and 36 primary quotes.
- `.agent/architecture.md`, `.agent/data_models.md`, active multiformat plan: record internal boundaries and remaining claim/admission/public API work.

## 2026-09-29 - Persist native document representations through core storage

- `src/menhir/domain/document_source.py`, `src/menhir/domain/document_native_source.py`: add a typed native inventory and verified source/payload binding while retaining the legacy PDF contract.
- `src/menhir/infrastructure/document_source_repository.py`: share versioned payload storage, preserve v1 snapshots, and verify native introduction history on reads and replay.
- `tests/domain/test_document_native_source.py`, `tests/infrastructure/test_document_native_persistence.py`, `tests/infrastructure/test_document_native_atomicity.py`, `tests/infrastructure/test_document_native_source_roundtrip.py`: cover persisted quotes, races, rollback, corruption, schema compatibility and exact lineage binding.
- `.agent/architecture.md`, `.agent/data_models.md`, `.agent/plans/menhir-document-multiformat-foundation.md`: record 268 passing focused checks and keep converted evidence, runtime admission and public APIs gated.

## 2026-09-29 - Define immutable document conversion receipts

- `src/menhir/domain/document_conversion.py`: bind original and derived bytes to explicit converter metadata and conservative coverage rules; unknown converters remain pending.
- `tests/domain/test_document_conversion.py`: verify canonical decoding, metadata identity, byte tampering, pending refusal and coverage in 30 focused checks.
- `.agent/architecture.md`, `.agent/data_models.md`, `.agent/plans/menhir-document-multiformat-foundation.md`: describe receipt integrity and keep converter execution, persisted lineage and converted citations gated.
