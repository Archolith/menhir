## 2026-12-29 - Index Lean 4 declarations and module imports in large local projects

- `project_scanner_lean.py` resolves explicit header imports to selected files inside the same Lake root.
- `project_scanner.py` stores those edges as IMPORTS and recognizes standalone Lake projects.
- `project_scanner_core.py` raises the local file ceiling to 150,000 and invalidates previous scanner fingerprints.
- `docs/post-install.md` describes scope and budget limits. The scanner and end-to-end tests document the separate local and remote caps.

- `project_scanner_lean_symbols.py` extracts theorem and lemma names with lexical scope and line numbers.
- `project_scanner_lean.py` uses bounded concurrent file reads. Cache access and results remain ordered.
- `snapshot/observation.py` accepts the Lean stack label and theorem and lemma symbol kinds.
- `tests/test_project_scanner_lean.py` covers parser cases, read safety, serial parity, caching, limits and snapshots.
