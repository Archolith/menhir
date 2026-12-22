## 2026-12-22 - Harden user-tier admission gate normalization, turn_id requirement, and tests (#1581 S4.1.4)

- `src/menhir/domain/truth/admission_gate.py`: Deny user-tier claims when `turn_id` is missing or blank (`F02`), normalize `role` and `declarant` with `.strip().lower()` (`F03`), return canonical normalized `effective_source` on grant (`F07`), remove dead `_normalize_text` alias (`F05`), and update docstring to cover `turn_id`, `agent_quoted` denial, and legacy `source_kind=None` handling (`F01`/`F04`).
- `tests/domain/test_admission_gate.py`: Add unit regression tests for missing/blank `turn_id`, case/whitespace normalization of `role`/`declarant`/`requested_source`, and one-sided `session_id`/`namespace` tolerance (`F06`).
- `.agent/audit/units/S4.1.4.json`: Sync invariants `I1` and `I5` with the updated admission gate contract.
