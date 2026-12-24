## 2026-12-24 - the unused `ErasureVeto` is deleted (#1165)

- `services/erasure_veto.py` had no production caller. The archive, revision-fold and merge-audit readers call `suppressed_node_uuids` in `infrastructure/erasure_subjects.py`; graph reads check the erase fence and markers.
- Still open on #1165: the explorer's recent-events reader, the Recall Lab and Extraction Lab run readers, `fetch_recent_failures` and `fetch_recent_lifecycle_events` return stored text without a suppression check.
