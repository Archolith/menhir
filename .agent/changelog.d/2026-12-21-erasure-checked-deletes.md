## 2026-12-21 - Check the caller's attempt under the fence before every erase write (ADR 0028, stacked step 1)

- New `src/menhir/infrastructure/erasure_attempt_guard.py`. `run_checked` wraps an erase statement so it runs only from inside one write transaction (Neo4j) or one `fence_locks` hold (Falkor) that re-read the fence entries and confirmed the caller's own attempt entry. A write whose attempt was replaced by a retry changes nothing.
- The six graph writes of an erase (memory delete, both "target already gone" cleanups, namespace delete, turn-evidence purge, merge-audit scrub) take an optional `attempt`; `None` keeps today's code path, query text and hold keys. No caller passes one yet, so erases behave as before.
- Internal only; no user-visible change.
- The unguarded Falkor turn-evidence purge now passes its namespace key to `fence_locks.hold` as a one-element list, so it holds the namespace itself instead of one lock per character of its name.
