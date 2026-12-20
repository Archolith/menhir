## 2026-12-19 - get_entity_profile on MCP and REST (entity registry E2d part 1)

- New read-only tool `get_entity_profile(subject, namespace, changes)` and `POST /api/entities/profile`: what is currently known about one entity, computed on each call, at the same access level as `recall_timeline` (core profile, catalog 6). Namespace resolution and client pins work as for `recall_timeline`.
- A date known only from when something was said is no longer shown as a change date: a value's `since` and an ended value's `ended_at` are set only for an explicit date; otherwise the date is in `since_said_at` / `ended_said_at`.
- Policies pinned to tool catalog 5 do not receive the new tool until re-pinned.
