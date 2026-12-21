## 2026-12-21 - Assert matched cue in shared temporal lexicon test and reconcile S3.1.4 invariants I5/I6 (#1454, #1455)

- `tests/domain/test_cf58_shared_temporal_lexicon.py`: Assert `.cue == sentinel` in both current and historical substitution tests so a regression in `temporal_intent`'s shared-lexicon lookup cannot pass via the default `CURRENT_BELIEF` fallback.
- `.agent/audit/units/S3.1.4.json`: Update invariants I5 (optional neighbor `GraphOperationNotImplemented` keeps direct hits with `neighbors=[]`) and I6 (omitted `source_memory_limit` stays omitted on `backend.recall` with local compact bounding via `_compact_sources`) to match pinned code and tests, and register `tests/test_recall_memories_compact_bounds.py` in unit tests.
