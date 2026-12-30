## 2026-12-29 - Track additional section audit evidence by check

- `scripts/section_audit/__main__.py` accepts `--evidence-for` on snapshots.
- `scripts/section_audit/evidence.py` validates each scope and computes freshness for checks and findings while preserving shared and historical evidence requirements.
- `tests/section_audit/test_evidence.py` covers isolated changes, invalid scopes and shared dependencies.
- `.agent/audit/README.md` explains when to scope an extra file.
