## 2026-12-27 - Fix typed-scalar audit findings (S2.1)

- Dates: words that only start like a month no longer count as one, so "married 12 years" keeps its count and "novel 3, 2024" is not a date. Common misspellings such as "Febuary" still resolve.
- Counts: "zero" is read as 0. A range is stored only when it holds every number in the quote and no listed change verb introduces it in the same clause ("went from 2 to 3"); otherwise the row drops as `count_value_unresolved`.
- Model JSON: a "+5" inside a quote is kept, and an observation whose episode is a boolean or decimal is dropped as `episode_envelope_mismatch`.
- Gate: disjoint claims linked only by a claim of another kind now commit separately, and the tie reason counts only the tied interpretations.
- Binding: a failed namespace lookup, or a second relation row with a blank uuid, now abstains instead of binding.
- Drop reasons and vetoes: a known duration unit with a bad value drops as `value_failed_validation`, and curly apostrophes veto occurrences like straight ones.
- Stored assertions and Views are not rewritten.
