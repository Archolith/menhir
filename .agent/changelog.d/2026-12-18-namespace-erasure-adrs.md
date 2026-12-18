## 2026-12-18 - ADRs 0017-0020 for namespaces and erasure

- `adr/0017-namespaces-organize-not-isolate.md` records the 2026-11-15 owner decision that a namespace organizes memory and scopes recall but is not tenancy, and corrects the framing of ADR 0005 without changing its mechanics.
- `adr/0018-erasure-fences-every-writer.md` records the erasure fence: an erase seals a per-namespace epoch that Graphiti's publish and every other registered writer of memory text check in their own transaction, enforced by the copier-registry lint.
- `adr/0019-shared-facts-re-derived-after-erase.md` records how an erase treats facts other memories support: kept, blanked, hidden from recall and re-derived from the remaining sources, with unknown provenance reported as `erased_incomplete`.
- `adr/0020-erasure-keeps-no-copy.md` records that the erase record holds ids only, sidecar content is blanked under `secure_delete` and compacted out of the file, and a denylist stops late writers.
