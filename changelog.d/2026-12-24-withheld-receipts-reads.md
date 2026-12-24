## 2026-12-24 - more reads withhold a covered memory's text (#884)

- While an erase marker sits on a memory or an erase is unfinished in its namespace, `get_provenance` answers `withheld`, never "not found", and returns no name, episodes, evidence or anchor paths. For a memory no erase covers, its episodes leave out the covered ones.
- A processing status read of a covered episode keeps its identity and state, with no name, content, summary or error text.
- Conflict group listings leave covered members out; a lookup by group id keeps a member held only by an unfinished erase, with its id and status but no name or content.
- While an erase is unfinished, `resolve_conflict` refusing to remove a PROMOTED member gives its id, not its name.
- The enrichment queue listing leaves covered episodes out, and the stale-enrichment read keeps the row with no name or error text.
- A todo's inbound links leave covered memories out.
