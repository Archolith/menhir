## 2026-12-23 - value views respect erases (ADR 0028 step 3)

- A value view is no longer rebuilt from memories that were erased while the rebuild was running.
- A view update that arrives while an erase is running in the same namespace now waits and is repeated later.
- Views written by projection extensions follow the same rule. An extension needs no change unless it records a view outside its work item's namespace; it must then pass `read_epoch`.
