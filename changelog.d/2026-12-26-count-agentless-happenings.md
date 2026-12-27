## 2026-12-26 - Counting reads events that name nobody (#1110)

- "The deploy failed again." said three times now counts as 3. Before, sentences that did not say who
  did something were usually not read as happenings, and the repeat check treated the same words on
  the same day as one happening even when they said "again".
- The same sentence repeated on one day without "again" or "another" still counts once: it may be a
  retelling.
- UPGRADE NOTE: the counting version changes from `+x2` to `+x3`, so each install reads its stored
  turns for counting once more after the upgrade. That uses model calls in proportion to history.
