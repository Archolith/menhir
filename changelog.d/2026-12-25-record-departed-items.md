## 2026-12-25 - Record which namespace a departing item belonged to (#895)

- When a memory, episode, candidate, todo or rebuild target leaves the graph other than by
  an explicit erase, menhir now writes down which namespace it belonged to first, in the
  same SQLite sidecar as the journal. A later change will let a namespace erase use this
  to find the history rows about it.
- Only identifiers are stored: the item's id, its namespace name, a kind label and a time.
  Never any memory text. These rows are never pruned and stay after a namespace erase.
- Where there is a journal, the note lands in the same transaction as the journal row, so a
  delete cannot commit without it. Elsewhere the note is written just before the delete.
- This change only records. It does not change what any erase removes, and it closes no
  erase-grid gap on its own.
