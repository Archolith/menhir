## 2026-12-21 - Fix secret scan pagination skipping tied keys at page boundaries (#1465)

- `src/menhir/infrastructure/secret_scan_queries.py`: Replace single-key `scan_key > $after` pagination with a composite `(scan_key, source_kind, element_id)` cursor rendered through `CypherDialect.element_id`, preserving legacy bare-key `after` compatibility.
- `src/menhir/infrastructure/neo4j_backend/timeline_replay.py` and `src/menhir/infrastructure/falkor_backend/reads_provenance.py`: Pass `NEO4J` / `FALKOR` dialects explicitly to `secret_scan_page`.
- `src/menhir/services/secret_scan.py`: Advance `scan_namespace` pagination using the returned composite `cursor` field.
- `tests/test_secret_scan.py` and `tests/infrastructure/test_secret_scan_parity.py`: Add regression tests covering within-query and cross-query tied keys straddling page boundaries, cursor codec validation, and Neo4j/FalkorDB dialect rendering.
