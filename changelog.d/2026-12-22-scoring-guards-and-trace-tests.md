## 2026-12-22 - Harden scoring recency/min_similarity guards and trace pairing (#1369)

- `src/menhir/services/scoring_service.py`: Clamp `last_accessed_days_ago` to `>= 0.0` before `math.exp` to prevent overflow (`S3.2.1 F01`), pair `(candidate, scored)` before sorting so duplicate UUIDs preserve distinct metadata in `ScoringTrace` (`S3.2.1 F02`), and fall back to `MIN_SIMILARITY_THRESHOLD` when `min_similarity` is `NaN` (`S3.2.1 F03`).
- `tests/test_scoring_service.py`: Add unit regression tests for NaN `min_similarity`, negative `last_accessed_days_ago`, `conflict_signal`, duplicate UUIDs in `ScoringTrace`, and `ranking_explain.build_ranking_rows` (`S3.2.1 F10`).
