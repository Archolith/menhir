## 2026-12-22 - An incomplete erase names every reason

- An erase that found nothing left to delete now still finishes as `erased_incomplete` when its own graph work could not cover something (`unknown_provenance`, `merge_audits_unscrubbed`, `twin_missing`). Before, the reasons were stored and the erase reported `nothing_to_erase`. Checks over the whole sidecar still do not turn a true no-op into an incomplete erase.
- A failure to drop the purged observations is now reported as the reason `observation_drop_failed`. Before, it was only logged.
- The startup recovery report lists `incomplete_reasons` for each replayed erase. They do not block startup.
- `delete_namespace` now returns `incomplete_reasons`, a list of reason codes that is empty when there are none.
