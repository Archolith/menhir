## 2026-12-21 - Close remaining S3.5.10 context-builder audit items (#1374)

- `src/menhir/services/context_builder.py`: Render `unknown` instead of `= None` for non-history scalar verdicts with `value=None`, including lower bounds with uncertain counts, include non-empty units and scope in heading metadata, and tag `retired=True` source memories with `[retired]` when packed.
- `src/menhir/api/routes_support_context.py` and `src/menhir/api/routes_bootstrap.py`: Expose additive `estimation_mode` and `memory_ids` fields on `ContextResponse` from `POST /api/context`.
- `tests/test_context_builder_history_verdict.py`: Add regression tests for `value=None`/`scope`/retired source rendering and `POST /api/context` `estimation_mode`/`memory_ids` fields.
