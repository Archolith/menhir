## 2026-12-22 - Keep durations stated in abbreviated units (#1580)

- `src/menhir/services/typed_scalar_rules_source.py`: `sec`, `secs`, `min`, `mins`, `hr` and `hrs` now convert to seconds. A fact such as "my commute is 25 mins" was dropped as `duration_unit_unresolved` when the model returned the unit as written (`S2.1.1 F02`). The source check already accepted these spellings; both steps now share one table.
