## 2026-12-21 - Quarantined erasures keep their fence and can be finished by an operator

- If a quarantined erasure still holds its write fence, the cleanup sweep no longer releases it. Writes that derive from stored memories in that namespace stay blocked until the erase is finished.
- `menhir saga complete-erasure OP_ID --by NAME [--apply]` finishes a quarantined erasure: it purges the recorded subjects and closes the row. It refuses when the op has no recorded subjects (inventory missing) and refuses `PREPARED` rows, which live replay finishes.
- A quarantine message no longer counts as leftover text, so it cannot quarantine later erases.
- The unreadable-inventory quarantine now records only the exception type name.
