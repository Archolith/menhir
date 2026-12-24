## 2026-12-22 - List the nodes a namespace erase removes and refuse a retry that would remove others (ADR 0028 decision 6)

- New `src/menhir/infrastructure/namespace_erase_members.py`: one identity table and one Cypher builder for both engines, and `NamespaceMembers` (uuids, hashed graph members, count of unidentified nodes). `namespace_erase_member_listing.py` builds the list from the deletes' own selections. Graph members are stored as `<label>|<sha256>`; no raw key, path or namespace text is kept, logged or put in an exception.
- `capture_namespace_members(group_id, *, namespace=None)` on both backends and the adapter, next to `capture_namespace_uuids`.
- `ErasureAttempt.members` (default `None`, today's path). With a list, the namespace delete and both turn-evidence purges select the nodes they would delete, refuse (`ErasureUnlistedMembersError`, counts only) any node that is unlisted or has no identity, and run the delete behind a gate that re-compares the exact doomed set inside the statement. A changed set restarts the check up to three times, then `ErasureMembersChangedError`. The Falkor turn purge deletes only the nodes it selected and checked.
- With an attempt, the repair rows of these deletes carry `operation_id = "<op_id>:<uuid>"`; repairs of that operation count as listed. Without an attempt, query text and parameters are unchanged.
- New subject type `GRAPH_MEMBER` (born purged) in `erasure_subjects.py`; it is not a closure subject type.
- Internal only; nothing calls the new check yet.
