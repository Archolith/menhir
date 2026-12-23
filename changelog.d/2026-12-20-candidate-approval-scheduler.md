## 2026-12-20 - candidate approval scheduler job, capability and MCP text (entity registry E3c-2c)

- New scheduler job `advance_candidate_approvals` (every 60 s, registered only when the scheduler has a `candidate_service`): lists up to 20 structured candidates in `ingesting`, or `binding` with a claim older than 5 min, and resumes each through `CandidateService.approve` (stored tier wins; `pending`/`failed` candidates are never listed). Per-row errors are isolated; the job returns `listed/advanced/in_progress/failed/errors`.
- `structured_candidate_approval` capability is now `true`.
- `review_candidate` names the `approval_in_progress` phase (ingesting, binding, rejecting) and explains `unsupported` / `ingest_unavailable`.
