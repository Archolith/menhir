## 2026-12-21 - FalkorDBLite turn-evidence purge holds its namespace

- erasing a namespace on FalkorDB now blocks concurrent writes to it while its captured turns are removed.
