## 2026-12-20 - Structured-candidate approval correctness fixes

- Rejecting a structured candidate now claims it with a token, erases every evidence episode before deleting it, and re-claims a `rejecting` claim older than 5 minutes; `reject_candidate` returns a status dict instead of a bool.
- The scheduler only resumes stuck approvals (never claims `pending`/`failed`), approval evidence `:TurnEvidence` carries `origin='candidate_approval'` and is skipped by the scalar/counting lanes, and oversize evidence, full mention pages and old episodes are refused or timed out with clear reasons.
- An approved structured candidate stays `scope='CANDIDATE'` with `approval_state='done'` and is hidden from lists, the inbox and counts; promote, reject and sweeps refuse it. Claim statements take an allowed-from state set (the scheduler claims nothing), and erasing a structured candidate now also erases its evidence episodes and `cand:` TurnEvidence.
