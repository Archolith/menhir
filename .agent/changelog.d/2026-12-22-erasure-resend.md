## 2026-12-22 - A re-sent namespace erase continues the unfinished one (ADR 0028 decision 6)

- A target-key conflict at PREPARE raises `UnresolvedOperationError(op_id, state)`; its text is unchanged. `erase_namespace` (not dry runs, not `erase_memory`) hands it to `services/erasure_resend.py`.
- The row is claimed only when its owner marked the attempt ended (`claim_ended_erasure(ignore_delay=True)`, which skips just the due time) or is ABANDONED (`claim_abandoned_operation(check_writes_allowed=True)`). `claim_ended_erasure` now always refuses while recovery holds the gate.
- A failed re-send marks the row with `count_failure=False`, so the retry count does not rise.
- `flush_pending_ended_marks` now has a caller: each re-send flushes first. This replaces "nothing calls the flush yet" in the ended-mark entry; a re-send is a second way, beside live startup replay, to retry an unfinished namespace erase.
- `replay_prepared_row(report=...)` returns the full erase result to the re-send; its diagnostics are unchanged.
- `delete_namespace` raises `EraseRefusedError(reason, op_id)` for `prepare_failed` and the re-send refusals, so neither reset path reaches the turn purge. REST maps it to 409 `erase_refused` and `BackendClient` restores the type. `erase_namespace` still returns the same dicts.
- A memory erase stores `namespace_keys`. PREPARE and both claims refuse it while a namespace erase without a valid graph-step record covers a key (`graph_operations_namespace_block.py`); namespace PREPARE never looks at memory rows, so the wait is one-way. The startup dispatcher reports such a row as `WAITING`, which does not fail the startup pass or saga admission; a fence the memory erase already sealed stays closed until its replay.
- `delete_memory` raises for `namespace_erase_unfinished` instead of returning `False`. `erase_memory` clears a late twin's compensation flag only when the follow-up succeeded.
- The residue count skips `last_error` of a PREPARED erase row when it is a bare exception type name. Before, a failed memory erase sent every later namespace erase covering its node to `NEEDS_REVIEW`.
