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
