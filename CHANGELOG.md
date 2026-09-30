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

## 2026-09-29 - Parse native documentary text and tables internally

- `src/menhir/services/document_parsers.py`: add bounded UTF-8 TXT/Markdown, static HTML and CSV/TSV adapters with truthful coverage, deterministic locators and explicit unsupported/conversion-required routing.
- `src/menhir/domain/document_source.py`: prevent non-PDF originals from acquiring legacy physical-page representations; original-byte retention remains format-neutral.
- `tests/test_document_parsers.py`, `tests/test_document_parser_boundaries.py`, `tests/infrastructure/test_document_native_source_roundtrip.py`: verify parser behavior, HTML omissions and five stored-original-to-exact-quote flows.
- `tests/domain/test_document_representation_boundaries.py`, `tests/infrastructure/test_document_source_atomicity.py`: prove the format boundary and transactional refusal.
- `.agent/architecture.md`, `.agent/data_models.md`, `.agent/plans/menhir-document-multiformat-foundation.md`: record 204-test acceptance and separate remaining native persistence/conversion/public API gates.

## 2026-09-29 - Add versioned native document location contracts

- `src/menhir/domain/document_representation.py`: add immutable schema-v2 units, kind-specific locators, truthful coverage/status, canonical serialization and exact native quote verification; bridge existing PDF records without mutation.
- `tests/domain/test_document_representation.py`, `tests/domain/test_document_representation_boundaries.py`: cover version refusal, namespace/hash/locator boundaries, Unicode, natural page order and explicit omission reasons.
- `.agent/architecture.md`, `.agent/data_models.md`, `.agent/plans/menhir-document-multiformat-foundation.md`: record pure contract acceptance and remaining parser/conversion/persistence gates.

## 2026-09-29 - Persist immutable documentary sources internally

- `src/menhir/infrastructure/document_source_repository.py`: add explicit core-owned storage with namespace-scoped reads, hash verification, immutable snapshots, receipt reservations and revision-locked additions.
- `tests/infrastructure/test_document_source_repository.py`, `tests/infrastructure/test_document_source_atomicity.py`: cover live replay, concurrency, rollback, historical lookup, corruption and independent original-byte access.
- `.agent/architecture.md`, `.agent/data_models.md`, `.agent/plans/menhir-document-source-persistence.md`: describe internal activation, storage limits and compatibility boundaries.
- `.agent/plans/menhir-document-multiformat-foundation.md`, `.agent/plans/README.md`: plan additive native locators without silently changing existing PDF snapshots.

## 2026-09-28 - Validate documentary source identities and citations

- `src/menhir/domain/document_source.py`: add immutable source, receipt, representation, coverage and span contracts with deterministic identities and exact verification.
- `tests/domain/test_document_source.py`: cover malformed input, mutable collections, unknown acquisition times, failed extraction, byte/text tampering and Unicode offsets.
- `.agent/plans/menhir-document-source-foundation.md`, `.agent/architecture.md`: document internal source ownership and verification limits; public APIs and admission remain separate.

## 2026-09-28 - Scope projection recovery before queue limits

- `src/menhir/infrastructure/projection_lifecycle_repository.py`: add parameterized definition-scoped pending selection while preserving global reads and corruption guards.
- `src/menhir/services/projection_reconciliation.py`, `src/menhir/services/scalar_projection_reconciliation.py`: request scoped recovery instead of filtering a bounded global page.
- `tests/test_projection_reconciliation.py`, `tests/test_scalar_projection_reconciliation.py`, `tests/infrastructure/test_projection_lifecycle_repository.py`: verify starvation refusal, compatibility and real disposable-database recovery.
- `.agent/plans/menhir-scoped-projection-recovery.md`, `.agent/architecture.md`: record scope, live verification and remaining scheduler limitations.

## 2026-09-28 - Share projection dispatch and bounded recovery

- `src/menhir/services/projection_reconciliation.py`: add an internal registry-aware coordinator that commits through existing lifecycle fences and reports bounded recovery successes and failures.
- `src/menhir/services/scalar_projection_reconciliation.py`: route scalar commits through the shared coordinator while preserving scalar derivation IDs and fail-fast recovery behavior; reject invalid operation IDs before dirtying.
- `.agent/architecture.md`, `.agent/plans/menhir-projection-dispatch-slice.md`: keep extension registration separate from trusted core persistence adapters. Generic source loading, builder execution wiring and recovery fairness remain deferred.
- `tests/test_projection_reconciliation.py`, `tests/test_scalar_projection_reconciliation.py`, `tests/infrastructure/test_projection_lifecycle_repository.py`: add dispatch, recovery and repository-fence regression checks.

## 2026-09-28 - Wire explicit host extension registration

- `src/menhir/extensions.py`: expose existing projection/ViewKind contracts and validate instance-local registration batches while preserving built-ins.
- `src/menhir/core/bootstrap.py`, `src/menhir/infrastructure/memory_graph_adapter.py`: pass explicit host registrations through the service builder to the real View repository before startup resources are created.
- `tests/test_extension_registration.py`: cover registration refusal, isolation and production builder wiring; generic execution and source APIs remain deferred.
- `.agent/architecture.md`, `.agent/plans/menhir-extension-registration-slice.md`: document the registration-only boundary and verification scope.
