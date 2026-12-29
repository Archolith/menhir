## 2026-12-28 - Reuse matching CI results for blocked section audit tests

- `scripts/section_audit/verification.py` and `__main__.py` check exact test outcomes and pinned dependencies before recording CI evidence.
- `scripts/section_audit/evidence.py` validates verification labels alongside existing results.
- `tests/section_audit/test_verification.py` covers local outcomes, GitHub lookup and stale evidence.
- `.agent/audit/README.md`, `.agent/audit/BLOCKERS.md` and `.agent/architecture.md` describe how to check CI before filing a blocker.
