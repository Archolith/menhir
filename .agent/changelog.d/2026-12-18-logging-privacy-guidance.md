## 2026-12-18 - Document logging failures without leaking user data

- `.agent/workflows/logging-and-troubleshooting.md` gains a section on logging exceptions on data paths: use `withheld_exc_info` and `query_ref`, add data-free fields such as Neo4j status codes, how to test that messages stay out of the log, and the helper's limits.
