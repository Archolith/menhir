## 2026-12-27 - Report decay delete failures accurately (#1064)

- A decay sweep whose journaled delete returned an empty `deleted` with `PREPARE_FAILED` or `SNAPSHOT_FAILED` now counts and logs it as a delete failure (`delete_failed`) instead of a refusal; genuine policy, gate, and bridge declines still count as `delete_refused`, and the sweep still continues past either.
