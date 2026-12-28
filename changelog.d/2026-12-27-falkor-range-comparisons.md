## 2026-12-27 - FalkorDB: compare indexed dates, uuids and keys as text

- On FalkorDB, comparing an indexed date, uuid or key with `<`, `<=`, `>` or `>=` could return the
  wrong rows. Holding an index on the property made the comparison unreliable, so a cleanup could
  delete a freshly created empty episode, and the timeline, session recovery and paging could show
  the wrong rows or miss rows. These comparisons now compare the values as text.
- Results on Neo4j are unchanged. No data migration is needed.
