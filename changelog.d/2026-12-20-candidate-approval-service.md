## 2026-12-20 - Feature: approve structured candidates whose subject is an entity_uuid (E3c-1b)

- `review_candidate` now approves a structured candidate that names its subject by `entity_uuid`: the typed rows are written to that entity under the erasure copy fence, then the entity's scalar state is rebuilt. Approval is a saga on the candidate node (`pending`/`failed` -> `binding` -> `done`), so a crashed approval is resumed by approving again and an approved candidate answers `already_approved`.
- Operator-tier approvals record the rows at evidence tier `user`; every other caller records `agent`. A resumed approval keeps the tier it was claimed with.
- `review_candidate` refuses with `approval_in_progress` (another caller holds the claim, or a reject targets a claimed or approved candidate) and `approval_failed` (fenced or subject unavailable; the candidate can be approved again or rejected). `list_candidates` shows `structured=yes` and the approval state for structured rows.
- Capabilities report `structured_candidate_approval_entity: true`. Mention-form candidates still refuse approval (`mention_form_not_available`).
- Fix: a structured approval with no caller namespace now claims, fences, writes and projects in the candidate's own namespace (read from the candidate node) instead of `default`; a subject in another namespace is `subject_unavailable`.
