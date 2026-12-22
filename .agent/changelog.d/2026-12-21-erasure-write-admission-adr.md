## 2026-12-21 - ADR 0028: one write admission for erased sources

- `adr/0028-one-write-admission-for-erased-sources.md` extends ADR 0018: every writer of text from an erasable source passes one check, and an erase records retry keys so a late retry cannot restore the text. It amends ADR 0019 (retired Views lose their text) and ADR 0020 (digests of erased retry keys are kept). Accepted by the owner for 0.4; not implemented yet.
