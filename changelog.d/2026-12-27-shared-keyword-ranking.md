## 2026-12-27 - Keyword search returns the same results on Neo4j and FalkorDB

- Keyword search is now ranked by Menhir itself, so Neo4j and FalkorDB return the same results in the same order.
- On Neo4j, the order of keyword search results can change after this upgrade.
- For some keyword searches the matches themselves change, not only their order. On FalkorDB words are no longer split at dots, apostrophes or colons, so a search for 'config' no longer matches 'config.py'. On Neo4j a row that matches only common words such as 'to' or 'the' is no longer returned: 'to alpha' no longer returns 'to do'. A query of 128 words or more used to return nothing and now searches its first 128 distinct words.
- Keyword searches take longer in large namespaces. In tests on both databases a typical search took about 0.02 s in a namespace of 500 entities or facts, 0.3-0.4 s at 14,000 and 1.1 s at 53,500; the slowest took about 0.1 s, 0.9 s and 3 s.
