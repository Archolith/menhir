## 2026-12-19 - list_entities on MCP and REST (entity registry E2d part 2)

- New read-only tool `list_entities(namespace, kind, limit, cursor)` and `POST /api/entities/list`: the ordinary entities in one namespace, optionally of one kind, so a client can find who and what Menhir knows about and then call `get_entity_profile`. Core profile at tool catalog 6, same access level as `get_entity_profile`.
- Same eligibility as `get_entity_profile` (ordinary entities only, not retired/candidate/gone, namespace-scoped), in case-insensitive name order with an opaque `next_cursor` keyset page; `mention_count` counts distinct visible episodes and `last_seen` is the latest such episode's `valid_at`.
- Namespace resolution and client pins work as for `get_entity_profile`; a bad limit, kind or cursor is a client error.
