## 2026-12-23 - An erase keeps a hashed record of the retry keys it removes (ADR 0028 decision 2)

- `src/menhir/infrastructure/erased_key_records.py` and `src/menhir/services/erasure_coordinator.py`: Before an erase deletes a memory or a namespace, it stores a SHA-256 hash of each turn key and ingest key it is about to remove, with the namespace name and the operation id. No erased text is stored. A reset stores nothing. Nothing reads these records yet; a later change uses them to stop a retried write from bringing erased text back. If they cannot be stored, nothing is deleted and the erase is retried.
- `src/menhir/infrastructure/schema.py` and `src/menhir/infrastructure/falkor_schema.py`: Two new required indexes. An existing install creates them at its next start.
- Before you upgrade, let any unfinished namespace reset finish. One left over from an older release counts as an erase, so finishing it after the upgrade records its keys.
