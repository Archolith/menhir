## 2026-12-29 - Preserve Lean proof references on rescan

- Retain unchanged theorem identities in both structure writers and invalidate changed outgoing evidence, including edits with a restored mtime (#1880, #1881).
- Mark callers pending when a referenced declaration disappears. Gate local proof reads and compiler refresh on project identity and scan completion.
- Add an opt-in Neo4j restart regression with a Lean compiler oracle in tests/fixtures/lean_rescan.
