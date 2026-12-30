## 2026-12-25 - Erasing a memory handles entities that change while the erase runs (#883)

- An entity or fact that an erase only planned to delete, and that survives because another
  memory now supports it, is no longer blocked forever: history recorded after the erase finishes
  is saved again. One exception: if the erased memory was already gone and the erase named no
  namespace, a kept fact's history stays blocked, because nothing says which namespace it is in.
- An entity that lost its other sources while the erase was running is now deleted too.
- If another unfinished operation holds such an entity: if that operation is still in progress,
  the erase stops before deleting anything and can be retried; if it is waiting for operator
  review, the entity is left and the erase reports `erased_incomplete` with the new reason
  `entity_held_by_other_operation`.
- A refused erase no longer leaves the previewed items hidden.
