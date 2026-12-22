## 2026-12-21 - Close remaining S3.4 warden, scope, and assertion-pipeline audit items (#1371)

- `src/menhir/domain/warden.py`: Format `ContradictionWarden` non-CURRENT flag reason from `ctx.intent.value` so `QueryIntent.CONFLICT` reports `"contradiction under conflict intent"` instead of `"historical"`.
- `src/menhir/domain/oracles.py`: Alias `SCOPE_KEYS` to canonical `SCOPE_DIMENSIONS` from `menhir.domain.scope`.
- `src/menhir/services/assertion_pipeline.py`: Honor an explicit `wardens=[]` (`default if wardens is None else wardens`) instead of falling back to default wardens.
- `tests/domain/test_warden.py` and `tests/test_assertion_pipeline.py`: Add regression tests covering `CONFLICT` intent reason, `ATTENUATE+FLAG` label preservation, `REFUSE+ATTENUATE`, `FLAG` tie order, `SCOPE_KEYS == SCOPE_DIMENSIONS`, explicit `wardens=[]`, duplicate candidate deduplication, and unknown executor IDs.
