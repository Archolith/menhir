## 2026-12-27 - FalkorDB text joins and Neo4j as the supported default

- FalkorDB 4.22.1 (falkordblite 0.11.0) joins strings with `+` in a 512-byte buffer, and returned
  the wrong text with no error when the left side was already 512 UTF-8 bytes. Menhir's FalkorDB
  queries that build text of unbounded length (names, paths, content, facts, display text and
  caller keys) now join through `CypherDialect.join_text`, which emits `string.join` on FalkorDB.
- Neo4j still joins with `+` and produces the same text. Stored text and keys are unchanged
  for inputs that worked before, and data already written wrongly is not repaired.
- FalkorDB is labelled experimental and Neo4j is the supported default. Interactive `menhir setup`
  now suggests `neo4j` on every platform, and an already configured backend is kept.
