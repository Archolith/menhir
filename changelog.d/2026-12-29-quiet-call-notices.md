## 2026-12-29 - Quieter log on Neo4j 2026.11

- Neo4j 2026.11 reports an older way of writing nested queries as deprecated each time such a query runs, which added several warnings to the log for one recall. The queries still work, so Menhir no longer logs that one notice. Every other database notice is still logged.
