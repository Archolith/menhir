## 2026-12-19 - Bind a typed-scalar subject that is a relation said (entity registry E2d part 3)

- When an episode calls an entity "my brother", the relation is recorded on the mention surface (`"r"` on the canonical surface JSON), so a later typed claim whose subject is "my brother" can bind to that entity. Deterministic; no LLM and no new graph property.
- New read op `find_entities_by_relation_said` (Neo4j and FalkorDB) returns the entities an episode in a namespace called by a relation, under the same eligibility predicate as `fetch_profile_entity`.
- Typed-scalar subject binding gains a last-resort relation step: after local and same-namespace matching fail, a subject that parses as a relation said binds to the one matching entity, or abstains. Gated by `MENHIR_SUBJECT_RELATION_BINDING` (off | on, default off); it only matters when `MENHIR_ENTITY_MENTION_SURFACES` is on, which is what stores the relation on the surface.
