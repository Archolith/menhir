## 2026-12-18 - Correct stale Graphiti fork and FalkorDB wording

- `pyproject.toml` and `.agent/architecture.md` describe the Graphiti fork as synced to upstream v0.32.1 instead of based on 0.31.2.
- `.agent/architecture.md` no longer says the Falkor backend cannot be chosen from setup or the environment; it is opt-in through `menhir setup --backend falkor` or `MENHIR_GRAPH_BACKEND=falkor`.
- `cypher_dialect.py` cites the GitHub issue numbers (#1216, #1217) instead of the old Forgejo ones.
- `docs/runbooks/release.md` uses a placeholder fork version in the bump example.
