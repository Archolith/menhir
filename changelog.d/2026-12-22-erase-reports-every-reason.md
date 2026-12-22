## 2026-12-22 - An incomplete erase names every reason

- An erase that found nothing left to delete now still finishes as `erased_incomplete` when its own graph work could not cover something (`unknown_provenance`, `merge_audits_unscrubbed`, `twin_missing`). Before, the reasons were stored and the erase reported `nothing_to_erase`. Such an erase also lists the failed checks over the whole sidecar. Those checks alone do not turn a true no-op into an incomplete erase. A replay is different: it finishes an erase that had begun, so they can still make it incomplete.
- A failure to drop the purged observations is now reported as the reason `observation_drop_failed`. Before, it was only logged. A failed drop makes REST answer `deleted: false`.
- `delete_memory` no longer says a memory was erased when nothing was found, and it names the reason codes that have no sentence of their own. `delete_memories` rows carry `incomplete_reasons` when there are any.
- Live startup recovery logs one warning for replayed erases that are incomplete: op ids and reason codes, at most 20, plus the total. They do not block startup.
- `delete_namespace` now returns `incomplete_reasons`, a list of reason codes. `complete` is the field to check: an empty list does not prove the erase was complete.
