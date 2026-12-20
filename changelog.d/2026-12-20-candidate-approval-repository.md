## 2026-12-20 - candidate approval state machine, repository layer (entity registry E3c-1a)

- New `candidate_approval_repository`: `read_candidate_approval` (uuid + tenant, no scope filter, so a `done` candidate still reads), `claim_candidate_approval` (`pending|failed` -> `binding`, one statement that stores a token, the subject, the fence epoch, the tier and the start time) and `fail_candidate_approval` (`binding` -> `failed`, token-checked). On Neo4j each statement takes the candidate lock and re-checks under it; FalkorDB relies on single-statement atomicity. All three are routed through `GraphBackend`, both backends and the adapter.
- The fenced candidate write now locks the candidate first and matches only `binding` + the stored token + the stored subject + the stored epoch; it no longer sets `approval_subject_uuid` (the claim owns it). A stale actor's write matches nothing.
- Neo4j `reject_candidate` re-checks under the lock that a structured candidate is still `pending`/`failed`, so a reject queued behind a claim cannot delete a `binding` candidate.
- Nothing calls the new functions yet: the service, runtime op, MCP tools and capabilities come in the next unit.
