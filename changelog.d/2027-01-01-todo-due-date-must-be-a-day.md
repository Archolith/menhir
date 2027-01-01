## 2027-01-01 - A to-do's due date must be a day (#1979)

- `add_todo` now refuses a `due_date` that is not an ISO date (`YYYY-MM-DD`), such as "next friday" or a date with a time, and stores nothing. The error says what to pass instead. `20270105` is stored as `2027-01-05`.
- On Neo4j, one such to-do used to break reminders for every client, recall that matched it, and decay for the whole graph. Reading one that is already stored no longer fails.
- A reminder already stored with a date and a time, or as `20270105`, shows around its day on both engines. One whose text names no day, such as "next friday", does not show as a reminder and is never treated as past, so decay does not delete it. Its to-do still lists the text: close it and add it again with a date.
- On FalkorDB, a stored due date such as "01/05/2027" was read as long past, so the reminder could be deleted. It no longer is.
