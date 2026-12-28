## 2026-12-27 - Keyword search returns the same results on Neo4j and FalkorDB

- Keyword search is now ranked by Menhir itself, so Neo4j and FalkorDB return the same results in the same order.
- On Neo4j, the order of keyword search results can change after this upgrade.
- Keyword searches take longer in large namespaces. On a prototype they took about 0.02 s at 1,000 records, 0.2 s at 14,000 records and 0.8-0.95 s at 60,000 records.
