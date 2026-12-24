## 2026-12-24 - Fix: code graph answers for impact, tests and calls (#912, #913, #1523, #1524)

- `src/menhir/infrastructure/graph_structure_reads.py`, `query_structure.py`: "Cross-project impact" in `blast_radius` now lists the projects that depend on the changed one. Before, it listed the projects the changed one depends on; those now have their own section, marked as not impacted.
- `structure_queries_reads.py`, `structure_queries_core.py`: `affected_tests` gives a full-suite command for each stack that has a changed file but no selected test. Before, a TypeScript change next to a Python change with tests got only the pytest command. Changed files with no known test runner are listed.
- `polyglot_treesitter_rust.py` (new), `polyglot_treesitter_imports.py`: Rust `use` trees (`use crate::{a, b::c}`, `self`, `super`, aliases, inline modules) now give import edges to the right files.
- `polyglot_treesitter_bindings.py`, `polyglot_treesitter_call_resolve.py` (new): a call gets an edge only when the language's scoping rules name one definition. Import aliases, same-package functions and parameters that hide an import are followed; a name imported from outside the repository, or whose target does not hold the definition, gets no edge. Before, the scanner picked a same-named function from any imported file.
- `polyglot_treesitter_scope.py`, `polyglot_treesitter_fields.py` (new): names are resolved in real lexical scopes (hoisting, closures, shadowing) and field types come from the enclosing class only. A call on a local of unknown type now gets no edge.
- `affected_tests` also covers changed test files that no selection runs, names selected tests with no known runner, and no longer adds a root `pytest` for paths missing from the index.
- In a project past the 20,000-symbol cap, a call gets no edge when a file without stored functions could also hold the definition.
- The scanner schema is now 17, so each project is scanned in full once after the update.
