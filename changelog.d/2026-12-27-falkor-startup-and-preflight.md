## 2026-12-27 - FalkorDB opens reliably and its saga check stops warning about Neo4j

- On FalkorDB, Menhir no longer fails to start when the graph server is still a moment away from accepting connections. It also waits up to about a minute, instead of about 12 seconds, for a large graph file to load.
- On FalkorDB, `menhir saga-preflight` and startup no longer warn about a missing Neo4j read deadline.
