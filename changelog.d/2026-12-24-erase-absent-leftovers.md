## 2026-12-24 - erasing a memory whose graph node is gone removes its leftovers (#895)

- Erasing a memory whose graph node no longer exists now also removes its leftover raw captures together with their facts and conflict records, blanks and retires Views still naming it, and deletes stale-anchor notes.
- An erase whose only work was such a View or note now reports `erased` instead of `nothing_to_erase`.
- The same cleanup runs for items erased together with a live memory once they are gone from the graph, such as its raw captures: Views and notes naming them are cleaned too.
