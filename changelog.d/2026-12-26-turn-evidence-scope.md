## 2026-12-26 - Require same-namespace evidence for user and manual claims (#1273)

- `admission_gate.py` treats omitted and blank namespaces as the default silo. Evidence from another namespace downgrades the stored source to `agent_inference`.
- `test_admission_gate.py`, `test_temporal_repository.py` and `test_episode_admission_link.py` check scope, stored source and admission links.
- `S4.1.4.json` records the distinct namespace and session rules.
