## 2026-12-23 - Recall shows the changed file that needs attention (#1582)

- `src/menhir/services/stale_labeling.py`, `src/menhir/services/recall_pipeline_run.py`: a memory linked to several changed files was labeled with the one that changed longest ago, and only that file's check result was looked up. A `still_valid` result for one file could hide another file nobody had checked. Recall now looks up results for all of the memory's changed files and shows one found `outdated` first, then the newest one not confirmed. `still_valid` appears only when every changed file has that result.
