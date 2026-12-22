## 2026-12-21 - Guard scheduler startup inside runtime init cleanup and isolate verifier repo errors (#1452)

- `src/menhir/core/runtime_init.py`: Start `_start_scheduler(built)` inside the guarded `try`/`except BaseException` cleanup block before caching `_state.built` and `_state.session`, so a scheduler start failure cleans up built resources and allows the next `_get_services()` call to retry init.
- `src/menhir/core/runtime_scheduler.py`: Wrap `backend.verifiers()` in `try`/`except Exception` so an unavailable verifier repository disables only verifier sync instead of failing scheduler startup.
- `tests/test_degraded_startup.py`: Add regression tests verifying cleanup + retry after `_start_scheduler` failure and isolated verifier-sync disablement when `backend.verifiers()` raises.
