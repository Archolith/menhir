## 2026-12-24 - Fix: code graph answers for impact, tests and calls (#912, #913, #1523, #1524)

- `src/menhir/infrastructure/graph_structure_reads.py`, `query_structure.py`: "Cross-project impact" in `blast_radius` now lists the projects that depend on the changed one. Before, it listed the projects the changed one depends on; those now have their own section, marked as not impacted.
- `structure_queries_reads.py`, `structure_queries_core.py`: `affected_tests` gives a full-suite command for each stack that has a changed file but no selected test. Before, a TypeScript change next to a Python change with tests got only the pytest command. Changed files with no known test runner are listed.
- `polyglot_treesitter_imports.py`, `polyglot_treesitter_resolve.py`: Rust `use` trees (`use crate::{a, b::c}`, `self`, `super`, aliases) now give import edges to the right files.
- `polyglot_treesitter_resolve.py`, `project_scanner.py`: a call whose name matches functions in several files gets no call edge, instead of an edge to one of them picked by order.
- The scanner schema is now 16, so each project is scanned in full once after the update.
