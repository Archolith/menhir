## 2026-12-28 - Splitting an entity on FalkorDB moves its incoming facts

- FalkorDB only: splitting an entity left facts that point at it on the original entity, while still
  reporting success. Those facts now move with the rest, and undoing the split moves them back. Neo4j
  was not affected.
- Splits made on FalkorDB before this fix are not changed.
