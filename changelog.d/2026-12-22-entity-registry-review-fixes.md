## 2026-12-22 - Entity registry: review fixes before merge

- **Deploy precondition:** a deployment whose client policy lists tools explicitly (v1/v2 policy file) must add `get_entity_profile` and `list_entities` to it before this image is deployed, or startup refuses the policy.
- **Prompt change where `MENHIR_ENTITY_TYPES` is already on:** the Person and Organization type descriptions changed without a new contract version. With the switch off (the default) extraction is unchanged.
- Entity lookups (profile, list, kinds, facts, mentions, identity evidence, relation lookup, approval subject lookup) no longer serve a row that is tombstoned, withheld, named by an erase marker, or in a silo that is being erased. Both graph engines.
- Structured candidate approval: evidence text is written only under the erasure copy fence, so an erase during approval cannot be followed by a write of the erased text. Every evidence episode an attempt created is found again by its ingest key, so a reject erases it. A reject that cannot finish yet answers with its phase and can be repeated.
- The Explorer shows what an approve or reject did, instead of removing the row whatever the answer was. A client newer than its server reads the old boolean `reject_candidate` answer.
- Entity merge: with parallel mention edges for one episode, a surface that one edge already holds is no longer copied to the others, so unmerge restores each edge exactly.
- Identity match (off by default): a pair the evidence excluded is also vetoed by the Menhir identity gate, telemetry reports the filtered scores, and one warning names the switches it needs. `MENHIR_ENTITY_PROFILE_RECALL` rejects unknown values instead of reading them as off.
- Known limits: a reject waits for a running evidence episode to finish enriching (up to 24 h while enrichment is down); the cost of the profile tools on an entity with very many mentions is bounded by row caps but not measured in production.
