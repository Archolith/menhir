## 2026-12-21 - Link pre-existing counter register before flagging beliefs on first verifier change (#1451)

- `src/menhir/services/verifier_sync.py`: When `changed` is True and `prev` has a register `uuid`, call `repo.ensure_verified_edge(register_uuid=prev_uuid, verifier_uuid=vid)` before `flag_referencing_beliefs` (aborting before `record_counter` if linking fails closed), so beliefs referencing a counter that existed before its verifier are flagged on the first observed value change.
- `tests/test_cf121_verifier_flag_not_lost.py`: Add regression tests verifying first-change belief flagging on a pre-existing counter, no re-flagging on a subsequent unchanged sync, and fail-closed abort before supersession when linking `prev` returns `False`.
