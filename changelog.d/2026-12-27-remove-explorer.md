## 2026-12-27 - The web explorer is removed

- The browser pages under `/explorer` and their JSON routes under `/explorer/api` are gone. They were off by default. This covers the graph and session pages, the candidates page, Recall Lab, Extraction Lab, the benchmark-run viewer and the feature usage page. The addresses now answer 404.
- UPGRADE STEP: remove `MENHIR_EXPLORER_ENABLED` and `MENHIR_BENCH_RESULTS_ROOT` from your settings. Menhir ignores both. It starts normally and logs a warning if `MENHIR_EXPLORER_ENABLED` is still turned on.
- Review staged candidates with the `list_candidates` and `review_candidate` tools.
- Scripts that call `/explorer/api/...` stop working. Run them against an older checkout.
- `menhir tool-usage` still reports calls per tool. The grouped feature usage page has no replacement.
- `MENHIR_PRIVACY_REDACT` now covers the console dashboard's log tail and the recall query log. The browser pages it also masked are gone.
- On a keyless local server, a link on another website that opens an `/api` address is now refused in every case. Reads were let through only so that links to the explorer worked.
- `scripts/analyze_recall_lab_scores.py` is removed. The `run_extraction_lab_*` and `run_shadow_*_lab` scripts still work.
- The `jinja2` package is no longer a dependency.
