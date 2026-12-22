## 2026-12-22 - Close gaps in the namespace erase member list (follow-up to the ADR 0028 decision 6 member list)

- `identity_cypher` (`src/menhir/infrastructure/namespace_erase_members.py`): a blank key (empty or only whitespace) counts as missing, for `uuid` and every keyed label's key, so a node with only a blank key is unidentified and a checked delete refuses it. A blank first property falls through to the second (blank `turn_id` -> `turn_key`). One helper renders "text or null"; the identity keeps the raw, untrimmed text. `CountingFlagState.namespace_key` and the watermarks keep their own rules.
- A location's owner is the smallest non-blank owner key (`reduce` over the owners), not the first of an unordered list, so the identity no longer depends on the order the owners were created in. Both places that used the owner now render it from one function.
- `list_namespace_members` uses the namespace as passed (stripped) and no longer falls back to `group_id` itself; the backends resolve it as the deletes do, so listing and delete send the same parameters.
- Falkor turn purge with a member list: `_delete_selected` returns how many nodes it deleted, and the purge reports that count of `TurnEvidence` instead of the number it selected. Without a member list nothing changes.
- Internal only; nothing calls the member list yet.
