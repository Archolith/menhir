## 2026-12-26 - Accepting unreachable leftover text names each column

- `scripts/accept_erasure_residue.py` now needs `--column table.column` for each column whose
  unreachable rows you accept (repeat it for more than one). It used to accept every column at
  once, which could hide leftover text nobody had looked at. `--dry-run` lists the columns and
  their row counts. An unknown column, or one whose table has no integer primary key, is refused
  and nothing is recorded. Waivers you already recorded keep working unchanged.
- The accepted row count and the cut-off row id now come from one read, so a row written in
  between is no longer accepted without being counted.
