## 2026-12-22 - A re-sent namespace erase continues the unfinished one (ADR 0028 decision 6)

- A target-key conflict at PREPARE raises `UnresolvedOperationError(op_id, state)`; its text is unchanged. `erase_namespace` (not dry runs, not `erase_memory`) hands it to `services/erasure_resend.py`.
- The row is claimed only when its owner marked the attempt ended (`claim_ended_erasure(ignore_delay=True)`, which skips just the due time) or is ABANDONED (`claim_abandoned_operation(check_writes_allowed=True)`). `claim_ended_erasure` now always refuses while recovery holds the gate.
- A failed re-send marks the row with `count_failure=False`, so the retry count does not rise.
- `flush_pending_ended_marks` now has a caller: each re-send flushes first. This replaces "nothing calls the flush yet" in the ended-mark entry; a re-send is a second way, beside live startup replay, to retry an unfinished namespace erase.
- `replay_prepared_row(report=...)` returns the full erase result to the re-send; its diagnostics are unchanged.
