## 2026-12-24 - the explorer and other reads withhold a covered memory's text (#884)

- The explorer leaves out a node covered by an erase marker or an unfinished erase in its namespace, or shows a `withheld` notice without its text.
- `GET /views` counters and their history leave covered nodes out.
- The session-entity listing (admin backend operation) leaves covered nodes out.
