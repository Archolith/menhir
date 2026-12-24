## 2026-12-23 - Erases blank the text of every dependent View version (ADR 0028 step 4, #901)

- All four erase paths (single memory, namespace, and the turn-evidence purge on both engines) now
  leave a View built from the erased memory as an empty node. Its text, values and subject names
  are removed from every version (current, superseded and retired), including text that came from
  other memories, and the node keeps its identity and retire stamp.
- Current-value and value-history Views (`scalar_state`, `scalar_history`) can be rebuilt from what
  is left when consolidation runs with scalar state enabled. Timelines, counters and admission
  records are not rebuilt.
- Views retired by erases done before this change are not yet cleaned. Docs updated in
  `docs/your-data.md` and `.agent/data_models.md`; ADR 0019 decision 6 is amended with a note
  pointing to ADR 0028.
