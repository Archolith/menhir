## 2026-12-20 - mention-form candidate approval, repository layer (entity registry E3c-2a)

- `candidate_approval_repository` gains the mention-form statements: `claim_candidate_ingest` (`pending|failed` -> `ingesting`), `set_candidate_episode`, `bind_candidate_subject` (`ingesting` -> `binding`, same subject guards and fence epoch read as the E3c-1 claim), `begin_candidate_reject` / `abort_candidate_reject` (`rejecting`), `list_stuck_candidate_approvals` (bounded, scheduler-wide) and `fetch_mention_candidates` (entities mentioned by the evidence episode or its twin, with the relation-said visibility filters). Neo4j takes the candidate lock and re-checks; FalkorDB keeps the checks in `WHERE`. All routed through `GraphBackend`, both backends and the adapter.
- `fail_candidate_approval` also fails an `ingesting` claim (same token guard); `reject_candidate` also deletes a `rejecting` structured candidate; `approval_episode_uuid` is returned with the approval fields and inventoried.
- `write_approved_candidate` accepts `extra_source_uuids`, added to the erasure copy fence's sources (default unchanged).
- New pure `domain/mention_subject.match_mention_subject` and `domain/candidate_write.evidence_text_for` (which `build_candidate_write` now calls).
- Nothing calls the new functions yet: the service, scheduler job, MCP and capabilities come in the next units.
