## 2026-12-22 - Unfinished erasures are retried automatically

- Menhir now retries an erase that did not finish, first after about a minute and then less often, up to once an hour. This works in every startup mode once the server has started. With `MENHIR_SAGA_RECONCILE_STARTUP_MODE=live`, an unfinished erase whose old server cannot be proven gone still stops the start until its claim token is attested (`menhir saga attest`).
- After 8 failures the erase is set aside for review, and writes that were blocked stay blocked. See it with `menhir saga list --state NEEDS_REVIEW` and finish it with `menhir saga complete-erasure`.
